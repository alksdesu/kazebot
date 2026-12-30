"""投递回执：一次发送前后各报一条，报的是哪个任务、发去了哪、结果算什么。

回执报错了任务就看不到自己发没发出去；但回执本身出问题不能拖累发送，更不能让已经送到的再发一遍。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(_ROOT), str(_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from _fake_clonoth import FakeClonoth  # noqa: E402
from adapters._shared import task_receipts  # noqa: E402
from adapters._shared.send_guard import SendError  # noqa: E402
from adapters._shared.task_receipts import DeliveryReceipts  # noqa: E402
from platforms.receipts import DESTINATION_GROUP, destination_scope  # noqa: E402

TASK = SimpleNamespace(task_id="task-7")
ROOM = {"room": "r-1"}


def _destination(target: Mapping[str, Any]) -> tuple[str, Any] | None:
    return (DESTINATION_GROUP, target["room"]) if "room" in target else None


def _receipts(core: Any) -> DeliveryReceipts:
    return DeliveryReceipts("fakechat", client=lambda: core, destination=_destination)


def _classified(error: BaseException) -> SendError:
    assert isinstance(error, SendError)
    return error


def _statuses(core: FakeClonoth) -> list[str]:
    return [receipt["status"] for _task, receipt in core.deliveries]


def _tracked(core: Any, send: Any, *, context: Any = TASK, target: Mapping[str, Any] = ROOM) -> Any:
    return asyncio.run(_receipts(core).tracked(
        send, classify=_classified, context=context, target=target, kind=task_receipts.KIND_MESSAGE, key="k-1",
    ))


async def _sent() -> str:
    return "m-1"


def _failing(error: SendError) -> Any:
    async def send() -> str:
        raise error

    return send


class TestOneSend:
    def test_a_delivery_is_reported_before_and_after(self) -> None:
        core = FakeClonoth()

        assert _tracked(core, _sent) == "m-1"

        assert _statuses(core) == [task_receipts.STATUS_PENDING, task_receipts.STATUS_SENT]
        task_id, receipt = core.deliveries[-1]
        assert task_id == "task-7" and receipt["kind"] == task_receipts.KIND_MESSAGE
        assert receipt["destination"] == DESTINATION_GROUP
        assert receipt["destination_scope"] == destination_scope("fakechat", DESTINATION_GROUP, "r-1")

    def test_both_reports_of_one_send_share_a_receipt(self) -> None:
        core = FakeClonoth()

        _tracked(core, _sent)

        assert len({receipt["receipt_id"] for _task, receipt in core.deliveries}) == 1

    def test_a_send_the_platform_surely_refused_is_reported_failed(self) -> None:
        core = FakeClonoth()

        with pytest.raises(SendError):
            _tracked(core, _failing(SendError("refused", retryable=True, definitely_not_sent=True)))

        assert _statuses(core) == [task_receipts.STATUS_PENDING, task_receipts.STATUS_FAILED]

    @pytest.mark.parametrize("error", [
        SendError("no ack", retryable=False, ambiguous_ack=True),
        SendError("dropped", retryable=False),
    ])
    def test_a_send_that_may_have_landed_is_reported_unknown(self, error: SendError) -> None:
        core = FakeClonoth()

        with pytest.raises(SendError):
            _tracked(core, _failing(error))

        assert _statuses(core)[-1] == task_receipts.STATUS_UNKNOWN


class TestWhenThereIsNothingToReport:
    def test_a_send_that_belongs_to_no_task_is_not_reported(self) -> None:
        core = FakeClonoth()

        assert _tracked(core, _sent, context=SimpleNamespace(task_id="")) == "m-1"
        assert core.deliveries == []

    def test_a_target_that_cannot_be_placed_is_not_reported(self) -> None:
        core = FakeClonoth()

        _tracked(core, _sent, target={"elsewhere": 1})

        assert core.deliveries == []

    def test_a_core_that_takes_no_receipts_does_not_stop_the_send(self) -> None:
        assert _tracked(SimpleNamespace(), _sent) == "m-1"
        assert _tracked(None, _sent) == "m-1"

    def test_a_lost_receipt_does_not_fail_a_delivered_message(self) -> None:
        class Deaf(FakeClonoth):
            async def report_task_delivery(self, task_id: str, receipt: Mapping[str, Any]) -> None:
                raise ConnectionError("supervisor is restarting")

        assert _tracked(Deaf(), _sent) == "m-1"


class TestAKeyAlreadyClaimed:
    def test_only_a_claim_known_to_be_sent_counts_as_sent(self) -> None:
        assert task_receipts.claimed_status(task_receipts.STATUS_SENT) == task_receipts.STATUS_SENT
        assert task_receipts.claimed_status("pending") == task_receipts.STATUS_UNKNOWN
        assert task_receipts.claimed_status("ambiguous") == task_receipts.STATUS_UNKNOWN
