"""把平台发送结果按任务归属交回 supervisor。"""
from __future__ import annotations

from typing import Any, Mapping

from adapters._shared import task_receipts as delivery
from platforms.builtin import QQ_NAPCAT
from platforms.receipts import DESTINATION_GROUP

from ..send_contract import classify_send_exception, protected_claim_send
from . import state


def _destination(target: Mapping[str, Any]) -> tuple[str, Any]:
    destination = target.get("type")
    return destination, target.get("group_id") if destination == DESTINATION_GROUP else target.get("user_id")


_receipts = delivery.DeliveryReceipts(QQ_NAPCAT.id, client=lambda: state._adapter.client, destination=_destination)

report = _receipts.report
claimed_status = delivery.claimed_status

__all__ = ("claimed_send", "claimed_status", "report")


async def claimed_send(guard: Any, claim: Any, send: Any, *, context: Any, target: dict,
                       kind: str, count: int = 1, **kwargs: Any) -> Any:
    return await _receipts.tracked(
        lambda: protected_claim_send(guard, claim, send, **kwargs),
        classify=classify_send_exception, context=context, target=target, kind=kind, key=claim.key, count=count,
    )
