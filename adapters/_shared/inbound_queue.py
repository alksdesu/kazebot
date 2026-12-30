"""排队处理入站消息的工人，和「上一件回完了没有」的账。

同一会话一次只处理一件；可以等它的回复发完，再放这个会话的下一件。
"""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, ContextManager, Coroutine, Hashable, TypeVar

from adapters._shared.conversation_queue import ConversationQueue

logger = logging.getLogger(__name__)

_COMPLETED_KEPT = 512
_DIRECT = "direct"
_AMBIENT = "ambient"

Item = TypeVar("Item")


@dataclass
class ReplyWaiter:
    event: asyncio.Event
    inbound_seq: int = 0


class ReplyWaiters:
    """哪个会话在等哪一轮的回复发完。"""

    def __init__(self) -> None:
        self.waiting: dict[Hashable, ReplyWaiter] = {}
        # 回完得比登记还早的那几轮：登记时一查就知道不用等了。
        self.completed: "OrderedDict[int, None]" = OrderedDict()

    def expect(self, conversation: Hashable) -> ReplyWaiter:
        waiter = self.waiting[conversation] = ReplyWaiter(asyncio.Event())
        return waiter

    def bind(self, conversation: Hashable, inbound_seq: int) -> None:
        """这个会话在等的就是这一轮。"""
        waiter = self.waiting.get(conversation)
        if waiter is not None and inbound_seq > 0:
            waiter.inbound_seq = inbound_seq
            if inbound_seq in self.completed:
                waiter.event.set()

    def finished(self, inbound_seq: int) -> None:
        """这一轮的回复发完了，或者定了不回：等它的那个会话可以放下一件了。"""
        if inbound_seq <= 0:
            return
        self.completed[inbound_seq] = None
        self.completed.move_to_end(inbound_seq)
        while len(self.completed) > _COMPLETED_KEPT:
            self.completed.popitem(last=False)
        for waiter in self.waiting.values():
            if waiter.inbound_seq == inbound_seq:
                waiter.event.set()

    def dismiss(self, conversation: Hashable, waiter: ReplyWaiter | None) -> None:
        if waiter is not None and self.waiting.get(conversation) is waiter:
            self.waiting.pop(conversation, None)


@dataclass(frozen=True)
class WorkerRules:
    """处理一件期间用的那几项，取到件之后读一次。"""

    wait_for_reply: bool
    reply_timeout_sec: float
    interval_sec: float


def yields_to_queued(queued_purpose: str, incoming_purpose: str) -> bool:
    """同会话里已经有正式请求在排队，插话就不再排：等它轮到，正式请求的回复已经把话接过去了。

    合进正式请求也不行：后来那件的引用和来源会盖掉前一件，正式请求的回复就成了在回插话那条。
    """
    return incoming_purpose == _AMBIENT and queued_purpose == _DIRECT


def worker_should_exit(queue: ConversationQueue[Any], target: int, index: int) -> bool:
    """下标为 index 的工人该不该退。target 是眼下该有几个工人，队列关着是 0。

    缩容时多出来的那几个立刻退；整个队列关掉时最后一批先把排着的清完再退，关开关不该让排着的消息无声消失。
    只当 take 的退出判定用：持着队列锁读排队件数才不会过期。
    """
    if index < target:
        return False
    return target > 0 or not queue


async def reconcile_workers(
    tasks: dict[int, "asyncio.Task[None]"],
    queue: ConversationQueue[Any],
    target: int,
    spawn: Callable[[int], Coroutine[Any, Any, None]],
) -> int | None:
    """把工人数对齐到 target。动了给原来跑着几个，没动给 None。

    扩容立刻起；缩容只叫醒它们，让每个工人在自己的安全点退出，直接取消会打断正在提交的那一条。
    tasks 按下标存：下标决定缩容时谁该退，意外退出的工人也补回它原来那个位置。
    """
    for index, task in list(tasks.items()):
        if task.done():
            tasks.pop(index, None)
    running = len(tasks)
    if running == target:
        return None
    if running < target:
        for index in range(target):
            if index not in tasks:
                tasks[index] = asyncio.create_task(spawn(index))
    else:
        await queue.wake_all()
    return running


async def work_forever(
    queue: ConversationQueue[Item],
    waiters: ReplyWaiters,
    *,
    should_exit: Callable[[], bool],
    pinned: Callable[[], ContextManager[Any]],
    rules: Callable[[], WorkerRules],
    process: Callable[[Item], Awaitable[bool]],
) -> None:
    """一个排队工人，跑到 should_exit 说该退为止。

    should_exit 要读实时配置：这个任务活得比任何一条消息都长，钉住就永远看不到刚改的工人数。
    取到件之后才钉住，处理这一件期间配置不再变。
    """
    while True:
        taken = await queue.take(should_exit)
        if taken is None:
            return
        key, item = taken
        with pinned():
            current = rules()
            waiter = waiters.expect(key) if current.wait_for_reply else None
            try:
                accepted = await process(item)
                if accepted and waiter is not None and waiter.inbound_seq > 0:
                    try:
                        await asyncio.wait_for(waiter.event.wait(), timeout=current.reply_timeout_sec)
                    except asyncio.TimeoutError:
                        logger.warning(
                            "queued reply wait timed out conversation=%s timeout=%ss", key, current.reply_timeout_sec,
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("failed to process queued inbound conversation=%s", key)
            finally:
                waiters.dismiss(key, waiter)
                await queue.release(key)
        if current.interval_sec > 0:
            await asyncio.sleep(current.interval_sec)
