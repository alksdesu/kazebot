"""一轮一张卡片的登记表：回答在写、任务列出了步骤时发哪种卡片，这一轮到头了怎么收。"""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from adapters._shared.send_guard import OutboundSendContext, SendError
from adapters._shared.task_board import PHASE_STOPPED, PHASE_UNATTENDED, TaskBoard
from clonoth_sdk.state import TriggerInfo
from clonoth_sdk.task_activity import TaskActivity
from platforms.ids import same_id

from . import cardkit
from .callbacks import REQUEST, SENDER
from .events import CardClick
from .streaming import ReplyDraft
from .task_card import TaskCard

if TYPE_CHECKING:
    from .adapter import FeishuAdapter

logger = logging.getLogger(__name__)

_TURNS_KEPT = 200
_ANSWER_CARD = "reply-draft"
_TASK_CARD = "task-card"

_ALREADY_OVER = "这个任务已经结束了"
_NOT_YOURS = "只有发起这个任务的人和管理员能停"
_STOPPING = "正在停止"
_NOT_STOPPED = "没停下来，任务可能已经结束了"


def _turn(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class ReplyDrafts:
    def __init__(self, adapter: "FeishuAdapter") -> None:
        self._adapter = adapter
        # 触发的序号 → 那一轮的卡片。
        self._drafts: "OrderedDict[int, ReplyDraft]" = OrderedDict()
        # 触发的序号 → 那一轮任务的看板。模型没列步骤的那些轮只有看板、没有卡片。
        self._boards: "OrderedDict[int, TaskBoard]" = OrderedDict()
        self._dropping: "set[asyncio.Task[None]]" = set()

    def show(self, trigger: TriggerInfo, text: str) -> None:
        """这一轮的回答写到 text 了。不等平台：核心的事件是一个个按序处理的，卡在这里后面的都得等。"""
        draft = self._drafts.get(trigger.inbound_seq) or self._begin_answer(trigger)
        if draft is not None:
            draft.show(text)

    def track(self, trigger: TriggerInfo, activity: TaskActivity) -> bool:
        """这一轮任务里的一个动静，返回有没有任务卡在跟着它。

        看板从第一个动静记起，模型列出步骤了才发卡片：一两步的事不值得占一张。
        """
        if not self._adapter.live.enable_task_card:
            return False
        seq = trigger.inbound_seq
        board = self._boards.get(seq)
        if board is None:
            board = self._boards[seq] = TaskBoard()
            while len(self._boards) > _TURNS_KEPT:
                self._boards.popitem(last=False)
        changed = board.apply(activity)
        draft = self._drafts.get(seq)
        if draft is None and board.main_plan is not None:
            draft = self._begin_task(trigger, board)
        if not isinstance(draft, TaskCard):
            return False
        if changed:
            draft.refresh()
        return True

    async def close(self, trigger: TriggerInfo) -> ReplyDraft | None:
        """这一轮的回答定了：停下预览，把卡片交出来定稿。没有卡片给 None。"""
        draft = self._drafts.get(trigger.inbound_seq)
        if draft is not None:
            await draft.close()
        return draft

    async def conclude(self, trigger: TriggerInfo, outcome: str = PHASE_STOPPED) -> None:
        """这一轮到头了：回复发完了、被取消了，或者等超时了。没成为回复的回答卡撤掉，任务卡换成收尾的样子。"""
        self._boards.pop(trigger.inbound_seq, None)
        draft = self._drafts.pop(trigger.inbound_seq, None)
        if draft is not None:
            await draft.withdraw(outcome)

    async def conclude_all(self) -> None:
        """进程要退了：没收尾的卡片没人接着写了。"""
        drafts, self._drafts = list(self._drafts.values()), OrderedDict()
        self._boards.clear()
        await asyncio.gather(*(draft.withdraw(PHASE_UNATTENDED) for draft in drafts))

    async def on_stop(self, click: CardClick) -> dict[str, Any]:
        """有人点了任务卡上的「停止」。卡片谁都点得到，资格在这里校验。"""
        adapter = self._adapter
        card = self._drafts.get(_turn(click.value.get("turn")))
        if not isinstance(card, TaskCard) or card.board.ended:
            return cardkit.callback_reply(toast=_ALREADY_OVER)
        adapter.config.refresh()
        trigger = card.trigger
        if not (same_id(trigger.platform_data.get(SENDER), click.operator) or adapter.is_admin(click.operator)):
            return cardkit.callback_reply(toast=_NOT_YOURS, kind=cardkit.TOAST_ERROR)
        if not card.board.stopping():
            return cardkit.callback_reply(toast=_STOPPING)
        card.refresh()
        if await self._cancel(trigger):
            return cardkit.callback_reply(toast=_STOPPING, kind=cardkit.TOAST_SUCCESS)
        # 没停成的得让人能再点一次。
        card.board.resume()
        card.refresh()
        return cardkit.callback_reply(toast=_NOT_STOPPED, kind=cardkit.TOAST_WARNING)

    async def _cancel(self, trigger: TriggerInfo) -> bool:
        client = self._adapter.client
        try:
            if trigger.task_id:
                return await client.cancel_task(trigger.task_id)
            # 任务号还没回填：这一轮刚起，按会话停。
            return await client.cancel_active_tasks(trigger.session_id)
        except Exception:
            logger.warning("feishu task card stop request failed", exc_info=True)
            return False

    def _direct_target(self, trigger: TriggerInfo) -> dict[str, Any] | None:
        """这一轮的回复发去哪；不走卡片的给 None。"""
        try:
            target = self._adapter.target_for(trigger.conversation_key, trigger.platform_data)
        except SendError:
            return None
        # 没人叫它、由它自己决定插不插话的不走卡片：写到一半又决定不开口，卡片就白发了。
        return target if target.get("_response_purpose", "direct") == "direct" else None

    @staticmethod
    def _context(trigger: TriggerInfo, kind: str) -> OutboundSendContext:
        return OutboundSendContext(
            idempotency_key=f"{kind}:{trigger.inbound_seq}",
            conversation_key=trigger.conversation_key,
            source_inbound_seq=trigger.inbound_seq,
        )

    def _begin_answer(self, trigger: TriggerInfo) -> ReplyDraft | None:
        adapter = self._adapter
        target = self._direct_target(trigger) if adapter.live.enable_reply_streaming else None
        if target is None:
            return None
        return self._keep(trigger, ReplyDraft(adapter, target, self._context(trigger, _ANSWER_CARD)))

    def _begin_task(self, trigger: TriggerInfo, board: TaskBoard) -> TaskCard | None:
        adapter = self._adapter
        target = self._direct_target(trigger)
        if target is None:
            return None
        card = TaskCard(
            adapter, target, self._context(trigger, _TASK_CARD), trigger=trigger, board=board,
            title=str(trigger.platform_data.get(REQUEST) or ""),
            follows_answer=adapter.live.enable_reply_streaming,
        )
        self._keep(trigger, card)
        return card

    def _keep(self, trigger: TriggerInfo, draft: ReplyDraft) -> ReplyDraft:
        self._drafts[trigger.inbound_seq] = draft
        # 回复进了死信的那一轮没人来收尾，只留最近的。
        while len(self._drafts) > _TURNS_KEPT:
            _, dropped = self._drafts.popitem(last=False)
            self._drop(dropped)
        return draft

    def _drop(self, draft: ReplyDraft) -> None:
        """挤出去的那张也得收掉：任务卡每秒在重画，没人管就一直画下去。"""
        task = asyncio.ensure_future(draft.withdraw(PHASE_UNATTENDED))
        self._dropping.add(task)
        task.add_done_callback(self._dropping.discard)
