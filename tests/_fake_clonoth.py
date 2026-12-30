"""假的 Clonoth 核心：各平台的适配器测试共用，只记下适配器对它说了什么。"""
from __future__ import annotations

from typing import Any, Mapping

import httpx

from clonoth_sdk.types import (
    APPROVAL_ALLOWED,
    APPROVAL_DENIED,
    ApprovalDecision,
    InboundResult,
    OpenAIConfig,
    RunningTask,
)


class FakeClonoth:
    """假的 Clonoth 核心：记下 inbound 提交、审批决定、功能服务请求和投递回执，inbound 序号从 1 递增。"""

    def __init__(self) -> None:
        self.submissions: list[dict[str, Any]] = []
        self.decisions: list[dict[str, Any]] = []
        self.feature_requests: list[dict[str, Any]] = []
        self.approve_result = True
        self.quiet: dict[str, Any] = {}
        # 会话的功能设置，连发窗口、回复策略都从这里读。
        self.settings: dict[str, Any] = {}
        # 适配器按任务报上来的投递回执：(任务, 回执)。
        self.deliveries: list[tuple[str, dict[str, Any]]] = []
        # 功能服务对某个路径的应答，没列的一律答空。
        self.feature_replies: dict[str, Any] = {}
        # 眼下还在跑的任务，和适配器往它们里面接进去的消息。
        self.running: list[RunningTask] = []
        self.preempted: list[dict[str, Any]] = []
        self.preempt_accepted = True
        # 适配器要它停下的任务和会话；cancel_accepted 是它答不答应。
        self.cancelled: list[str] = []
        self.cancel_accepted = True
        # 全局主模型，和适配器让它跑过的记忆整理；dream_status 是下一次触发的结果。
        self.model = "model-a"
        self.dreams: list[dict[str, Any]] = []
        self.dream_status = "started"

    async def submit_inbound(self, **kwargs: Any) -> InboundResult:
        self.submissions.append(dict(kwargs))
        seq = len(self.submissions)
        return InboundResult(session_id=f"session-{seq}", inbound_seq=seq, accepted=True)

    async def approve(self, approval_id: str, *, decision: str, comment: str | None = None) -> bool:
        self.decisions.append({"approval_id": approval_id, "decision": decision, "comment": comment})
        return self.approve_result

    async def decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        comment: str | None = None,
        approver: Mapping[str, Any] | None = None,
        grant_minutes: int | None = None,
        grant_permanent: bool = False,
    ) -> ApprovalDecision:
        """带回执的那条提交路径：提交被拒和 approve 返回 False 一样，是一次 HTTP 错误。"""
        self.decisions.append({
            "approval_id": approval_id, "decision": decision, "comment": comment,
            "approver": dict(approver) if approver is not None else None, "grant_minutes": grant_minutes,
            "grant_permanent": grant_permanent,
        })
        if not self.approve_result:
            url = f"http://clonoth.test/v1/approvals/{approval_id}"
            raise httpx.HTTPStatusError(
                "approval submission rejected",
                request=httpx.Request("POST", url),
                response=httpx.Response(503, request=httpx.Request("POST", url)),
            )
        status = APPROVAL_ALLOWED if decision == "allow" else APPROVAL_DENIED
        return ApprovalDecision(approval_id=approval_id, decision=decision, status=status)

    async def request_feature(
        self, method: str, path: str, *, actor: Any = None, body: Any = None, params: Any = None, **kwargs: Any,
    ) -> Any:
        self.feature_requests.append({"method": method, "path": path, "actor": actor, "body": body, "params": params})
        if path == "/v1/community/state":
            return {"quiet": dict(self.quiet), "settings": dict(self.settings)}
        return self.feature_replies.get(path, {})

    def still_running(self, inbound_seq: int, task_id: str = "") -> RunningTask:
        """把一次提交起的那件入口任务标成还在跑。"""
        task = RunningTask(
            task_id=task_id or f"task-{inbound_seq}", node_id="", status="running", created_at="",
            caller_task_id="", is_user_entry=True, source_inbound_seq=inbound_seq,
        )
        self.running.append(task)
        return task

    async def get_running_tasks(self, session_id: str) -> list[RunningTask]:
        return list(self.running)

    async def preempt_task(self, task_id: str, **injected: Any) -> bool:
        self.preempted.append({"task_id": task_id, **injected})
        return self.preempt_accepted

    async def cancel_task(self, task_id: str) -> bool:
        self.cancelled.append(task_id)
        return self.cancel_accepted

    async def cancel_active_tasks(self, session_id: str) -> bool:
        self.cancelled.append(session_id)
        return self.cancel_accepted

    async def get_openai_config(self) -> OpenAIConfig:
        return OpenAIConfig(base_url="http://models.test", model=self.model, api_key_present=True)

    async def update_openai_config(self, **changes: Any) -> dict[str, Any]:
        self.model = str(changes.get("model") or self.model)
        return {"openai": {"model": self.model}}

    async def run_dream_now(self, **request: Any) -> dict[str, Any]:
        self.dreams.append(dict(request))
        return {"ok": self.dream_status == "started", "status": self.dream_status}

    async def report_task_delivery(self, task_id: str, receipt: Mapping[str, Any]) -> None:
        self.deliveries.append((task_id, dict(receipt)))

    def requests_to(self, path: str) -> list[dict[str, Any]]:
        return [request for request in self.feature_requests if request["path"] == path]
