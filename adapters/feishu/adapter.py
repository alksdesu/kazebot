"""飞书适配器的进程内状态，和把收、发、审批、指令接在一起的那一层。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from collections import deque
from types import SimpleNamespace
from typing import Any, Awaitable, Mapping

from adapters._shared import capability
from adapters._shared.active_account import ActiveAccountStore
from adapters._shared.aliases import AliasBook
from adapters._shared.approvals import ApprovalBook
from adapters._shared.attachment_policy import RECENT_FILE_MAX_ITEMS, RECENT_IMAGE_MAX_ITEMS
from adapters._shared.conversation_hash import ConversationKeys, platform_conversation_secret
from adapters._shared.conversation_queue import ConversationQueue
from adapters._shared.echo_policy import EchoBook
from adapters._shared.feature_gateway import FeatureGateway
from adapters._shared.history_window import ClearBarriers, HistoryWindows
from adapters._shared.inbound_queue import (
    ReplyWaiters,
    WorkerRules,
    reconcile_workers,
    work_forever,
    worker_should_exit,
)
from adapters._shared.inbound_text import sanitize_name
from adapters._shared.live_config import LiveConfig, grant_reader
from adapters._shared.memory_hints import StickySubjects
from adapters._shared.quiet_wait import QuietWaitScheduler
from adapters._shared.recent_keys import BucketMap, Remembered
from adapters._shared.send_guard import OutboundSendContext, SendContractError, TwoPhaseIdempotencyStore
from adapters._shared.sticker_delivery import ConversationLocks, StickerDelivery
from adapters._shared.task_receipts import DeliveryReceipts
from adapters._shared.trigger_policy import CooldownState, PresenceState
from adapters._shared.user_profiles import ProfileBook
from clonoth_sdk.state import SessionState
from platforms import live as platform_live
from platforms.builtin import FEISHU
from platforms.descriptor import STATE_ALIASES, STATE_ROUTES
from platforms.inbound import InboundConversation, InboundFacts
from platforms.registry import platform_profiles_path, platform_state_path
from stickers.collect import store_path
from stickers.store import StickerStore

from . import cardkit
from .api import FeishuApi
from .approval import Approvals
from .callbacks import FeishuCallbacks
from .commands import Commands
from .config import FeishuSettings, SettingsError
from .drafts import ReplyDrafts
from .events import (
    CALLBACK_CARD_ACTION,
    EVENT_BOT_REMOVED,
    EVENT_CHAT_DISBANDED,
    EVENT_CHAT_UPDATED,
    EVENT_MESSAGE,
    EVENT_USER_ADDED,
    Event,
    IncomingMessage,
    SeenEvents,
    card_click,
    dedupe_key,
    incoming_message,
    joined_members,
    parse_event,
)
from .feature_host import FeishuFeatureHost
from .inbound import Arrival, Inbox, Quoted
from .pending import Pending
from .live_config import CAPABILITIES, new_live_config
from .people import Directory
from .routes import RouteBook
from .sending import Outbox
from .targets import (
    MENTION_EVERYONE,
    TARGET_CHAT,
    TARGET_USER,
    destination,
    new_target,
    real_key,
    target_from_real_key,
    target_identity,
)
from .working_mark import WorkingMarks

logger = logging.getLogger(__name__)

# 与 CLONOTH_APPROVAL_TIMEOUT_SECONDS 同量级；超时的不再可批。
APPROVAL_TTL_SECONDS = 3600.0
_REMEMBERED_MESSAGES = 2000
_CLOSE_GRACE_SEC = 5.0
_QUOTED_MESSAGES = 500
_RECENT_ATTACHMENT_CONVERSATIONS = 500

class FeishuAdapter:
    def __init__(
        self, settings: FeishuSettings, *, api: FeishuApi, client: Any, config: LiveConfig | None = None,
    ) -> None:
        workspace = settings.workspace
        data = settings.data_dir
        self.settings = settings
        self.api = api
        self.client = client
        self.event_router: Any = None
        self.config = config if config is not None else new_live_config(workspace)
        self.live = self.config.live
        # open_id 按应用发：会话键和别名表都拿 App ID 当账号。
        self.account = settings.app_id
        self.bot = SimpleNamespace(self_id=self.account)
        self.bot_open_id = ""
        self.bot_name = ""
        # 还问不到机器人是谁时的原因，给控制台看。
        self.identity_blocker = ""
        # 应用还缺的权限 → 少了会怎样；查到之前是空的。
        self.missing_scopes: dict[str, str] = {}
        self.identified = asyncio.Event()
        self.connected = False
        secret, salted = platform_conversation_secret(FEISHU, workspace)
        if not salted:
            raise SettingsError("会话键的摘要密钥没能生成：检查实例的 data/ 目录能不能写")
        self.keys = ConversationKeys(FEISHU, secret)
        self.aliases = AliasBook(
            platform_state_path(FEISHU, STATE_ALIASES, workspace), platform=FEISHU, workspace=workspace,
        )
        self.aliases.bind_account(self.account)
        self.aliases.load()
        self.routes = RouteBook(platform_state_path(FEISHU, STATE_ROUTES, workspace))
        self.directory = Directory(api)
        self.profiles = ProfileBook(lambda: platform_profiles_path(FEISHU, workspace))
        self.profiles.reload_if_changed()
        self.session_state = SessionState()
        self.history = HistoryWindows(
            capacity=self._history_capacity,
            soft_cap=lambda: int(self.live.group_history_max),
            watermark=self.session_state.get_high_watermark,
        )
        self.barriers = ClearBarriers()
        self.approvals = ApprovalBook(id_shape=FEISHU.id_shape, normalize_ref=str, ttl_seconds=APPROVAL_TTL_SECONDS)
        self.outbound = TwoPhaseIdempotencyStore(
            data / "outbound.sqlite3", target_identity=target_identity, log_namespace=FEISHU.id,
        )
        self.receipts = DeliveryReceipts(FEISHU.id, client=lambda: self.client, destination=destination)
        self.sticker_store = StickerStore(store_path(workspace))
        self.outbox = Outbox(self)
        self.stickers = StickerDelivery(
            plans=self.outbound, open_store=lambda: self.sticker_store, read=self.outbox.read_sticker,
        )
        self.sticker_locks = ConversationLocks()
        self.arrival_locks = ConversationLocks()
        self.cooldown = CooldownState()
        self.presence = PresenceState()
        self.quiet_waits = QuietWaitScheduler(self.presence)
        self.sticky_subjects = StickySubjects()
        self.echoes = EchoBook()
        # 会话键 → 刚发过的图片、文件在哪条消息里。只记去处不下载：「看看这张图」来了才取。
        self.recent_images = BucketMap(lambda: deque(maxlen=RECENT_IMAGE_MAX_ITEMS), _RECENT_ATTACHMENT_CONVERSATIONS)
        self.recent_files = BucketMap(lambda: deque(maxlen=RECENT_FILE_MAX_ITEMS), _RECENT_ATTACHMENT_CONVERSATIONS)
        self.seen = SeenEvents()
        self.sent_messages: Remembered[bool] = Remembered(_REMEMBERED_MESSAGES)
        self.quoted_cache: Remembered[Quoted] = Remembered(_QUOTED_MESSAGES)
        # 回答卡片的消息 ID → 那条回复留档的样子。卡片查回来只有一句占位，有人引用它时从这里取。
        self.card_texts: Remembered[str] = Remembered(_REMEMBERED_MESSAGES)
        self.features = FeatureGateway(FeishuFeatureHost(self), platform=FEISHU, burst_path=data / "bursts.sqlite3")
        self.queue: ConversationQueue[Pending] = ConversationQueue()
        self.reply_waiters = ReplyWaiters()
        self._queue_workers: dict[int, "asyncio.Task[None]"] = {}
        self.inbox = Inbox(self)
        self.commands = Commands(self)
        self.approval = Approvals(self)
        self.working = WorkingMarks(self)
        self.drafts = ReplyDrafts(self)
        self.callbacks = FeishuCallbacks(self)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._live_signature = ""
        self._live_published_at = 0.0
        ActiveAccountStore(FEISHU, workspace).save(self.account)

    def _history_capacity(self) -> int:
        # 还没送到核心的行可以多占几倍位置，硬上限是条数乘倍数。
        return max(0, math.ceil(int(self.live.group_history_max) * float(self.live.group_history_undelivered_ratio)))

    def stable_key(self, real: str) -> str:
        return self.keys.stable_key(real, bot_scope=self.account)

    def anonymize(self, text: str) -> str:
        return self.aliases.substitute(text)

    def identify(self, open_id: str, name: str) -> None:
        """问到机器人是谁了，排着的消息从这一刻起分得清 @ 的是不是它。"""
        self.bot_open_id, self.bot_name = open_id, name
        self.identity_blocker = ""
        self.identified.set()

    def is_admin(self, open_id: str) -> bool:
        return bool(open_id) and open_id in self.live.admin_users

    def gate(self, facts: InboundFacts) -> capability.Gate:
        """这条消息的发话人面前的各道能力门。"""
        return capability.Gate(capability.Requester.from_facts(facts), grant_reader(self.live))

    def approver(self, open_id: str) -> capability.Gate:
        """按号认的审批人面前的门。卡片会被转来转去，点的人不一定是收的人，所以只认号、不认群里的身份。"""
        requester = capability.Requester(user_id=open_id, listed_admin=self.is_admin(open_id))
        return capability.Gate(requester, grant_reader(self.live))

    def may_approve(self, open_id: str) -> bool:
        return self.approver(open_id).allows(capability.CAP_APPROVAL)

    def name_of(self, open_id: str, *, said: str = "") -> str:
        """说到一个人时用的名字：运营者在资料里给他写了显示名就用那个，否则用平台上的。

        said 是手上这条消息顺带给的名字，比缓存里的新。
        """
        return self.profiles.display_name(open_id) or said or self.directory.name_of(open_id)

    def known_chats(self) -> list[str]:
        """它有过会话的群。"""
        targets = (target_from_real_key(real, conversation_key=stable) for stable, real in self.routes.items())
        return [target["id"] for target in targets if target is not None and target["kind"] == TARGET_CHAT]

    def remember_sent(self, message_id: str) -> None:
        if message_id:
            self.sent_messages.put(message_id, True)

    def sent_by_bot(self, message_id: str) -> bool:
        return bool(message_id) and message_id in self.sent_messages

    def arrival_lock(self, chat_id: str) -> Any:
        return self.arrival_locks.hold(chat_id)

    def target_of(
        self, conversation: InboundConversation, *, source: str = "", reply_to: str = "", mention_everyone: bool = False,
    ) -> dict[str, Any]:
        """回到一个会话的发送目标。source 是触发的那条消息，表态贴在它上面；reply_to 非空才引用它。"""
        kind = TARGET_CHAT if conversation.is_group else TARGET_USER
        target = new_target(kind, conversation.raw_id, conversation_key=conversation.conversation_key, reply_to=reply_to)
        target["source"] = source
        if mention_everyone:
            target[MENTION_EVERYONE] = True
        return target

    def user_target(self, open_id: str) -> dict[str, Any]:
        stable = self.stable_key(real_key(TARGET_USER, open_id))
        self.routes.remember(stable, real_key(TARGET_USER, open_id))
        return new_target(TARGET_USER, open_id, conversation_key=stable)

    def target_for(self, conversation_key: str, platform_data: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """一个会话键的发送目标：触发时记下的优先，其次按路由表还原。"""
        stored = (platform_data or {}).get("target")
        if isinstance(stored, Mapping) and stored:
            return dict(stored)
        target = target_from_real_key(self.routes.real_key(conversation_key), conversation_key=conversation_key)
        if target is None:
            raise SendContractError(f"飞书这边没有会话 {conversation_key!r} 的发送目标")
        return target

    async def reply(self, arrival: Arrival, text: str, *, purpose: str) -> str:
        """就地回一句不经过模型的话：指令的结果、拒绝语。群里引用触发的那条，免得不知道在回谁。"""
        facts = arrival.facts
        target = self.target_of(
            facts.conversation, source=facts.message_id,
            reply_to=facts.message_id if facts.conversation.is_group else "",
        )
        context = OutboundSendContext(
            idempotency_key=f"{purpose}:{facts.message_id}", conversation_key=facts.conversation.conversation_key,
        )
        message_id = await self.outbox.send_text(target, text, context=context)
        if facts.conversation.is_group:
            # 它就地回过什么，模型下一轮也得看得到。
            self.record_bot_line(arrival.chat_id, text)
        return message_id

    def record_bot_line(self, chat_id: str, text: str) -> None:
        if text.strip():
            self.history.append(chat_id, self.outbox.history_text(text))

    def spawn(self, work: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("feishu event handling failed", exc_info=task.exception())

    async def drained(self) -> None:
        """等后台处理着的事件都做完，连同它们途中又放出去的。"""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            # 结束的任务要到事件循环的下一轮才从集合里摘掉，而全都结束了的 gather 当场就返回：不让出这一轮就成了空转。
            await asyncio.sleep(0)

    async def _on_card_click(self, event: Event) -> dict[str, Any]:
        """卡片上的按钮各有各的主：按它自己报的类别分过去，认不出的不理。"""
        click = card_click(event)
        if click.action == cardkit.ACTION_APPROVAL:
            return await self.approval.on_card_click(click)
        if click.action == cardkit.ACTION_TASK_STOP:
            return await self.drafts.on_stop(click)
        return cardkit.callback_reply()

    async def handle_event(self, document: Mapping[str, Any]) -> Any:
        """长连接推来的一个事件或回调。平台只等几秒：消息立刻应答、放到后台处理，卡片回调当场给结果。"""
        event = parse_event(document)
        if event is None or not self.seen.first_time(dedupe_key(event)):
            return None
        if event.type == CALLBACK_CARD_ACTION:
            return await self._on_card_click(event)
        if event.type == EVENT_MESSAGE:
            message = incoming_message(event)
            # 别的机器人说的话不接：两个机器人互相触发会聊个没完。
            if message is not None and not message.sender_is_bot:
                self.spawn(self._receive(message))
        elif event.type in (EVENT_BOT_REMOVED, EVENT_CHAT_DISBANDED):
            self._leave_chat(str(event.body.get("chat_id") or ""))
        elif event.type == EVENT_CHAT_UPDATED:
            self.directory.forget_chat(str(event.body.get("chat_id") or ""))
        elif event.type == EVENT_USER_ADDED:
            self.spawn(self._members_joined(event))
        return None

    async def _members_joined(self, event: Event) -> None:
        """有人进群：报给功能服务，开了欢迎语的群由它排一条。"""
        chat_id, members = joined_members(event)
        if not chat_id or not members:
            return
        self.config.refresh()
        if self.live.allowed_chats and chat_id not in self.live.allowed_chats:
            return
        # 记下这个群的去向：欢迎语随轮询发，它还没在这个群说过话的话轮询找不到这里。
        target = self.target_of(self.inbox.group_conversation(chat_id))
        for member in members:
            self.directory.learn(member.open_id, member.name)
            await self.features.member_joined(
                self.bot, target, member_id=member.open_id,
                display_name=sanitize_name(self.name_of(member.open_id)), joined_at=event.created_at or time.time(),
            )

    async def _receive(self, message: IncomingMessage) -> None:
        # 还没问到机器人是谁就分不清 @ 的是不是它：先排着，问到了按到的先后处理。
        await self.identified.wait()
        await self.inbox.receive(message)

    def _leave_chat(self, chat_id: str) -> None:
        if not chat_id:
            return
        self.directory.forget_chat(chat_id)
        self.history.drop(chat_id)
        self.cooldown.forget_group(chat_id)
        self.presence.forget_group(chat_id)
        self.echoes.forget(chat_id)

    def reset_context(self, conversation_key: str, reason: str, cleaned_triggers: Any) -> None:
        # compact 只把早期原文换成摘要：散在这个进程里的副本都留着，重置水位，下一轮把近期原文补回去。
        cleared = reason != "compact"
        if cleared:
            # 还在连发窗口里等着的那条属于清掉的上下文，不能清完之后又交出去。
            self.features.coordinator.clear_context(conversation_key)
            self.features.burst_store.clear_scope(conversation_key)
            self.sticky_subjects.forget(conversation_key)
            self.recent_images.pop(conversation_key, None)
            self.recent_files.pop(conversation_key, None)
        target = target_from_real_key(self.routes.real_key(conversation_key), conversation_key=conversation_key)
        if target is None or target["kind"] != TARGET_CHAT:
            return
        chat_id = target["id"]
        if cleared:
            self.history.drop(chat_id)
            self.barriers.raise_for(chat_id, [trigger.inbound_seq for trigger in cleaned_triggers])
            # 刚说了重新开始，下一句就该有人应：冷却和在场从头算，在等的那一轮按被盖过处理。
            self.cooldown.forget_group(chat_id)
            self.quiet_waits.cancel(chat_id)
            self.presence.forget_group(chat_id)
        self.session_state.reset_channel_watermark(chat_id)
        self.history.forget_gap(chat_id)

    def engine_restarted(self) -> None:
        self.barriers.clear()
        for chat_id in self.history.channels():
            self.session_state.reset_channel_watermark(chat_id)
            self.history.forget_gap(chat_id)

    def reconcile(self) -> bool:
        """改了群历史条数要重建每个群的窗口。返回有没有动。"""
        return self.history.resize()

    def _queue_worker_target(self) -> int:
        return int(self.live.queue_workers) if self.live.enable_queue else 0

    async def reconcile_queue(self) -> bool:
        """把排队工人的数量对齐到配置。返回有没有动。"""
        target = self._queue_worker_target()
        running = await reconcile_workers(self._queue_workers, self.queue, target, self._queue_worker)
        if running is None:
            return False
        logger.info("feishu queue reconciled: workers %d -> %d (pending=%d)", running, target, len(self.queue))
        return True

    async def _queue_worker(self, index: int) -> None:
        live = self.live
        await work_forever(
            self.queue, self.reply_waiters,
            should_exit=lambda: worker_should_exit(self.queue, self._queue_worker_target(), index),
            pinned=self.config.pinned,
            rules=lambda: WorkerRules(
                wait_for_reply=live.queue_wait_for_reply, reply_timeout_sec=live.queue_reply_timeout,
                interval_sec=live.queue_interval,
            ),
            process=self.inbox.submit_now,
        )

    def live_payload(self) -> dict[str, Any]:
        payload = self.config.state_payload()
        payload.update({
            platform_live.CONNECTED: self.connected,
            platform_live.ONLINE: self.connected and bool(self.bot_open_id),
            platform_live.ACCOUNT: self.account,
            platform_live.BACKLOG: len(self._tasks) + len(self.queue),
            platform_live.RUNTIME: {
                "bot_name": self.bot_name,
                "queue_workers_running": len([task for task in self._queue_workers.values() if not task.done()]),
                "identity_blocker": self.identity_blocker,
                "missing_scopes": dict(self.missing_scopes),
                "history_capacity": self._history_capacity(),
            },
            "group_names": self.directory.chat_names(),
            # 能力清单由适配器公布：控制台照着画档位，没接的能力不会摆出来。
            "capabilities": capability.catalog(CAPABILITIES),
        })
        return payload

    def publish_live(self, *, force: bool = False) -> None:
        """把进程实际生效的配置和连接状态写给 supervisor 读。内容没变就隔一个心跳再写。"""
        payload = self.live_payload()
        signature = json.dumps(
            {name: value for name, value in payload.items() if name not in platform_live.VOLATILE_FIELDS},
            ensure_ascii=False, sort_keys=True,
        )
        now = time.time()
        since = now - self._live_published_at
        # 时钟往回拨过时上次的时间戳在将来，supervisor 不认，得马上重写。
        if not force and signature == self._live_signature and 0 <= since < platform_live.HEARTBEAT_SEC:
            return
        payload[platform_live.PUBLISHED_AT] = now
        path = platform_live.live_state_path(FEISHU, self.settings.workspace)
        try:
            platform_live.write_live_state(path, payload)
        except OSError:
            logger.warning("failed to publish feishu live state to %s", path, exc_info=True)
            return
        self._live_signature = signature
        self._live_published_at = now

    async def close(self) -> None:
        # 交给核心了还没登记触发的消息给点时间收尾，不然回复回来找不到去处。
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.drained(), _CLOSE_GRACE_SEC)
        tasks = [*self._tasks, *self._queue_workers.values()]
        self._queue_workers.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.working.lift_all(), _CLOSE_GRACE_SEC)
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.drafts.conclude_all(), _CLOSE_GRACE_SEC)
        await self.aliases.flush()
        self.outbound.close()
        self.sticker_store.close()
