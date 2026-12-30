"""排队工人和回复等待的共用规矩，各平台的适配器都按这一份来。"""
from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters._shared.conversation_queue import ConversationQueue  # noqa: E402
from adapters._shared.inbound_queue import (  # noqa: E402
    ReplyWaiters,
    WorkerRules,
    reconcile_workers,
    work_forever,
    worker_should_exit,
    yields_to_queued,
)

_NO_WAIT = WorkerRules(wait_for_reply=False, reply_timeout_sec=1.0, interval_sec=0.0)


async def _put(queue: ConversationQueue[str], key: str, item: str) -> None:
    await queue.put(key, item, identity_of=lambda _item: None, merge=lambda _old, _new: None)


class TestReplyWaiters:
    def test_a_reply_releases_the_conversation_waiting_for_that_turn_only(self) -> None:
        async def scenario() -> None:
            waiters = ReplyWaiters()
            first, second = waiters.expect("a"), waiters.expect("b")
            waiters.bind("a", 7)
            waiters.bind("b", 8)

            waiters.finished(8)

            assert not first.event.is_set() and second.event.is_set()

        asyncio.run(scenario())

    def test_a_reply_that_finished_before_it_was_bound_still_counts(self) -> None:
        async def scenario() -> None:
            waiters = ReplyWaiters()
            waiter = waiters.expect("a")

            waiters.finished(7)
            waiters.bind("a", 7)

            assert waiter.event.is_set()

        asyncio.run(scenario())

    def test_a_turn_without_a_sequence_number_binds_nothing(self) -> None:
        async def scenario() -> None:
            waiters = ReplyWaiters()
            waiter = waiters.expect("a")

            waiters.bind("a", 0)
            waiters.finished(0)

            assert waiter.inbound_seq == 0 and not waiter.event.is_set() and not waiters.completed

        asyncio.run(scenario())

    def test_dismissing_leaves_a_newer_waiter_alone(self) -> None:
        async def scenario() -> None:
            waiters = ReplyWaiters()
            old = waiters.expect("a")
            new = waiters.expect("a")

            waiters.dismiss("a", old)
            waiters.dismiss("a", None)

            assert waiters.waiting == {"a": new}

        asyncio.run(scenario())


class TestWhoYields:
    @pytest.mark.parametrize(("queued", "incoming", "yields"), [
        ("direct", "ambient", True), ("ambient", "ambient", False),
        ("direct", "direct", False), ("ambient", "direct", False),
    ])
    def test_only_an_interjection_gives_way_and_only_to_a_request(self, queued: str, incoming: str, yields: bool) -> None:
        assert yields_to_queued(queued, incoming) is yields


class TestWorkerExit:
    def test_a_surplus_worker_leaves_at_once_when_the_pool_shrinks(self) -> None:
        async def scenario() -> None:
            queue: ConversationQueue[str] = ConversationQueue()
            await _put(queue, "a", "waiting")

            assert worker_should_exit(queue, 2, 1) is False
            assert worker_should_exit(queue, 2, 2) is True

        asyncio.run(scenario())

    def test_switching_the_queue_off_keeps_the_last_workers_until_it_is_drained(self) -> None:
        async def scenario() -> None:
            queue: ConversationQueue[str] = ConversationQueue()
            await _put(queue, "a", "waiting")

            assert worker_should_exit(queue, 0, 0) is False
            await queue.take(lambda: False)
            assert worker_should_exit(queue, 0, 0) is True

        asyncio.run(scenario())


