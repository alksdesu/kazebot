"""SDK 回调的飞书实现：核心要发回复、要审批、清了上下文时，由这里落到平台上。"""
from __future__ import annotations

import asyncio
import logging
import shutil
from typing import TYPE_CHECKING, Any, Mapping

from adapters._shared.inbound_files import attachment_dir
from adapters._shared.progress_notice import FINAL_REPLY_SENT, due_search_notice, searching
from adapters._shared.send_guard import OutboundSendContext, context_from_sources
from adapters._shared.task_board import PHASE_DONE, PHASE_STOPPED, PHASE_UNATTENDED
from clonoth_sdk.state import TriggerInfo
from clonoth_sdk.task_activity import TaskActivity

from .targets import is_chat, target_id

if TYPE_CHECKING:
    from .adapter import FeishuAdapter
    from .streaming import ReplyDraft

logger = logging.getLogger(__name__)

# 触发时记在 trigger 上的那笔主动回复，模型决定不开口时退回去。
PROACTIVE_STAMP = "proactive_stamp"
# 触发时记在 trigger 上的发起人：新消息要接进这一轮时，靠它认是不是同一个人。
SENDER = "sender_id"
# 触发时记在 trigger 上的那句话的开头，任务卡拿它当标题。
REQUEST = "request"


