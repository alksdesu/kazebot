"""入站：飞书推来的一条消息翻译成平台无关的事实，过放行、指令和群触发判定，带上历史和附件交给核心。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import random
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Sequence

from adapters._shared import inbound_text, response_policy
from adapters._shared.attachment_policy import (
    IMAGE_UNBOUND_HINT,
    RECENT_FILE_MAX_AGE_SEC,
    RECENT_IMAGE_MAX_AGE_SEC,
    RecentAttachmentEntry,
    looks_like_file_query,
    looks_like_image_query,
    select_recent_attachment_entries,
    should_fallback_to_recent_attachments,
)
from adapters._shared.command_syntax import looks_like_command
from adapters._shared.echo_policy import is_echoable_text
from adapters._shared.inbound_queue import yields_to_queued
from adapters._shared.inbound_files import (
    IMAGE_EXT_BY_MIME,
    MEDIA_EXT_BY_MIME,
    attachment_dir,
    inbound_file_reject_reason,
    safe_attachment_name,
    unique_name,
    write_attachment,
)
from adapters._shared.memory_hints import collect_subjects, enrollable_alias, private_conversation_key
from adapters._shared.output_guide import (
    OutputGuide,
    chart_section,
    reaction_section,
    split_section,
    sticker_section,
    task_steps_section,
)
from adapters._shared.preemption import ROUTE_HINTS, preempt_running
from adapters._shared.send_guard import OutboundSendContext, SendError
from adapters._shared.trigger_policy import (
    BLOCKED_BY_DENSITY,
    PRESENCE_ABSENT,
    PRESENCE_PRESENT,
    SIGNAL_LLM_INTENT,
    SIGNAL_PREFIX,
    TriggerConfig,
    TriggerDecision,
    TriggerInput,
    accept,
    evaluate,
    observe,
    resolve_llm_intent,
    strip_trigger_prefix,
    with_group_settings,
)
from clonoth_sdk.state import TriggerInfo
from engine import memory_subjects
from engine.attachments import sniff_image_mime, sniff_media_mime
from platforms.builtin import FEISHU
from platforms.descriptor import CHANNEL_GROUP, CHANNEL_PRIVATE
from platforms.ids import same_id
from platforms.inbound import InboundConversation, InboundFacts, InboundSender
from stickers.roster import RosterRules, offered, prompt_roster, roster_entry

from . import forwarded, im
from .api import ApiError, HttpFailed, MalformedReply
from .callbacks import PROACTIVE_STAMP, REQUEST, SENDER
from .echo_rules import FEISHU_ECHO_RULES, echo_text
from .events import IncomingMessage, Mention, fetched_message
from .message_content import MEDIA_AUDIO, MEDIA_FILE, MEDIA_IMAGE, MEDIA_VIDEO, Readable, Resource, readable
from .pending import AMBIENT, DIRECT, Pending
from .rich_reply import CHARTS_PER_CARD
from .sending import REACTIONS
from .targets import GROUP_CHANNEL, PRIVATE_CHANNEL, TARGET_CHAT, TARGET_USER, real_key

if TYPE_CHECKING:
    from .adapter import FeishuAdapter

logger = logging.getLogger(__name__)

# 名字、群信息、被引用的那条都是锦上添花，查不回来就按没有算，不能让一条消息卡在这里。
_LOOKUP_TIMEOUT_SEC = 4.0
_FORWARD_NAMES_TIMEOUT_SEC = 2.0
# 安静等待合并的条数再多，带给判断模型的群聊也就这么多行。
_INTENT_CONTEXT_MAX = 100
_REQUEST_CHARS = 60
_ATTACHMENT_SOURCE = "feishu"
_ATTACHMENT_NOTES_HEADING = "【附件处理提示】"
_FETCH_FAILURES = (ApiError, HttpFailed, MalformedReply)
_DOWNLOAD_NOTES = {
    "too_large": "超过大小上限，没有收",
    "unsupported_type": "类型不在允许范围内，没有收",
    "executable_content": "内容是可执行文件，没有收",
    "unreadable": "没能从飞书取回来",
    "not_an_image": "不是能看的图片格式，没有收",
    "not_playable": "不是模型收得下的音视频格式，没有收",
}
_RESOURCE_LABELS = {MEDIA_IMAGE: "图片", MEDIA_AUDIO: "语音", MEDIA_VIDEO: "视频"}


@dataclass(frozen=True)
class _Intake:
    """一类附件怎么收：开没开、每轮几个、怎么取回来落盘。"""

    enabled: bool
    per_turn: int
    collect: Callable[[str, str, Resource], Awaitable[dict[str, Any]]]


def _resource_label(resource: Resource) -> str:
    kind = _RESOURCE_LABELS.get(resource.media, "文件")
    if resource.media == MEDIA_FILE or (resource.media == MEDIA_VIDEO and resource.name):
        return f"{kind} {safe_attachment_name(resource.name)}"
    return kind


@dataclass(frozen=True)
class Quoted:
    """这条消息引用的那一条。"""

    message_id: str
    content: Readable
    sender_id: str
    from_bot: bool
    # 引用的是一条合并转发，content 是展开好的聊天记录。
    unfolded: bool = False


@dataclass(frozen=True)
class _Fetched:
    """为一条消息另外查回来的东西，哪样没查到哪样就是 None。"""

    quoted: Quoted | None = None
    # 这条本身是合并转发时，展开好的聊天记录。
    content: Readable | None = None


def _outcome(lookup: "asyncio.Future[Any]") -> Any:
    return lookup.result() if lookup.done() and not lookup.cancelled() and lookup.exception() is None else None


@dataclass(frozen=True)
class Arrival:
    """到了的一条消息，连同翻译好的事实。history_seq 是它在群聊窗口里的序号，私聊是 0。"""

    message: IncomingMessage
    facts: InboundFacts
    content: Readable
    quoted: Quoted | None = None
    history_seq: int = 0

    @property
    def chat_id(self) -> str:
        return self.message.chat_id


@dataclass(frozen=True)
class _Turn:
    """放行的一条算哪种：别人找它的还是它自己插话，由哪个信号带起来的。"""

    ambient: bool = False
    source: str = ""
    # 带起它的是句首的触发前缀，交给模型之前剥掉。
    prefixed: bool = False
    # 这一轮记下的那笔主动回复，最后没交出去要退。
    stamp: float | None = None
    # 回复策略定下的回应方式。
    action: str = response_policy.ACTION_REPLY


@dataclass(frozen=True)
class _Composed:
    """拼好的正文。merge_text 是并进前一条时接在后面的那段，covered 是带出的最大群历史序号，私聊是 -1。"""

    text: str
    merge_text: str
    covered: int = -1


class _Rejected(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Inbox:
    def __init__(self, adapter: "FeishuAdapter") -> None:
        self._adapter = adapter

    async def receive(self, message: IncomingMessage) -> None:
        adapter = self._adapter
        # 这条消息处理到底都用同一份配置：运营者中途改名单不该让处理到一半的消息换标准。
        adapter.config.refresh()
        adapter.profiles.reload_if_changed()
        # 名字要先查回来才能记进群聊窗口，查的时候后面的消息得排队，不然窗口里的先后就乱了。
        async with adapter.arrival_lock(message.chat_id):
            arrival = await self._arrive(message)
        if arrival is None:
            return
        # 每条放行的消息都过一遍功能服务：记进消息流水，附件之后才登记得上；群里还带回安静期和这个群自己的触发设置。
        metadata = await adapter.features.prepare(adapter.bot, arrival.facts)
        if await adapter.commands.handle(arrival):
            return
        turn: _Turn | None = _Turn()
        if arrival.facts.conversation.is_group:
            turn = await self._continued(arrival, metadata) or await self._judge_group(arrival, metadata)
            if turn is None:
                await self._unanswered(arrival, metadata)
                return
        try:
            pending = await self._ready(arrival, turn)
        except Exception:
            self._refund(arrival.chat_id, turn.stamp)
            raise
        await self._hand_over(pending, metadata)

    async def _unanswered(self, arrival: Arrival, metadata: Mapping[str, Any]) -> None:
        """没回的一条群消息的收尾：带的附件登记进资料库，够数了跟一句复读。安静期间、开了回复策略时不跟。"""
        adapter = self._adapter
        if metadata.get("journal_recorded") and arrival.content.resources:
            # 群里开了消息流水才收：之后有人要找「上周发的那份表」，得有东西可找。
            attachments, _notes = await self.attachments_of(arrival, quoted=False)
            await adapter.features.register_attachments(adapter.bot, arrival.facts, attachments)
        if adapter.features.blocked(metadata) or response_policy.enabled(metadata):
            return
        await self._maybe_echo(arrival)

    async def _maybe_echo(self, arrival: Arrival) -> None:
        """连着几个不同的人刷同一句，它也跟一条。全程不进模型。"""
        adapter = self._adapter
        live = adapter.live
        if not live.enable_echo:
            return
        text = echo_text(arrival.message)
        if not is_echoable_text(text, max_length=live.echo_max_length, rules=FEISHU_ECHO_RULES):
            return
        facts = arrival.facts
        now = time.time()
        hit = adapter.echoes.heard(
            arrival.chat_id, text, facts.sender.platform_id, now=now,
            threshold=live.echo_threshold, window_sec=live.echo_window_sec, cooldown_sec=live.echo_cooldown_sec,
        )
        if not hit:
            return
        target = adapter.target_of(facts.conversation)
        target["_response_purpose"] = AMBIENT
        context = OutboundSendContext(
            idempotency_key=f"echo:{facts.message_id}", conversation_key=facts.conversation.conversation_key,
        )
        try:
            await adapter.outbox.post_text(target, text, context=context)
        except SendError as error:
            # 跟读没发出去无所谓，不值得惊动谁。
            logger.debug("feishu echo not sent: %s", error)
            return
        adapter.echoes.echoed(arrival.chat_id, hit, now)

    def _refund(self, chat_id: str, stamp: float | None) -> None:
        # 没交出去的插话不算数，不占主动回复的额度。
        if stamp is not None:
            self._adapter.presence.refund_proactive(chat_id, stamp)

    async def _arrive(self, message: IncomingMessage) -> Arrival | None:
        adapter = self._adapter
        for mention in message.mentions:
            adapter.directory.learn(mention.open_id, mention.name)
        fetched = await self._look_up(message)
        arrival = self.arrival_of(message, fetched.quoted, fetched.content)
        facts = arrival.facts
        if not self._allowed(arrival):
            if facts.conversation.is_private and adapter.live.private_denied_reply:
                await adapter.reply(arrival, adapter.live.private_denied_reply, purpose="denied")
            return None
        self._remember_resources(arrival)
        if not facts.conversation.is_group or not facts.text.strip():
            return arrival
        return replace(arrival, history_seq=adapter.history.append(message.chat_id, self._history_line(facts)))

    def _remember_resources(self, arrival: Arrival) -> None:
        """记下这条带的图片和文件在哪：下一句「看看这张图」自己不带图，要靠它找回来。"""
        adapter = self._adapter
        facts = arrival.facts
        conversation_key = facts.conversation.conversation_key
        books = {MEDIA_IMAGE: adapter.recent_images, MEDIA_FILE: adapter.recent_files}
        for resource in arrival.content.resources:
            book = books.get(resource.media)
            if book is None:
                continue
            book[conversation_key].append(RecentAttachmentEntry(
                {"message_id": facts.message_id, "resource": resource},
                time.time(), facts.sender.platform_id, facts.message_id,
            ))
            book.touch(conversation_key)

    def _recent(self, book: Any, facts: InboundFacts, *, max_age_sec: float, max_items: int) -> list[dict[str, Any]]:
        return select_recent_attachment_entries(
            book.get(facts.conversation.conversation_key, ()),
            sender_id=facts.sender.platform_id, now=time.time(), max_age_seconds=max_age_sec, max_items=max_items,
        )

    async def _recalled(self, arrival: Arrival, user_text: str) -> list[tuple[str, Resource]]:
        """这句话指着一张图或一个文件，自己却没带：找同一个人刚发的那条。引用了别的消息的不找，它有自己的指向。"""
        live = self._adapter.live
        facts = arrival.facts
        carried = bool(arrival.content.resources or (arrival.quoted is not None and arrival.quoted.content.resources))
        quoted_id = arrival.message.parent_id or None
        found: list[dict[str, Any]] = []
        if should_fallback_to_recent_attachments(
            has_attachments=carried, input_enabled=live.enable_image_input,
            looks_like_query=looks_like_image_query(user_text), reply_message_id=quoted_id,
        ):
            # 图常常是紧跟着这句话的下一条：等一等，让它先到。
            if live.image_wait_after_text_sec > 0:
                await asyncio.sleep(live.image_wait_after_text_sec)
            found = self._recent(
                self._adapter.recent_images, facts,
                max_age_sec=RECENT_IMAGE_MAX_AGE_SEC, max_items=live.max_images_per_turn,
            )
        # 文件不等：那条消息早就发完了，不像图那样可能还在路上。
        if should_fallback_to_recent_attachments(
            has_attachments=carried or bool(found), input_enabled=live.enable_file_input,
            looks_like_query=looks_like_file_query(user_text), reply_message_id=quoted_id,
        ):
            found = self._recent(
                self._adapter.recent_files, facts,
                max_age_sec=RECENT_FILE_MAX_AGE_SEC, max_items=live.max_files_per_turn,
            )
        return [(str(item["message_id"]), item["resource"]) for item in found]

    async def _look_up(self, message: IncomingMessage) -> _Fetched:
        """把发话人的名字、群主群管、被引用的那条和合并转发里的聊天记录查回来，一起等，过时不候。"""
        adapter = self._adapter
        chat_id = message.chat_id if message.is_group else ""
        lookups: list[Any] = [adapter.directory.resolve([message.sender_id], chat_id=chat_id)]
        if chat_id:
            lookups.append(adapter.directory.chat(chat_id))
        quoted = asyncio.ensure_future(self._quoted(message.parent_id))
        unfolded = asyncio.ensure_future(self._forwarded(message))
        try:
            await asyncio.wait_for(asyncio.gather(*lookups, quoted, unfolded), _LOOKUP_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            logger.info("feishu lookups timed out for message %s", message.message_id)
        except _FETCH_FAILURES as error:
            logger.info("feishu lookups failed for message %s: %s", message.message_id, error)
        return _Fetched(_outcome(quoted), _outcome(unfolded))

    async def _quoted(self, parent_id: str) -> Quoted | None:
        adapter = self._adapter
        if not parent_id:
            return None
        said = adapter.card_texts.get(parent_id)
        if said is not None:
            return Quoted(parent_id, Readable(said), "", True)
        cached = adapter.quoted_cache.get(parent_id)
        if cached is not None:
            return cached
        try:
            items = await im.get_message(adapter.api, parent_id)
        except _FETCH_FAILURES as error:
            logger.info("feishu quoted message unavailable: %s", error)
            return None
        parent = fetched_message(items[0]) if items else None
        if parent is None:
            return None
        from_bot = parent.sender_is_bot and parent.sender_id == adapter.settings.app_id
        for mention in parent.mentions:
            adapter.directory.learn(mention.open_id, mention.name)
        unfolded = await self._unfolded(parent, items[1:])
        quoted = Quoted(
            parent_id,
            self._readable(parent) if unfolded is None else unfolded,
            "" if parent.sender_is_bot else parent.sender_id,
            from_bot,
            unfolded=unfolded is not None,
        )
        adapter.quoted_cache.put(parent_id, quoted)
        return quoted

    async def _forwarded(self, message: IncomingMessage) -> Readable | None:
        """这条是合并转发时，把里面的聊天记录取回来。取不回来给 None，正文就只剩那句占位。"""
        if message.message_type != forwarded.MERGE_FORWARD:
            return None
        try:
            items = await im.get_message(self._adapter.api, message.message_id)
        except _FETCH_FAILURES as error:
            logger.info("feishu merged forward unavailable: %s", error)
            return None
        return await self._unfolded(message, items[1:])

    async def _unfolded(self, message: IncomingMessage, items: list[Any]) -> Readable | None:
        """合并转发展开成的聊天记录；不是合并转发、或者里面一条都读不出来，给 None。"""
        if message.message_type != forwarded.MERGE_FORWARD:
            return None
        children = forwarded.direct_children(message.message_id, items)
        if not children:
            return None
        adapter = self._adapter
        senders = [child.sender_id for child in children if not child.sender_is_bot]
        # 名字查得慢也不该连聊天记录一起丢：过时就按没名字的排。
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(adapter.directory.resolve(senders), _FORWARD_NAMES_TIMEOUT_SEC)
        # 子消息里的图片和文件接口取不了，所以不带资源。
        return Readable(forwarded.unfold(
            children, speaker=self._forward_speaker, text_of=self._forward_text,
            line_limit=adapter.live.history_text_limit,
        ))

    def _forward_speaker(self, child: IncomingMessage) -> str:
        adapter = self._adapter
        if child.sender_is_bot:
            return forwarded.BOT_SENDER
        name = adapter.name_of(child.sender_id)
        if not name:
            return forwarded.SENDER_PLACEHOLDER
        # 转来的多是和这里无关的人，不为他们新开别名；已经认识的才带上，模型好对上号。
        alias = adapter.aliases.user_alias_of(child.sender_id)
        shown = inbound_text.sanitize_name(name)
        return f"{shown}({alias})" if alias else shown

    def _forward_mention(self, mention: Mention) -> str:
        name = self._adapter.name_of(mention.open_id, said=mention.name)
        return inbound_text.sanitize_name(name) if name else forwarded.SENDER_PLACEHOLDER

    def _forward_text(self, child: IncomingMessage) -> str:
        # 那段聊天里 @ 的是不是这个机器人无关紧要，都按名字写出来。
        return readable(child, bot_open_id="", name_of=self._forward_mention).text

    def _mention_text(self, mention: Mention) -> str:
        """被 @ 的人写成「名字(别名)」：模型要再 @ 他时，别名是唯一认得回来的写法。"""
        adapter = self._adapter
        alias = adapter.aliases.user_alias(mention.open_id)
        name = adapter.anonymize(adapter.name_of(mention.open_id, said=mention.name))
        return f"{inbound_text.sanitize_name(name)}({alias})" if name else alias

    def _readable(self, message: IncomingMessage) -> Readable:
        return readable(message, bot_open_id=self._adapter.bot_open_id, name_of=self._mention_text)

    def conversation_of(self, message: IncomingMessage) -> InboundConversation:
        if message.is_group:
            return self.group_conversation(message.chat_id)
        conversation = self._conversation(CHANNEL_PRIVATE, TARGET_USER, message.sender_id, PRIVATE_CHANNEL)
        self._adapter.routes.remember_private_chat(message.sender_id, message.chat_id)
        return conversation

    def group_conversation(self, chat_id: str) -> InboundConversation:
        """一个群的会话，顺手记下它的去向和别名：往这个群发东西、在历史里称呼它都靠这两样。"""
        conversation = self._conversation(CHANNEL_GROUP, TARGET_CHAT, chat_id, GROUP_CHANNEL)
        self._adapter.aliases.group_alias(chat_id)
        return conversation

    def _conversation(self, kind: str, target_kind: str, raw_id: str, channel: str) -> InboundConversation:
        adapter = self._adapter
        real = real_key(target_kind, raw_id)
        stable = adapter.stable_key(real)
        adapter.routes.remember(stable, real)
        return InboundConversation(
            platform=FEISHU.id, channel=channel, kind=kind, raw_id=raw_id,
            conversation_key=stable, real_conversation_key=real,
        )

    def arrival_of(
        self, message: IncomingMessage, quoted: Quoted | None = None, content: Readable | None = None,
    ) -> Arrival:
        """content 是另外查回来的正文（展开的合并转发），不给就按消息自带的读。"""
        adapter = self._adapter
        conversation = self.conversation_of(message)
        content = self._readable(message) if content is None else content
        sender_id = message.sender_id
        facts = InboundFacts(
            sender=InboundSender(
                platform_id=sender_id,
                alias=adapter.aliases.user_alias(sender_id),
                display_name=adapter.name_of(sender_id),
                group_role=adapter.directory.role_in(message.chat_id, sender_id) if conversation.is_group else "",
                listed_admin=adapter.is_admin(sender_id),
            ),
            conversation=conversation,
            self_id=adapter.account,
            message_id=message.message_id,
            text=content.text,
            mentions=content.mentioned,
            mentions_self=content.mentions_bot,
            reply_to=message.parent_id,
            reply_to_self=bool(quoted and quoted.from_bot) or adapter.sent_by_bot(message.parent_id),
            sent_at=message.sent_at or time.time(),
            extra={"thread_id": message.thread_id, "external": message.external},
        )
        return Arrival(message, facts, content, quoted)

    def _allowed(self, arrival: Arrival) -> bool:
        """名单为空就是不设限。管理员不受名单限制：他得先能说上话，才拿得到要填进名单的 ID。"""
        live = self._adapter.live
        facts = arrival.facts
        if facts.sender.listed_admin:
            return True
        if facts.conversation.is_group:
            return not live.allowed_chats or facts.conversation.raw_id in live.allowed_chats
        return not live.allowed_private_users or facts.sender.platform_id in live.allowed_private_users

    def _speaker(self, facts: InboundFacts) -> str:
        return inbound_text.sanitize_name(self._adapter.anonymize(facts.sender.display_name) or facts.sender.alias)

    def _history_line(self, facts: InboundFacts) -> str:
        adapter = self._adapter
        text = inbound_text.compact_text(adapter.anonymize(facts.text), adapter.live.history_text_limit)
        return inbound_text.history_line(
            timestamp=facts.sent_at, name=self._speaker(facts), alias=facts.sender.alias, text=text,
        )

    def trigger_config(self, settings: Any = None) -> TriggerConfig:
        return with_group_settings(TriggerConfig.from_live(self._adapter.live), settings)

    def decide(self, facts: InboundFacts, *, now: float | None = None, roll: float = 1.0) -> TriggerDecision:
        """只看这一条该不该回，不记账、不问模型。"""
        adapter = self._adapter
        stamp = time.time() if now is None else now
        return evaluate(
            TriggerInput.from_facts(facts, now=stamp, roll=roll), self.trigger_config(), adapter.cooldown,
            presence=adapter.presence,
        )

    async def _continued(self, arrival: Arrival, metadata: Mapping[str, Any]) -> _Turn | None:
        """同一个人在连发窗口里接着说的一条：不用再叫它，跟着还没交出去的那条走。不是这种情况给 None。"""
        adapter = self._adapter
        features = adapter.features
        if not metadata or not features.coordinator.can_continue(metadata["actor"], metadata.get("reply_ref", "")):
            return None
        waiting: Pending = features.coordinator.bursts[metadata["actor"]["scope"]].item
        own = self.decide(arrival.facts)
        direct = own.explicit or not waiting.ambient
        if features.blocked(metadata, direct=direct):
            return None
        return _Turn(
            ambient=not direct, source=own.source if own.explicit else waiting.trigger_source,
            prefixed=own.signal == SIGNAL_PREFIX,
            action=await response_policy.continued(features, adapter.bot, arrival.facts, waiting.route_hints),
        )

    async def _judge_group(self, arrival: Arrival, metadata: Mapping[str, Any]) -> _Turn | None:
        """群里这一条回不回。回的话说出它算哪种、记下了哪笔主动回复，不回返回 None。"""
        adapter = self._adapter
        facts = arrival.facts
        chat_id = arrival.chat_id
        config = self.trigger_config(metadata.get("policy", {}).get("settings") if metadata else None)
        entered = TriggerInput.from_facts(facts, now=time.time(), roll=random.random())
        decision = evaluate(entered, config, adapter.cooldown, presence=adapter.presence)
        observe(entered, decision, adapter.presence)
        if metadata and adapter.features.blocked(metadata, direct=decision.explicit):
            return None
        merged = 1
        asked = decision.awaits_quiet() or decision.awaits_llm_intent()
        if decision.awaits_quiet():
            wait = await adapter.quiet_waits.join(
                chat_id, wait_sec=config.quiet_wait_sec, max_wait_sec=config.quiet_max_wait_sec,
            )
            if wait is None:
                return None
            merged = wait.count
        coordinated = response_policy.enabled(metadata)
        verdict = None
        if asked:
            verdict = await self._ask_model(arrival, config, decision, merged, coordinated=coordinated)
            decision = resolve_llm_intent(
                replace(entered, now=time.time()), config, adapter.cooldown, presence=adapter.presence,
                agreed=verdict.agreed, reason=verdict.reason,
            )
            if not decision.triggered:
                logger.debug(
                    "feishu intent declined chat=%s decided=%s blocked_by=%s reason=%s",
                    adapter.aliases.group_alias(chat_id), verdict.decided, decision.blocked_by, decision.reason,
                )
        elif coordinated and decision.triggered and not self._looks_like_command(facts.text, decision):
            # 开了回复策略，叫它的那条也过一遍判断：贴个表态、短短回一句还是当成要办的事，由判断定。
            verdict = await self._ask_model(arrival, config, decision, merged, coordinated=True)
        action = response_policy.ACTION_REPLY
        if coordinated and verdict is not None:
            action = await self._respond_by_policy(
                arrival, metadata, verdict,
                presence_active=config.presence_active, density_blocked=decision.blocked_by == BLOCKED_BY_DENSITY,
            )
            if action == response_policy.ACTION_IGNORE:
                return None
        if not decision.triggered:
            if decision.blocked_by == BLOCKED_BY_DENSITY:
                logger.info("feishu interjection skipped, proactive quota used up: %s", decision.reason)
            return None
        accepted = replace(entered, now=time.time())
        return _Turn(
            ambient=not decision.explicit, source=decision.source, prefixed=decision.signal == SIGNAL_PREFIX,
            stamp=accept(accepted, decision, cooldown=adapter.cooldown, presence=adapter.presence), action=action,
        )

    def _looks_like_command(self, text: str, decision: TriggerDecision) -> bool:
        if decision.signal == SIGNAL_PREFIX:
            text = strip_trigger_prefix(text, self._adapter.live.trigger_prefixes_strippable)
        return looks_like_command(text)

    def command_text(self, facts: InboundFacts) -> str:
        """冲着它说的话里要当指令认的正文：群里剥掉触发前缀，没叫它的给空串；私聊就是原话。"""
        text = facts.text.strip()
        if not facts.conversation.is_group:
            return text
        decision = self.decide(facts)
        if not decision.explicit:
            return ""
        if decision.signal == SIGNAL_PREFIX:
            return strip_trigger_prefix(text, self._adapter.live.trigger_prefixes_strippable)
        return text

    def _reactions(self) -> Mapping[str, str]:
        """眼下贴得出去的表态；关着就一个都没有。"""
        return REACTIONS if self._adapter.live.enable_reactions else {}

    async def _respond_by_policy(
        self, arrival: Arrival, metadata: Mapping[str, Any], verdict: Any, *,
        presence_active: bool, density_blocked: bool,
    ) -> str:
        """回复策略给这一条定的回应。定了不理、或者贴个表态就算回过了，都给「不理」。"""
        adapter = self._adapter
        action = await response_policy.settle(
            adapter.features, adapter.bot, arrival.facts, verdict, metadata,
            reactions=self._reactions(), presence_active=presence_active, density_blocked=density_blocked,
        )
        if action != response_policy.ACTION_REACT:
            return action
        if await self._react(arrival, verdict.reaction_id, direct=bool(metadata.get("direct"))):
            return response_policy.ACTION_IGNORE
        return await response_policy.reaction_undelivered(adapter.features, adapter.bot, arrival.facts)

    async def _react(self, arrival: Arrival, reaction_id: str, *, direct: bool) -> bool:
        """不开口，只在那条消息上贴个表态。安静期里不贴。"""
        adapter = self._adapter
        facts = arrival.facts
        target = adapter.target_of(facts.conversation, source=facts.message_id)
        target["_response_purpose"] = DIRECT if direct else AMBIENT
        try:
            await adapter.features.check_send(adapter.bot, target)
        except SendError:
            return False
        return await adapter.outbox.react(facts.message_id, [reaction_id])

    async def _ask_model(
        self, arrival: Arrival, config: TriggerConfig, decision: TriggerDecision, merged: int, *,
        coordinated: bool = False,
    ) -> Any:
        """问判断模型这条接不接。coordinated 是开了回复策略：把贴得出去的表态也告诉它，它才选得了「只贴表态」。"""
        adapter = self._adapter
        live = adapter.live
        chat_id = arrival.chat_id
        facts = arrival.facts
        limit = min(_INTENT_CONTEXT_MAX, int(live.llm_intent_context_messages) + max(0, merged - 1))
        # 安静等待到点时这条已经记进窗口：从上下文里摘掉它，合并进来的那几条照样带上。
        lines = [line.text for line in adapter.history[chat_id] if line.seq != arrival.history_seq]
        context = lines[-limit:] if limit > 0 else []
        reactions = reaction_section(FEISHU, CHANNEL_GROUP, self._reactions()) if coordinated else None
        if reactions is not None:
            context.append(reactions.text)
        now = time.time()
        since = adapter.presence.since_bot_spoke(chat_id, now)
        present = adapter.presence.is_present(chat_id, now, config.presence_window_sec)
        return await adapter.client.judge_reply_intent(
            conversation_key=facts.conversation.conversation_key,
            text=adapter.anonymize(facts.text),
            channel=GROUP_CHANNEL,
            context_lines=context,
            bot_names=list(live.name_words),
            speaker=self._speaker(facts),
            node_id=str(live.llm_intent_node_id),
            timeout_sec=float(live.llm_intent_timeout_sec),
            max_inflight=int(live.llm_intent_max_inflight),
            situation={
                "presence": PRESENCE_PRESENT if present else PRESENCE_ABSENT,
                "since_bot_spoke_sec": None if since is None else round(since, 1),
                "merged_messages": max(1, merged),
                "proactive_recent": adapter.presence.proactive_count(chat_id, now, config.proactive_window_sec),
                "proactive_window_sec": config.proactive_window_sec,
                "proactive_limit": config.proactive_max_replies,
                "trigger_source": decision.source or SIGNAL_LLM_INTENT,
            },
        )

    def platform_auth(self, facts: InboundFacts) -> dict[str, Any]:
        group = facts.conversation.is_group
        return {
            "platform": FEISHU.id,
            "user_id": facts.sender.platform_id,
            "is_admin": facts.sender.listed_admin,
            "group_role": facts.sender.group_role if group else "",
            "group_scope": facts.conversation.conversation_key if group else "",
            "bot_scope": self._adapter.account,
        }

    def _enroll(self, facts: InboundFacts) -> None:
        """主动找过它的人才建档：按人存的记忆只给建过档的人加载。"""
        sender = facts.sender
        if enrollable_alias(sender.alias):
            # 就地写：挪到线程里，挨着到的两条谁先交出去就说不准了。
            memory_subjects.record_interaction(
                self._adapter.settings.workspace, sender.alias,
                display_name=sender.display_name,
                private_conversation=private_conversation_key(facts.conversation.conversation_key),
            )

    def memory_hints(self, pending: Pending) -> dict[str, Any]:
        adapter = self._adapter
        subjects = collect_subjects(
            sender_alias=pending.facts.sender.alias,
            anonymized_text=adapter.anonymize(pending.user_text),
            at_user_ids=pending.mentions,
            alias_of_user_id=adapter.aliases.user_alias,
            display_names=memory_subjects.subject_display_names(adapter.settings.workspace),
        )
        return {"subjects": adapter.sticky_subjects.carry(pending.stable_conversation_key, subjects)}

    def output_guide(self, conversation: InboundConversation) -> OutputGuide:
        """按能力声明和眼下的开关给：分条、表态、图表、任务进度，库里有发得出去的图时加上表情包清单。"""
        live = self._adapter.live
        return OutputGuide.of(
            split_section(FEISHU, max_parts=live.max_reply_parts),
            reaction_section(FEISHU, conversation.kind, self._reactions()),
            chart_section(FEISHU, per_reply=CHARTS_PER_CARD) if live.enable_reply_charts else None,
            task_steps_section(FEISHU) if live.enable_task_card else None,
            sticker_section(FEISHU, self._sticker_roster(conversation.conversation_key)),
        )

    def _sticker_roster(self, conversation_key: str) -> list[str]:
        adapter = self._adapter
        live = adapter.live
        rules = RosterRules(
            limit=live.sticker_prompt_limit, probability=live.sticker_send_probability,
            repeat_window_sec=live.sticker_repeat_window_sec,
        )
        if not offered(rules, random.random()):
            return []
        try:
            rows = prompt_roster(
                adapter.sticker_store, conversation_key, rules,
                sendable=lambda row: adapter.outbox.sticker_file(row) is not None,
            )
        except Exception:
            logger.warning("feishu sticker roster unavailable", exc_info=True)
            return []
        return [roster_entry(row) for row in rows]

    async def _download(self, message_id: str, resource: Resource, limit: int) -> im.Download:
        try:
            download = await im.download_resource(
                self._adapter.api, message_id=message_id, key=resource.key, kind=resource.kind,
            )
        except _FETCH_FAILURES as error:
            logger.info("feishu resource download failed: %s", error)
            raise _Rejected("unreadable") from error
        if not download.content:
            raise _Rejected("unreadable")
        if len(download.content) > limit:
            raise _Rejected("too_large")
        return download

    async def _save(self, conversation_key: str, name: str, content: bytes) -> str:
        workspace = self._adapter.settings.workspace
        directory = attachment_dir(workspace, conversation_key)
        path = directory / name

        def write() -> None:
            directory.mkdir(parents=True, exist_ok=True)
            write_attachment(path, content)

        try:
            await asyncio.to_thread(write)
        except OSError as error:
            logger.warning("feishu attachment not stored: %s", error)
            raise _Rejected("unreadable") from error
        return path.relative_to(workspace).as_posix()

    async def _image(self, conversation_key: str, message_id: str, resource: Resource) -> dict[str, Any]:
        download = await self._download(message_id, resource, int(self._adapter.live.image_max_bytes))
        mime = sniff_image_mime(download.content)
        suffix = IMAGE_EXT_BY_MIME.get(mime, "")
        if not suffix:
            raise _Rejected("not_an_image")
        path = await self._save(conversation_key, unique_name(suffix=suffix), download.content)
        return {"type": "image", "path": path, "mime_type": mime, "name": f"image{suffix}", "source": _ATTACHMENT_SOURCE}

    async def _file(self, conversation_key: str, message_id: str, resource: Resource) -> dict[str, Any]:
        live = self._adapter.live
        name = safe_attachment_name(resource.name)
        # 先按名字拒：不收的类型没必要下载回来再看。
        reject = inbound_file_reject_reason(name, extra_allowed=live.file_extra_allowed_extensions)
        if reject:
            raise _Rejected(reject)
        download = await self._download(message_id, resource, int(live.file_max_bytes))
        reject = inbound_file_reject_reason(name, download.content, extra_allowed=live.file_extra_allowed_extensions)
        if reject:
            raise _Rejected(reject)
        path = await self._save(conversation_key, unique_name(name), download.content)
        return {
            "type": "file", "path": path, "mime_type": download.content_type or "application/octet-stream",
            "name": name, "source": _ATTACHMENT_SOURCE,
        }

    async def _media(self, conversation_key: str, message_id: str, resource: Resource) -> dict[str, Any]:
        """语音和视频原样落盘：模型自己听、自己看，这里不转码也不转写。"""
        live = self._adapter.live
        limit = live.audio_max_bytes if resource.media == MEDIA_AUDIO else live.video_max_bytes
        download = await self._download(message_id, resource, int(limit))
        mime = sniff_media_mime(download.content, resource.media)
        suffix = MEDIA_EXT_BY_MIME.get(mime, "")
        if not suffix:
            raise _Rejected("not_playable")
        path = await self._save(conversation_key, unique_name(suffix=suffix), download.content)
        return {
            "type": resource.media, "path": path, "mime_type": mime,
            "name": safe_attachment_name(resource.name, f"{resource.media}{suffix}"), "source": _ATTACHMENT_SOURCE,
        }

    def _intake(self) -> dict[str, _Intake]:
        live = self._adapter.live
        return {
            MEDIA_IMAGE: _Intake(live.enable_image_input, live.max_images_per_turn, self._image),
            MEDIA_FILE: _Intake(live.enable_file_input, live.max_files_per_turn, self._file),
            MEDIA_AUDIO: _Intake(live.enable_audio_input, live.max_audio_per_turn, self._media),
            MEDIA_VIDEO: _Intake(live.enable_video_input, live.max_videos_per_turn, self._media),
        }

    async def attachments_of(
        self, arrival: Arrival, recalled: Sequence[tuple[str, Resource]] = (), *, quoted: bool = True,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """这条消息、它引用的那条和为它找回来的那几样里的图片、文件、语音、视频，落进工作区。

        返回附件和没收下的说明。quoted 给假就只收这条自己带的。
        """
        intake = self._intake()
        conversation_key = arrival.facts.conversation.conversation_key
        sources = [(arrival.message.message_id, resource) for resource in arrival.content.resources]
        if quoted and arrival.quoted is not None:
            sources.extend((arrival.quoted.message_id, resource) for resource in arrival.quoted.content.resources)
        sources.extend(recalled)
        wanted = [
            source
            for media, rule in intake.items() if rule.enabled
            for source in [s for s in sources if s[1].media == media][:rule.per_turn]
        ]
        attachments: list[dict[str, Any]] = []
        notes: list[str] = []
        for message_id, resource in wanted:
            try:
                attachments.append(await intake[resource.media].collect(conversation_key, message_id, resource))
            except _Rejected as rejected:
                notes.append(f"{_resource_label(resource)}：{_DOWNLOAD_NOTES[rejected.code]}")
        return attachments, list(dict.fromkeys(notes))

    def _quote_text(self, quoted: Quoted | None) -> list[str]:
        if quoted is None or not quoted.content.text:
            return []
        adapter = self._adapter
        if quoted.from_bot or not quoted.sender_id:
            speaker = inbound_text.BOT_NAME if quoted.from_bot else "其他机器人"
        else:
            alias = adapter.aliases.user_alias(quoted.sender_id)
            name = adapter.anonymize(adapter.name_of(quoted.sender_id))
            speaker = f"{inbound_text.sanitize_name(name)}({alias})" if name else alias
        text = adapter.anonymize(quoted.content.text)
        # 展开的聊天记录一行一条、各行已经压过：再压成一行就读不出谁说了什么。
        if not quoted.unfolded:
            text = inbound_text.compact_text(text, adapter.live.history_text_limit)
        return inbound_text.quote_block(f"{speaker}: {text}")

    def request_line(self, facts: InboundFacts, user_text: str) -> str:
        return inbound_text.request_line(self._speaker(facts), facts.sender.alias, self._adapter.anonymize(user_text))

    def compose(self, arrival: Arrival, user_text: str, *, ambient: bool, notes: list[str]) -> _Composed:
        """拼出交给核心的正文。"""
        adapter = self._adapter
        facts = arrival.facts
        covered = -1
        history: list[str] = []
        if facts.conversation.is_group:
            pending = adapter.history.pending(arrival.chat_id)
            # 水位照样盖过触发的那一行：它随指令块进了对话历史，下一轮不该再当历史重发。
            covered = pending.covered_seq
            history = inbound_text.history_block(pending, exclude_seq=arrival.history_seq)
        quote = self._quote_text(arrival.quoted)
        request = self.request_line(facts, user_text)
        text = inbound_text.compose(
            history=history,
            quote=quote,
            identity=inbound_text.identity_lines(
                alias=facts.sender.alias,
                display_name=adapter.anonymize(facts.sender.display_name) or facts.sender.alias,
                is_admin=facts.sender.listed_admin,
                profile=adapter.profiles.of(facts.sender.platform_id),
            ),
            request=request,
            ambient=ambient,
        )
        merge_text = inbound_text.merge_segment(quote, request)
        if notes:
            said = f"\n\n{_ATTACHMENT_NOTES_HEADING}\n" + "\n".join(notes)
            text, merge_text = text + said, merge_text + said
        return _Composed(text, merge_text, covered)

    def _quotes_trigger(self, pending: Pending) -> bool:
        """回复要不要引用触发它的那条。话题里的消息总是引用：不引用就落到话题外面去了。"""
        if pending.facts.extra.get("thread_id"):
            return True
        live = self._adapter.live
        return bool(live.reply_to_trigger and pending.trigger_source in live.reply_to_trigger_sources)

    async def _ready(self, arrival: Arrival, turn: _Turn) -> Pending:
        """把放行的一条备成能交出去的样子：附件取回来登记上，正文拼好。"""
        adapter = self._adapter
        facts = arrival.facts
        user_text = facts.text
        if turn.prefixed:
            user_text = strip_trigger_prefix(user_text, adapter.live.trigger_prefixes_strippable)
        attachments, notes = await self.attachments_of(arrival, await self._recalled(arrival, user_text))
        if not attachments and looks_like_image_query(user_text):
            notes.append(IMAGE_UNBOUND_HINT)
        await adapter.features.register_attachments(adapter.bot, facts, attachments)
        composed = self.compose(arrival, user_text, ambient=turn.ambient, notes=notes)
        channel_id = arrival.chat_id if facts.conversation.is_group else ""
        return Pending(
            bot=adapter.bot, facts=facts, text=composed.text, merge_text=composed.merge_text, user_text=user_text,
            attachments=attachments, ambient=turn.ambient, trigger_source=turn.source,
            refs=[facts.message_id], mentions=tuple(facts.mentions),
            history_watermark=composed.covered,
            watermark_generation=adapter.session_state.watermark_generation(channel_id) if channel_id else None,
            stamp=turn.stamp, action=turn.action,
        )

    async def _hand_over(self, pending: Pending, metadata: Mapping[str, Any]) -> bool:
        """交出去之前先过连发窗口：同一个人接着发的并成一条。会话没开窗口、功能服务不在就直接交。"""
        features = self._adapter.features
        settings = metadata.get("policy", {}).get("settings", {}) if metadata else {}
        if float(settings.get("merge_window_sec", 0) or 0) > 0:
            # 窗口里的这几秒进程要是没了，重启后照落盘的这份补交。
            features.stage_burst(pending)
            pending.staged = True
        return await features.coordinator.submit(
            pending, settings, pending.merge_identity(), self.deliver, self._absorb,
        )

    def _absorb(self, waiting: Pending, later: Pending) -> None:
        adapter = self._adapter
        refunded = waiting.absorb(later)
        # 两条并成一轮只回一次，前一条记下的那笔主动回复退回去。
        self._refund(later.facts.conversation.raw_id, refunded)
        if waiting.staged or later.staged:
            # 落盘的那份跟着换成并好的；没落过盘的不落，交出去之后没人删它。
            adapter.features.stage_burst(waiting)
            waiting.staged = True

    async def deliver(self, pending: Pending) -> bool:
        """备好的一条从这里出去。开了排队就排进去，同一个会话一次只处理一件；没开直接交给核心。"""
        adapter = self._adapter
        if not adapter.live.enable_queue:
            return await self.submit_now(pending)
        queued = await adapter.queue.put(
            pending.stable_conversation_key, pending,
            identity_of=Pending.merge_identity, merge=self._absorb,
            discard=lambda waiting, incoming: yields_to_queued(waiting.purpose, incoming.purpose),
        )
        if not queued:
            self.discard(pending)
        # 排上了、让给了排着的正式请求，都不算没收下。
        return True

    def discard(self, pending: Pending) -> None:
        """一件不会再交出去的：退掉它记下的主动回复，落盘的那份也删掉，重启后不再补交。"""
        self._refund(pending.facts.conversation.raw_id, pending.stamp)
        self._settle_staged(pending)

    def _settle_staged(self, pending: Pending) -> None:
        if pending.staged:
            self._adapter.features.burst_store.remove(pending.stable_conversation_key, pending.refs)

    async def submit_now(self, pending: Pending) -> bool:
        """把备好的一条交给核心，返回核心收没收下。没交出去的不占主动回复的额度。"""
        chat_id = pending.facts.conversation.raw_id
        try:
            accepted = await self._submit(pending)
        except Exception:
            self._refund(chat_id, pending.stamp)
            raise
        if not accepted:
            self._refund(chat_id, pending.stamp)
        return accepted

    def _turn_data(self, pending: Pending) -> dict[str, Any]:
        """一轮触发上记的平台数据：回复发到哪、谁发起的、要办的是什么、这一轮按什么路由。"""
        facts = pending.facts
        target = self._adapter.target_of(
            facts.conversation, source=facts.message_id,
            reply_to=facts.message_id if self._quotes_trigger(pending) else "",
            # 能触发机器人的人都能让模型写出 @全体成员，只有名单管理员触发的才真的提及。
            mention_everyone=facts.sender.listed_admin,
        )
        target["_response_purpose"] = pending.purpose
        return {
            "target": target, PROACTIVE_STAMP: pending.stamp,
            ROUTE_HINTS: pending.route_hints, SENDER: facts.sender.platform_id,
            REQUEST: inbound_text.compact_text(pending.user_text, _REQUEST_CHARS),
        }

    def _note_watermark(self, pending: Pending, inbound_seq: int) -> None:
        """这条带出的群历史记到哪了。有序号的等核心真收下再推进，没有序号可等的就地推进。"""
        conversation = pending.facts.conversation
        covered, generation = pending.history_watermark, pending.watermark_generation
        if not conversation.is_group or covered < 0:
            return
        session_state = self._adapter.session_state
        chat_id = conversation.raw_id
        if inbound_seq:
            session_state.register_watermark(inbound_seq, chat_id, covered, generation=generation)
        elif generation == session_state.watermark_generation(chat_id):
            session_state.advance_watermark(chat_id, covered)

    async def _preempt(self, pending: Pending, memory: Mapping[str, Any], guide: Mapping[str, Any]) -> bool:
        """上一条还没答完：把这条接进正在跑的那件任务，不另开一件。接上了给真。"""
        adapter = self._adapter
        facts = pending.facts
        conversation = facts.conversation
        taken = await preempt_running(
            adapter.client, adapter.session_state, conversation.conversation_key,
            is_dm=conversation.is_private,
            same_sender=lambda trigger: same_id(trigger.platform_data.get(SENDER), facts.sender.platform_id),
            route_hints=pending.route_hints, message=pending.text, attachments=pending.attachments or None,
            memory_hints=lambda: memory, output_guide=guide,
        )
        if taken is None:
            return False
        task, trigger = taken
        adapter.reply_waiters.bind(conversation.conversation_key, int(task.source_inbound_seq or 0))
        # 打断不产生新的序号：那一轮登记的触发换成这一条，回复才对着它、引用它，提示也从头算。
        await adapter.working.lift(trigger)
        interrupted = trigger.platform_data.get(PROACTIVE_STAMP)
        trigger.platform_data.clear()
        trigger.platform_data.update(self._turn_data(pending))
        if interrupted is not None and interrupted != pending.stamp:
            # 两条并成一轮只回一次，被打断那条记下的主动回复退回去。
            self._refund(conversation.raw_id, interrupted)
        if not pending.ambient:
            adapter.spawn(adapter.working.put(trigger))
        # 接进去的这条写进了对话历史，却没有新的序号可等。
        self._note_watermark(pending, 0)
        self._settle_staged(pending)
        return True

    async def _submit(self, pending: Pending) -> bool:
        adapter = self._adapter
        facts = pending.facts
        conversation = facts.conversation
        if not pending.ambient:
            # 核心接到这一条就按名册筛要加载谁的档案，建档得赶在交出去之前。
            self._enroll(facts)
        # 说明里的表情包清单是掷出来的，接不进正在跑的任务时照同一份提交。
        memory = self.memory_hints(pending)
        guide = self.output_guide(conversation).payload()
        if adapter.live.enable_preempt and await self._preempt(pending, memory, guide):
            return True
        result = await adapter.client.submit_inbound(
            channel=conversation.channel,
            conversation_key=conversation.conversation_key,
            text=pending.text,
            message_id=facts.message_id,
            attachments=pending.attachments or None,
            use_context=True,
            entry_node_id=adapter.settings.entry_node_id,
            platform_auth=self.platform_auth(facts),
            route_hints={
                "platform": FEISHU.id,
                "channel": conversation.channel,
                "has_image": any(item["type"] == "image" for item in pending.attachments),
                "target_type": conversation.kind,
                **pending.route_hints,
            },
            memory_hints=memory,
            output_guide=guide,
            request_text=self.request_line(facts, pending.user_text),
        )
        if not result.session_id or not result.accepted:
            return False
        self._settle_staged(pending)
        adapter.barriers.note_inbound(result.inbound_seq)
        adapter.reply_waiters.bind(conversation.conversation_key, int(result.inbound_seq or 0))
        self._note_watermark(pending, int(result.inbound_seq or 0))
        adapter.session_state.register_session(conversation.conversation_key, result.session_id)
        if result.inbound_seq:
            trigger = TriggerInfo(
                inbound_seq=result.inbound_seq,
                conversation_key=conversation.conversation_key,
                session_id=result.session_id,
                is_dm=conversation.is_private,
                platform_data=self._turn_data(pending),
            )
            adapter.session_state.register_trigger(trigger)
            # 没人叫它、由它自己决定插不插话的不贴：贴了又不开口，像是话说到一半。
            if not pending.ambient:
                adapter.spawn(adapter.working.put(trigger))
        return True