class TestWorkers:
    def test_the_pool_grows_and_shrinks_to_the_target(self) -> None:
        async def scenario() -> None:
            queue: ConversationQueue[str] = ConversationQueue()
            tasks: dict[int, asyncio.Task[None]] = {}
            target = {"workers": 3}

            async def worker(index: int) -> None:
                await work_forever(
                    queue, ReplyWaiters(), should_exit=lambda: worker_should_exit(queue, target["workers"], index),
                    pinned=contextlib.nullcontext, rules=lambda: _NO_WAIT, process=_never_called,
                )

            assert await reconcile_workers(tasks, queue, 3, worker) == 0
            assert sorted(tasks) == [0, 1, 2]
            assert await reconcile_workers(tasks, queue, 3, worker) is None

            target["workers"] = 1
            assert await reconcile_workers(tasks, queue, 1, worker) == 3
            await asyncio.wait([tasks[1], tasks[2]], timeout=1)
            assert tasks[1].done() and tasks[2].done() and not tasks[0].done()
            assert await reconcile_workers(tasks, queue, 1, worker) is None and sorted(tasks) == [0]

            tasks[0].cancel()

        async def _never_called(item: str) -> bool:
            raise AssertionError(item)

        asyncio.run(scenario())

    def test_a_worker_reads_its_exit_decision_live_and_pins_only_while_it_works(self) -> None:
        # 退出判定要是读了钉住的快照，工人就永远看不到刚改的工人数。
        async def scenario() -> None:
            queue: ConversationQueue[str] = ConversationQueue()
            pinned_now = {"depth": 0}
            seen: list[tuple[str, int]] = []

            @contextlib.contextmanager
            def pinned() -> Any:
                pinned_now["depth"] += 1
                try:
                    yield
                finally:
                    pinned_now["depth"] -= 1

            def should_exit() -> bool:
                seen.append(("exit?", pinned_now["depth"]))
                # 那一件办完就退：队列空了没人再叫醒它。
                return ("one", 1) in seen

            async def process(item: str) -> bool:
                seen.append((item, pinned_now["depth"]))
                return True

            await _put(queue, "a", "one")
            await work_forever(
                queue, ReplyWaiters(), should_exit=should_exit, pinned=pinned, rules=lambda: _NO_WAIT, process=process,
            )

            assert ("one", 1) in seen
            assert all(depth == 0 for name, depth in seen if name == "exit?")

        asyncio.run(scenario())

    def test_a_failed_item_does_not_take_the_worker_or_the_conversation_down(self) -> None:
        async def scenario() -> None:
            queue: ConversationQueue[str] = ConversationQueue()
            handled: list[str] = []

            async def process(item: str) -> bool:
                handled.append(item)
                if item == "broken":
                    raise RuntimeError("boom")
                return True

            await _put(queue, "a", "broken")
            await _put(queue, "a", "fine")
            await work_forever(
                queue, ReplyWaiters(), should_exit=lambda: len(handled) >= 2,
                pinned=contextlib.nullcontext, rules=lambda: _NO_WAIT, process=process,
            )

            assert handled == ["broken", "fine"] and not queue.active_keys()

        asyncio.run(scenario())

    def test_waiting_for_a_reply_gives_up_after_the_timeout(self) -> None:
        async def scenario() -> None:
            queue: ConversationQueue[str] = ConversationQueue()
            waiters = ReplyWaiters()
            handled: list[str] = []

            async def process(item: str) -> bool:
                handled.append(item)
                waiters.bind("a", len(handled))
                return True

            await _put(queue, "a", "one")
            await _put(queue, "a", "two")
            await work_forever(
                queue, waiters, should_exit=lambda: len(handled) >= 2, pinned=contextlib.nullcontext,
                rules=lambda: WorkerRules(wait_for_reply=True, reply_timeout_sec=0.05, interval_sec=0.0), process=process,
            )

            assert handled == ["one", "two"] and waiters.waiting == {}

        asyncio.run(scenario())


class TestDroppingAConversation:
    def test_what_has_not_started_is_handed_back_and_the_rest_stays(self) -> None:
        async def scenario() -> None:
            queue: ConversationQueue[str] = ConversationQueue()
            await _put(queue, "a", "running")
            await queue.take(lambda: False)
            await _put(queue, "a", "waiting")
            await _put(queue, "b", "other")

            assert await queue.drop("a") == ["waiting"]
            assert list(queue) == ["other"] and queue.open_item("a") is None
            assert queue.active_keys() == frozenset({"a"})

        asyncio.run(scenario())
