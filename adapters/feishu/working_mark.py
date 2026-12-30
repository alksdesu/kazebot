"""触发消息上的「在处理」表态：受理了就贴上，这一轮有了结果再撤，让人知道话已经接到了。"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Mapping

from clonoth_sdk.state import TriggerInfo

from . import im
from .api import ApiError, HttpFailed

if TYPE_CHECKING:
    from .adapter import FeishuAdapter

logger = logging.getLogger(__name__)

WORKING_EMOJI = "Typing"
_FAILURES = (ApiError, HttpFailed)


@dataclass
class _Mark:
    message_id: str
    reaction_id: str = ""
    lifted: bool = False


class WorkingMarks:
    def __init__(self, adapter: "FeishuAdapter") -> None:
        self._adapter = adapter
        # 触发的序号 → 贴在那条消息上的表态。
        self._marks: dict[int, _Mark] = {}

    async def put(self, trigger: TriggerInfo) -> None:
        """在触发的那条消息上贴「在处理」。表态是点缀：关着、贴不上都不拦正事。"""
        target = trigger.platform_data.get("target")
        message_id = str(target.get("source") or "") if isinstance(target, Mapping) else ""
        if not message_id or not self._adapter.live.enable_working_mark:
            return
        mark = self._marks[trigger.inbound_seq] = _Mark(message_id)
        try:
            mark.reaction_id = await im.add_reaction(
                self._adapter.api, message_id=message_id, emoji_type=WORKING_EMOJI,
            )
        except _FAILURES as error:
            logger.info("feishu working mark not added: %s", error)
            self._marks.pop(trigger.inbound_seq, None)
            return
        # 回复比贴表态的应答先到：那时还没有东西可撤，这里补撤。
        if mark.lifted:
            await self._remove(mark)

    async def lift(self, trigger: TriggerInfo) -> None:
        """这一轮到头了：回复发出去了、被取消了，或者等超时了。"""
        mark = self._marks.pop(trigger.inbound_seq, None)
        if mark is None:
            return
        mark.lifted = True
        await self._remove(mark)

    async def lift_all(self) -> None:
        """进程要退了。留在消息上的话，看起来会一直像是还在处理。"""
        marks, self._marks = list(self._marks.values()), {}
        for mark in marks:
            mark.lifted = True
        await asyncio.gather(*map(self._remove, marks))

    async def _remove(self, mark: _Mark) -> None:
        # 先摘掉再去撤：补撤和收尾同时走到这里时只撤一次。
        reaction_id, mark.reaction_id = mark.reaction_id, ""
        if not reaction_id:
            return
        try:
            await im.remove_reaction(self._adapter.api, message_id=mark.message_id, reaction_id=reaction_id)
        except _FAILURES as error:
            logger.info("feishu working mark not removed: %s", error)
