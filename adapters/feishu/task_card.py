"""长任务的那张卡片：步骤、正在跑的工具和用时跟着看板原地更新，答案也写在它上面。"""
from __future__ import annotations

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from adapters._shared.send_guard import OutboundSendContext
from adapters._shared.task_board import PHASE_DONE, PHASE_STOPPED, TaskBoard
from clonoth_sdk.state import TriggerInfo

from . import cardkit, task_view
from .outbound import RenderedPart
from .pictures import Pictures
from .streaming import FAILURES, ReplyDraft

if TYPE_CHECKING:
    from .adapter import FeishuAdapter

logger = logging.getLogger(__name__)

# 连着这么多次写不上去就不再跟了：平台一时限流缓得过来，一直不收就别每秒去撞。
_FAILURES_TOLERATED = 5
_TICK_SEC = 1.0
# 用时过了一分钟显示的是几分几秒，不值得每秒写一次平台。
_SLOW_TICK_SEC = 5.0
_SLOW_AFTER_SEC = 60.0


class TaskCard(ReplyDraft):
    """和回答卡一样能跟着写、能定稿；不一样的是它记着任务的经过，这一轮没有回答也留着，不撤回。"""

    def __init__(
        self, adapter: "FeishuAdapter", target: Mapping[str, Any], context: OutboundSendContext, *,
        trigger: TriggerInfo, board: TaskBoard, title: str, follows_answer: bool,
    ) -> None:
        super().__init__(adapter, target, context)
        self.trigger = trigger
        self.board = board
        self._title = title
        self._follows_answer = follows_answer
        # 看板变了，整张要重画。
        self._stale = True
        # 卡片已经切到流式，答案在往上写。
        self._writing = False
        self._failures = 0
        # 收尾的样子已经换上去了。
        self._sealed = False

    @property
    def _tick_sec(self) -> float:  # type: ignore[override]
        return _TICK_SEC if task_view.status_seconds(self.board) < _SLOW_AFTER_SEC else _SLOW_TICK_SEC

    def show(self, text: str) -> None:
        if self._follows_answer:
            super().show(text)

    def refresh(self) -> None:
        """看板变了，卡片跟着重画。"""
        if not self._closed:
            self._stale = True
            self._wake()

    async def settle(
        self, parts: Sequence[RenderedPart], *, transcript: str, pictures: Pictures | None = None,
    ) -> int:
        self.board.end(PHASE_DONE)
        return await super().settle(parts, transcript=transcript, pictures=pictures)

    async def withdraw(self, outcome: str = PHASE_STOPPED) -> None:
        """这一轮到头了：换成收尾的样子留着。回答没写在卡片上的，卡片上就只有经过。"""
        await self.close()
        self.board.end(outcome)
        if self._carried is not None or self._sealed or self._session is None:
            return
        self._sealed = True
        try:
            await self._session.replace(self._final_card(""))
        except FAILURES as error:
            logger.warning("feishu task card left as it was: %s", error)

    def _card(self, answer: Sequence[Mapping[str, Any]], *, writing: bool, summary: str = "") -> dict[str, Any]:
        view = task_view.TaskView(self.board, self._title, self.trigger.inbound_seq, answer, writing)
        card = task_view.task_card(view, summary=summary)
        if cardkit.card_size(card) <= cardkit.CARD_LIMIT_BYTES:
            return card
        # 装不下就省着画，给答案腾地方。
        return task_view.task_card(replace(view, lean=True), summary=summary)

    def _draft_card(self, text: str) -> dict[str, Any]:
        return self._card([cardkit.answer_element(text)] if text else [], writing=bool(text))

    def _final_card(self, text: str) -> dict[str, Any]:
        if not text:
            return self._card([], writing=False)
        return self._card(self._answer(text), writing=False, summary=self._summary(text))

    def _keeps_following(self, error: BaseException) -> bool:
        self._failures += 1
        self._stale = True
        logger.info("feishu task card update failed (%d in a row): %s", self._failures, error)
        return self._failures < _FAILURES_TOLERATED

    async def _draw(self) -> None:
        text = self._preview(self._wanted) if self._wanted else ""
        stale, self._stale = self._stale, False
        if self._session is None:
            await self._open(self._draft_card(text))
        elif stale or (text and not self._writing):
            # 标题栏只能跟着整张卡片一起换。
            await self._session.replace(self._draft_card(text))
        elif text and text != self._shown:
            await self._session.write_text(cardkit.ANSWER_ELEMENT, text)
        else:
            return
        self._shown, self._writing, self._failures = text, bool(text), 0

    async def _tick(self) -> None:
        if self._stale:
            # 上一次整张没换上去，先补上。
            await self._draw()
            return
        if self._session is None or self.board.ended:
            return
        await self._session.replace_element(
            task_view.STATUS_ELEMENT, task_view.status_element(self.board, writing=self._writing),
        )
        self._failures = 0

    async def _rewrite(self, session: cardkit.CardSession, text: str) -> None:
        await session.replace(self._final_card(text))
        self._shown = text