class FeishuCallbacks:
    """没有状态消息和进度条：子任务的进度回调如实什么都不做，一轮到头的那几个用来撤「在处理」的表态、收掉这一轮的卡片。"""

    def __init__(self, adapter: "FeishuAdapter") -> None:
        self._adapter = adapter

    def _stay_silent(self, trigger: TriggerInfo, target: Mapping[str, Any]) -> None:
        stamp = trigger.platform_data.get(PROACTIVE_STAMP)
        if stamp is not None and is_chat(target):
            self._adapter.presence.refund_proactive(target_id(target), float(stamp))

    async def _end_turn(self, trigger: TriggerInfo, outcome: str = PHASE_STOPPED) -> None:
        await self._adapter.working.lift(trigger)
        await self._adapter.drafts.conclude(trigger, outcome)
        # 排队等这一轮回复的照常放行，不能干等到超时。
        self._adapter.reply_waiters.finished(trigger.inbound_seq)

    async def show_reply_draft(self, trigger: TriggerInfo, text: str) -> None:
        # 答案已经在往外写，搜索提示到此为止。
        trigger.platform_data[FINAL_REPLY_SENT] = True
        self._adapter.drafts.show(trigger, text)

    async def show_task_activity(self, trigger: TriggerInfo, activity: TaskActivity) -> None:
        # 委派出去的任务干活时入口节点没有动静，卡片在跟的这一轮不能被当成超时收掉。
        if self._adapter.drafts.track(trigger, activity):
            trigger.refresh()

    async def send_reply(
        self, trigger: TriggerInfo, text: str, attachments: list[dict[str, Any]], *,
        main_state: Any = None, delivery_context: OutboundSendContext | None = None, **callback_data: Any,
    ) -> None:
        adapter = self._adapter
        draft = await adapter.drafts.close(trigger)
        context = delivery_context or context_from_sources(
            trigger=trigger, main_state=main_state, platform_data=callback_data.get("platform_data"),
        )
        try:
            await self._reply(trigger, text, attachments, context=context, draft=draft)
        except Exception as error:
            # 还会重发的失败留着卡片：重发时接着在它上面定稿，定过的不再发一遍。
            if getattr(error, "retryable", True) is False:
                await adapter.drafts.conclude(trigger, PHASE_UNATTENDED)
            raise
        finally:
            await adapter.working.lift(trigger)
        await adapter.drafts.conclude(trigger, PHASE_DONE)
        adapter.reply_waiters.finished(trigger.inbound_seq)

    async def _reply(
        self, trigger: TriggerInfo, text: str, attachments: list[dict[str, Any]], *,
        context: OutboundSendContext, draft: "ReplyDraft | None",
    ) -> None:
        adapter = self._adapter
        target = adapter.target_for(trigger.conversation_key, trigger.platform_data)
        # 设在取到目标之后：发不出去的回复不该顺带把搜索提示也堵掉。
        trigger.platform_data[FINAL_REPLY_SENT] = True
        if context.no_reply:
            self._stay_silent(trigger, target)
            return
        if text:
            await adapter.outbox.deliver(target, text, context=context, record=True, draft=draft)
        if attachments:
            await adapter.outbox.send_attachments(target, attachments, context=context)

    async def send_intermediate_reply(
        self, trigger: TriggerInfo, text: str, *, delivery_context: OutboundSendContext | None = None,
        **callback_data: Any,
    ) -> None:
        if not text:
            return
        adapter = self._adapter
        target = adapter.target_for(trigger.conversation_key, trigger.platform_data)
        context = delivery_context or context_from_sources(
            trigger=trigger, platform_data=callback_data.get("platform_data"),
        )
        await adapter.outbox.deliver(target, text, context=context, record=False)

    async def send_to_channel(
        self, conversation_key: str, text: str, attachments: list[dict[str, Any]], *,
        node_id: str = "", is_final: bool = True, delivery_context: OutboundSendContext | None = None,
        **callback_data: Any,
    ) -> None:
        adapter = self._adapter
        target = adapter.target_for(conversation_key)
        context = delivery_context or context_from_sources(
            platform_data=callback_data.get("platform_data"), conversation_key=conversation_key,
        )
        if not context.no_reply:
            if text:
                await adapter.outbox.deliver(target, text, context=context, record=True)
            if attachments:
                await adapter.outbox.send_attachments(target, attachments, context=context)
        if is_final:
            # 没有触发可依的最终回复：排队等这一轮的会话靠它放行。
            adapter.reply_waiters.finished(context.source_inbound_seq)

    async def delete_status_message(self, trigger: TriggerInfo) -> None:
        # 等到超时的这一轮不会再有回复。
        await self._end_turn(trigger, PHASE_UNATTENDED)

    async def edit_status_message(self, trigger: TriggerInfo, content: str) -> None:
        # 被取消、被新消息打断：这一轮到此为止。
        await self._end_turn(trigger)

    async def update_progress(self, trigger: TriggerInfo, state: Any) -> None:
        """主任务在联网搜索时发低频的进度提示。"""
        if not searching(state.progress_records):
            return
        adapter = self._adapter
        try:
            target = adapter.target_for(trigger.conversation_key, trigger.platform_data)
            notice = due_search_notice(trigger.platform_data, ambient=target.get("_response_purpose") == "ambient")
            if notice is None:
                return
            context = OutboundSendContext(
                idempotency_key=f"search-progress:{notice.request}:{notice.stage}",
                conversation_key=trigger.conversation_key,
            )
            await adapter.outbox.send_text(target, notice.text, context=context)
        except Exception:
            logger.debug("feishu search progress notice not sent", exc_info=True)

    async def create_child_progress(self, task_key: str, state: Any, **kwargs: Any) -> None:
        return None

    async def update_child_progress(self, task_key: str, state: Any) -> None:
        return None

    async def finalize_child_progress(self, task_key: str, state: Any, status: str, **kwargs: Any) -> None:
        return None

    async def show_approval_ui(
        self, approval_id: str, operation: str, details: dict[str, Any], *,
        conversation_key: str = "", session_id: str = "",
    ) -> None:
        await self._adapter.approval.request(
            approval_id, operation, details, conversation_key=conversation_key, session_id=session_id,
        )

    async def close_approval_ui(self, approval_id: str, *, status: str, comment: str = "") -> None:
        self._adapter.approval.close(approval_id, status=status, comment=comment)

    async def refresh_typing(self, trigger: TriggerInfo) -> None:
        return None

    async def add_reactions(self, trigger: TriggerInfo, reactions: list[str]) -> None:
        target = trigger.platform_data.get("target")
        if isinstance(target, Mapping):
            await self._adapter.outbox.react(str(target.get("source") or ""), reactions)

    async def on_task_created(self, trigger: TriggerInfo, task_id: str) -> None:
        return None

    async def on_restart_signal(self, conversation_key: str) -> None:
        return None

    async def on_context_reset(self, conversation_key: str, reason: str, cleaned_triggers: list[TriggerInfo]) -> None:
        adapter = self._adapter
        for trigger in cleaned_triggers:
            await self._end_turn(trigger)
        adapter.reset_context(conversation_key, reason, cleaned_triggers)
        if reason != "compact":
            # 还排着没轮到的属于清掉的上下文，不能清完之后又交出去。
            for queued in await adapter.queue.drop(conversation_key):
                adapter.inbox.discard(queued)
        if reason != "compact" and adapter.routes.real_key(conversation_key):
            # 历史一清，这个会话收下的附件就再没有东西引用得到。
            received = attachment_dir(adapter.settings.workspace, conversation_key)
            await asyncio.to_thread(shutil.rmtree, received, ignore_errors=True)

    async def on_engine_restarted(self, payload: dict[str, Any]) -> None:
        self._adapter.engine_restarted()
