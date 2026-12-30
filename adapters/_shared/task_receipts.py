"""把平台的发送结果按任务归属交回 supervisor：任务查自己的进度时，看得到哪条发出去了、发给了谁。"""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Awaitable, Callable, Mapping, TypeVar

from adapters._shared.send_guard import SendError
from platforms.receipts import DESTINATIONS, destination_scope

logger = logging.getLogger(__name__)

KIND_MESSAGE = "message"
KIND_FILE = "file"
STATUS_PENDING = "pending"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"
STATUS_UNKNOWN = "unknown"

Result = TypeVar("Result")
# 发送目标落在哪：(去向类别, 平台原始 ID)。认不出的目标给 None，不报回执。
Destination = Callable[[Mapping[str, Any]], "tuple[str, Any] | None"]


def claimed_status(state: str) -> str:
    """防重键早被占了的那次发送，眼下算什么结果。"""
    return STATUS_SENT if state == STATUS_SENT else STATUS_UNKNOWN


def failure_status(failure: SendError) -> str:
    return STATUS_UNKNOWN if failure.ambiguous_ack or not failure.definitely_not_sent else STATUS_FAILED


class DeliveryReceipts:
    def __init__(self, platform_id: str, *, client: Callable[[], Any], destination: Destination) -> None:
        self._platform_id = platform_id
        self._client = client
        self._destination = destination

    async def report(
        self, context: Any, target: Mapping[str, Any], kind: str, key: str, status: str, count: int = 1,
    ) -> None:
        client = self._client()
        task_id = getattr(context, "task_id", "")
        if not task_id or client is None or not hasattr(client, "report_task_delivery"):
            return
        destination = self._destination(target)
        if destination is None or destination[0] not in DESTINATIONS:
            return
        body = {
            "receipt_id": hashlib.sha256(key.encode()).hexdigest(),
            "kind": kind, "status": status, "count": count, "destination": destination[0],
            "destination_scope": destination_scope(self._platform_id, destination[0], destination[1]),
        }
        try:
            await client.report_task_delivery(task_id, body)
        except Exception:
            # 回执丢失只能显示未知，不能因此重复发送已经交付的内容。
            logger.warning("task delivery receipt not recorded: task=%s status=%s", task_id, status)

    async def tracked(
        self,
        send: Callable[[], Awaitable[Result]],
        *,
        classify: Callable[[BaseException], SendError],
        context: Any,
        target: Mapping[str, Any],
        kind: str,
        key: str,
        count: int = 1,
    ) -> Result:
        """发一次，前后各报一条：先报在发，再报发成了、没发出去还是不知道。"""
        await self.report(context, target, kind, key, STATUS_PENDING, count)
        try:
            result = await send()
        except Exception as error:
            await self.report(context, target, kind, key, failure_status(classify(error)), count)
            raise
        await self.report(context, target, kind, key, STATUS_SENT, count)
        return result
