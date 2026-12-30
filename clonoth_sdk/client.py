"""ClonothClient — 封装与 Clonoth Supervisor 的全部 HTTP 交互。

Phase 1 (2026-04-17): 初始创建，从 bot_adapter.py 中提取所有直接 HTTP 调用。
使用 httpx.AsyncClient 作为底层 HTTP 库。
SDK 是纯协议层，不包含任何平台（OneBot / Telegram 等）相关逻辑。
下面的端点都要管理员令牌；/v1/health 不带令牌也应答，但只回 status 和 uptime_seconds。

封装的 API 端点及对应原始代码位置：
  POST   /v1/inbound                         ← _submit_inbound()
  GET    /v1/events                           ← _outbound_poller()
  POST   /v1/approvals/{id}                   ← _auto_approve(), ApprovalView
  POST   /v1/tasks/{id}/cancel                ← CancelView.cancel_task
  POST   /v1/sessions/{id}/cancel_active_tasks← CancelView fallback
  POST   /v1/tasks/{id}/preempt               ← _handle_agent_inner() Preempt V2
  GET    /v1/sessions/{id}/running_tasks      ← _handle_agent_inner() preempt 目标查找
  GET    /v1/health                           ← on_ready() workspace_root 获取
  GET    /v1/config/openai                    ← !model show
  POST   /v1/config/openai                    ← !model set/key/url
  POST   /v1/admin/restart                    ← 重启流程
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Mapping
from typing import Any, AsyncGenerator
from urllib.parse import quote

import httpx

from .types import (
    APPROVAL_MISSING,
    ApprovalDecision,
    ApprovalGrant,
    Event,
    HealthInfo,
    InboundResult,
    IntentVerdict,
    OpenAIConfig,
    PlatformAuth,
    RunningTask,
    TaskOrigin,
)

# 任务、会话和审批 ID 要拼进带管理员令牌的请求路径：只放行 uuid 这一类字符，杜绝用 ../ 走到别的端点。
_PATH_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


def _path_id(value: str) -> str:
    text = str(value or "").strip()
    if not _PATH_ID_RE.fullmatch(text):
        raise ValueError(f"unsafe id for a supervisor path: {text[:40]!r}")
    return quote(text, safe="")


def _identity_body(identity: PlatformAuth | Mapping[str, Any] | None) -> dict[str, str] | None:
    """审批人或要收回授权的人：只报认人用的三项，is_admin 这类不往外带。"""
    if identity is None:
        return None
    if isinstance(identity, PlatformAuth):
        source: Mapping[str, Any] = {
            "platform": identity.platform, "user_id": identity.user_id, "bot_scope": identity.bot_scope,
        }
    elif isinstance(identity, Mapping):
        source = identity
    else:
        raise TypeError(f"identity must be PlatformAuth or a mapping, got {type(identity).__name__}")
    return {key: str(source.get(key) or "").strip() for key in ("platform", "user_id", "bot_scope")}


def _grants_of(items: Any) -> list[ApprovalGrant]:
    grants = (ApprovalGrant.from_dict(item) for item in (items if isinstance(items, list) else []))
    return [grant for grant in grants if grant is not None]


class ClonothClient:
    """Clonoth Supervisor HTTP API 客户端。

    封装所有与 Supervisor 的 HTTP 交互，提供类型安全的高层接口。
    适配器（Bot）通过此类与 Clonoth 后端通信，不需要直接构造 HTTP 请求。

    用法::

        client = ClonothClient("http://127.0.0.1:8765")
        result = await client.submit_inbound(
            channel="qq_group",
            conversation_key="qq_group:123456",
            text="你好",
        )
        events = await client.poll_events(after_seq=0)
        await client.close()
    """

    def __init__(self, base_url: str, *, timeout: float = 10.0, admin_token: str = "",
                 admin_token_path: str = ""):
        """初始化客户端。

        Args:
            base_url: Supervisor HTTP API 地址，如 "http://127.0.0.1:8765"
            timeout: 每次 HTTP 请求的超时时间（秒）
            admin_token: Supervisor admin token，用于鉴权受保护的端点
            admin_token_path: admin token 文件路径，每次请求时重新读取
        """
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._admin_token = admin_token.strip()
        self._admin_token_path = admin_token_path
        self._client: httpx.AsyncClient | None = None
        self._last_token: str = self._admin_token

    @property
    def base_url(self) -> str:
        """Supervisor 基础地址（只读）。"""
        return self._base_url

    def _resolve_admin_token(self) -> str:
        """获取当前 admin token：优先从文件读取最新值，fallback 到初始值。"""
        if self._admin_token_path:
            try:
                from pathlib import Path
                p = Path(self._admin_token_path)
                if p.exists():
                    token = p.read_text().strip()
                    if token:
                        return token
            except Exception:
                pass
        return self._admin_token

    def _http(self) -> httpx.AsyncClient:
        """获取或创建共享 httpx 客户端。token 变化时自动重建。"""
        current_token = self._resolve_admin_token()
        # token 变了 → 关旧 client，重建
        if self._client is not None and not self._client.is_closed and current_token != self._last_token:
            import asyncio
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._client.aclose())
            except RuntimeError:
                pass
            self._client = None
        if self._client is None or self._client.is_closed:
            headers = {}
            if current_token:
                headers["Authorization"] = f"Bearer {current_token}"
            self._client = httpx.AsyncClient(timeout=self._timeout, headers=headers)
            self._last_token = current_token
        return self._client

    async def request_feature(
        self, method: str, path: str, *, body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None, actor: dict[str, Any] | None = None,
    ) -> Any:
        from .feature_paths import validate_feature_path
        validate_feature_path(path, operations=True)
        headers = {}
        if actor is not None:
            headers["X-Clonoth-Adapter-Actor"] = json.dumps(actor, ensure_ascii=True, separators=(",", ":"))
        response = await self._http().request(
            method, f"{self._base_url}{path}", json=body, params=params, headers=headers,
        )
        response.raise_for_status()
        return response.json()

    async def issue_identity_code(self, *, alias: str, conversation_key: str) -> dict[str, Any]:
        """替私聊里的这个人要一个跨渠道认人的一次性码，返回 code 和 expires_in（秒）。"""
        return await self._identity_code("/v1/identity/codes", alias=alias, conversation_key=conversation_key)

    async def redeem_identity_code(self, *, alias: str, conversation_key: str, code: str) -> dict[str, Any]:
        """把私聊里这个人交回来的码拿去验，验过就和要码的那个身份认成同一个人。"""
        return await self._identity_code(
            "/v1/identity/codes/redeem", alias=alias, conversation_key=conversation_key, code=code,
        )

    async def _identity_code(self, path: str, **body: str) -> dict[str, Any]:
        response = await self._http().post(f"{self._base_url}{path}", json=body)
        response.raise_for_status()
        return response.json()

    async def report_task_delivery(self, task_id: str, receipt: dict[str, Any]) -> None:
        response = await self._http().post(
            f"{self._base_url}/v1/tasks/{_path_id(task_id)}/deliveries", json=receipt, timeout=2,
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise ValueError("投递回执未确认")

    # ================================================================
    #  Inbound — 提交用户消息
    # ================================================================

    async def submit_inbound(
        self,
        *,
        channel: str,
        conversation_key: str,
        text: str,
        message_id: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        use_context: bool = True,
        entry_node_id: str | None = None,
        entry_node_pinned: bool = False,
        platform_auth: dict[str, Any] | None = None,
        route_hints: dict[str, Any] | None = None,
        memory_hints: dict[str, Any] | None = None,
        output_guide: dict[str, Any] | None = None,
        request_text: str | None = None,
    ) -> InboundResult:
        """提交用户消息到 Supervisor。

        对应 POST /v1/inbound。
        提取自 bot_adapter.py _submit_inbound() 中的 HTTP 调用逻辑。

        Args:
            channel: 频道类型标识，如 "qq_group"、"qq_private"、"cli"
            conversation_key: 会话键，如 "qq_group:123456"
            text: 用户消息文本（含历史上下文）
            message_id: 平台消息 ID（可选）
            attachments: 附件列表（可选），每项为 {"path": ..., "name": ...} 格式
            use_context: 是否使用对话上下文，默认 True
            entry_node_id: 入口节点 ID（可选，覆盖默认路由）
            entry_node_pinned: 入口节点由用户命令选定，不接受 Supervisor 侧能力路由改写。
            memory_hints: 本轮涉及的人（{"subjects": [别名]}），用于按人加载长期记忆。
                单独一个参数而不塞进 platform_auth，是因为后者参与鉴权判定，
                混入非鉴权字段会让 is_admin 的判断面变大。
            output_guide: 平台输出说明（{"version": 1, "sections": [{"key", "text", "volatile"}]}），
                按平台能力声明生成。引擎只把它放进这一轮的提示词，不写进对话历史，所以别再拼进 text。
            request_text: text 里用户自己说的那段（已匿名）。text 拼了群聊记录、身份块时另给一份，
                同一段对话里并发的轮次列在跑的任务、控制台列活跃任务时拿它当预览；不给就用 text。

        Returns:
            InboundResult 包含 session_id 和 inbound_seq

        Raises:
            httpx.HTTPStatusError: HTTP 请求失败时抛出
        """
        payload: dict[str, Any] = {
            "channel": channel,
            "conversation_key": conversation_key,
            "text": text,
            "use_context": use_context,
        }
        if message_id is not None:
            payload["message_id"] = message_id
        if attachments:
            payload["attachments"] = attachments
        if entry_node_id:
            payload["entry_node_id"] = entry_node_id
            payload["entry_node_pinned"] = bool(entry_node_pinned)
        if platform_auth:
            payload["platform_auth"] = dict(platform_auth)
        if route_hints:
            payload["route_hints"] = dict(route_hints)
        if memory_hints:
            payload["memory_hints"] = dict(memory_hints)
        if output_guide:
            payload["output_guide"] = dict(output_guide)
        if request_text:
            payload["request_text"] = request_text

        resp = await self._http().post(f"{self._base_url}/v1/inbound", json=payload)
        resp.raise_for_status()
        data = resp.json()
        return InboundResult(
            session_id=data.get("session_id", ""),
            inbound_seq=int(data.get("inbound_seq", 0) or 0),
            accepted=bool(data.get("accepted", True)),
        )

    # ================================================================
    #  Intent — QQ 接话意愿判断
    # ================================================================

    async def judge_reply_intent(
        self,
        *,
        conversation_key: str,
        text: str,
        channel: str = "",
        context_lines: list[str] | None = None,
        bot_names: list[str] | None = None,
        speaker: str = "",
        node_id: str = "",
        timeout_sec: float = 8.0,
        max_inflight: int = 1,
        situation: Mapping[str, Any] | None = None,
    ) -> IntentVerdict:
        """问一次模型：这条群消息是不是在跟 bot 说话。

        对应 POST /v1/intent/judge。任何失败都返回 decided=False / agreed=False，
        不抛异常 —— 判定层出问题时群消息必须照常放行，不能反过来拖住 bot。

        Args:
            channel: 会话通道；留空时服务端按 conversation_key 的前缀推断。
            context_lines: 最近几条群聊，必须是已匿名化的文本行。
            bot_names: bot 在群里被叫的名字，判定「有没有在点名」要用。
            timeout_sec: 等模型的上限。HTTP 侧多给 2 秒，让服务端先超时并取消任务。
            situation: 此刻的状态，原样转给判断模型：presence（present / absent）、since_bot_spoke_sec、
                merged_messages、proactive_recent、proactive_window_sec、proactive_limit、trigger_source。
                只能放数字和短标识，不能放号码和正文。
        """
        payload: dict[str, Any] = {
            "conversation_key": conversation_key,
            "text": text,
            "timeout_sec": float(timeout_sec),
            "max_inflight": int(max_inflight),
        }
        if channel:
            payload["channel"] = channel
        if context_lines:
            payload["context_lines"] = list(context_lines)
        if bot_names:
            payload["bot_names"] = list(bot_names)
        if speaker:
            payload["speaker"] = speaker
        if node_id:
            payload["node_id"] = node_id
        if situation:
            payload["situation"] = dict(situation)

        try:
            resp = await self._http().post(
                f"{self._base_url}/v1/intent/judge",
                json=payload,
                timeout=float(timeout_sec) + 2.0,
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            return IntentVerdict(error=str(exc)[:200])
        if not isinstance(data, dict):
            return IntentVerdict(error="malformed response")
        return IntentVerdict(
            agreed=bool(data.get("agreed")),
            reason=str(data.get("reason") or ""),
            error=str(data.get("error") or ""),
            decided=bool(data.get("decided")),
            task_id=str(data.get("task_id") or ""),
            action=str(data.get("action") or "reply"),
            reaction_id=str(data.get("reaction_id") or ""),
            topic_ref=str(data.get("topic_ref") or ""),
        )

    async def judge_qq_intent(self, **kwargs: Any) -> IntentVerdict:
        """judge_reply_intent 的旧名，保留给已经按旧名写好的外部调用方。"""
        return await self.judge_reply_intent(**kwargs)

    # ================================================================
    #  Events — 事件流轮询
    # ================================================================

    async def poll_events(
        self,
        *,
        after_seq: int = 0,
        types: str | None = None,
        limit: int | None = None,
    ) -> list[Event]:
        """从全局事件流拉取新事件。

        对应 GET /v1/events，要管理员令牌。
        提取自 bot_adapter.py _outbound_poller() 中的事件轮询逻辑。

        Args:
            after_seq: 只返回 seq 大于此值的事件
            types: 逗号分隔的事件类型过滤器（可选），如
                "inbound_message,outbound_message,approval_requested"

        Returns:
            事件列表，按 seq 升序排列
        """
        params: dict[str, Any] = {"after_seq": after_seq}
        if types:
            params["types"] = types
        if limit:
            params["limit"] = limit

        resp = await self._http().get(f"{self._base_url}/v1/events", params=params)
        resp.raise_for_status()
        return [Event.from_dict(e) for e in resp.json()]

    async def ws_connect(self, last_seq: int | None = None) -> AsyncGenerator[dict[str, Any], None]:
        """连接事件流，并从已持久接收的位置补收回复；首次连接只接收新事件。

        令牌放在握手的 Authorization 头里；没有令牌或令牌不对，supervisor 用 4401 关掉连接。
        """
        try:
            import websockets
        except ImportError as exc:  # pragma: no cover - exercised only in lean installs.
            raise RuntimeError("websockets package is required for ClonothClient.ws_connect") from exc

        if self._base_url.startswith("https://"):
            ws_url = "wss://" + self._base_url[len("https://"):]
        elif self._base_url.startswith("http://"):
            ws_url = "ws://" + self._base_url[len("http://"):]
        else:
            ws_url = self._base_url
        ws_url = f"{ws_url}/v1/ws"

        connect_kwargs: dict[str, Any] = {"open_timeout": self._timeout}
        token = self._resolve_admin_token()
        if token:
            header_parameter = (
                "additional_headers"
                if "additional_headers" in inspect.signature(websockets.connect).parameters
                else "extra_headers"
            )
            connect_kwargs[header_parameter] = {"Authorization": f"Bearer {token}"}

        async with websockets.connect(ws_url, **connect_kwargs) as ws:
            await ws.send(json.dumps({"last_seq": last_seq, "replay_outbound": True}))
            try:
                ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=self._timeout))
            except asyncio.TimeoutError as exc:
                raise RuntimeError("Supervisor did not acknowledge outbound recovery; upgrade the Supervisor") from exc
            if not isinstance(ready, dict) or ready.get("type") != "outbound_replay_start" or ready.get("version") != 1:
                raise RuntimeError("Supervisor does not support outbound recovery protocol version 1")
            async for message in ws:
                data = json.loads(message)
                if not isinstance(data, dict):
                    continue
                if data.get("type") == "ping":
                    # Why: Supervisor sends heartbeat frames when the stream is
                    # idle. How: consume them here instead of yielding pseudo
                    # events. Purpose: EventRouter and adapters only see durable
                    # EventLog rows.
                    continue
                yield data

    # ================================================================
    #  Approval — 审批决策
    # ================================================================

    async def decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        comment: str | None = None,
        approver: PlatformAuth | Mapping[str, Any] | None = None,
        grant_minutes: int | None = None,
        grant_permanent: bool = False,
    ) -> ApprovalDecision:
        """提交审批决策并带回 supervisor 的回执，对应 POST /v1/approvals/{approval_id}。

        已经定案的审批照样返回 200，所以要看回执里的 status 才知道这次决定有没有生效
        （ApprovalDecision.effective）。审批不存在时 status 为 APPROVAL_MISSING；其余 HTTP 错误抛出。

        approver 是作决定的人：他就是这条请求的发起人时，同意会顺带给他一段免审授权。
        grant_minutes 为 None 按策略默认时长，0 只同意这一次；超过策略上限按上限截断。
        grant_permanent 要永久授权，和 grant_minutes 不能同时给；够不上时 supervisor 按时长上限给限时的。
        """
        if grant_permanent and grant_minutes is not None:
            raise ValueError("decide_approval takes grant_permanent or grant_minutes, not both")
        body: dict[str, Any] = {"decision": decision}
        if comment is not None:
            body["comment"] = comment
        identity = _identity_body(approver)
        if identity is not None:
            body["approver"] = identity
        if grant_minutes is not None:
            body["grant_minutes"] = max(0, int(grant_minutes))
        if grant_permanent:
            body["grant_permanent"] = True
        resp = await self._http().post(
            f"{self._base_url}/v1/approvals/{_path_id(approval_id)}", json=body,
        )
        if resp.status_code == 404:
            return ApprovalDecision(approval_id=approval_id, decision=decision, status=APPROVAL_MISSING)
        resp.raise_for_status()
        data = resp.json()
        data = data if isinstance(data, dict) else {}
        return ApprovalDecision(
            approval_id=approval_id,
            decision=decision,
            status=str(data.get("status") or ""),
            comment=str(data.get("comment") or ""),
            grant=ApprovalGrant.from_dict(data.get("grant")),
            grant_note=str(data.get("grant_note") or ""),
        )

    async def list_approval_grants(self) -> list[ApprovalGrant]:
        """生效中的审批授权，对应 GET /v1/approval-grants。"""
        resp = await self._http().get(f"{self._base_url}/v1/approval-grants")
        resp.raise_for_status()
        data = resp.json()
        return _grants_of(data.get("grants") if isinstance(data, dict) else None)

    async def revoke_approval_grants(
        self,
        *,
        grant_id: str = "",
        identity: PlatformAuth | Mapping[str, Any] | None = None,
    ) -> list[ApprovalGrant]:
        """收回生效中的审批授权，返回收回了哪几条，对应 POST /v1/approval-grants/revoke。

        给 grant_id 只收那一条，给 identity 收这个人名下的全部；两样都给时要同时对上。
        """
        body: dict[str, Any] = {}
        if str(grant_id or "").strip():
            body["grant_id"] = str(grant_id).strip()
        who = _identity_body(identity)
        if who is not None:
            body["identity"] = who
        if not body:
            raise ValueError("revoke_approval_grants needs a grant_id or an identity")
        resp = await self._http().post(f"{self._base_url}/v1/approval-grants/revoke", json=body)
        resp.raise_for_status()
        data = resp.json()
        return _grants_of(data.get("revoked") if isinstance(data, dict) else None)

    async def approve(
        self,
        approval_id: str,
        *,
        decision: str,
        comment: str | None = None,
    ) -> bool:
        """提交审批决策，返回这次决定是否生效。

        HTTP 错误返回 False，网络错误照常抛出。要区分「已被别人处理」请用 decide_approval。
        """
        try:
            result = await self.decide_approval(approval_id, decision=decision, comment=comment)
        except httpx.HTTPStatusError:
            return False
        return result.effective

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        """查一条审批的当前状态，对应 GET /v1/approvals/{approval_id}（要管理员令牌）；不存在返回 None。"""
        resp = await self._http().get(f"{self._base_url}/v1/approvals/{_path_id(approval_id)}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = resp.json()
        return data if isinstance(data, dict) else None

    async def list_pending_approvals(self) -> list[dict[str, Any]]:
        """supervisor 上全部待审批，对应 GET /v1/admin/state 的 pending_approvals。"""
        resp = await self._http().get(f"{self._base_url}/v1/admin/state")
        resp.raise_for_status()
        data = resp.json()
        pending = data.get("pending_approvals") if isinstance(data, dict) else None
        return [item for item in pending or [] if isinstance(item, dict)]

    async def get_task_origin(self, task_id: str) -> TaskOrigin | None:
        """任务的发起会话与入站时核验过的发起人，对应 GET /v1/tasks/{task_id}/origin。

        子任务已由 supervisor 回溯到发起会话。任务不存在返回 None，其余失败抛出。
        """
        resp = await self._http().get(f"{self._base_url}/v1/tasks/{_path_id(task_id)}/origin")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return TaskOrigin.from_dict(resp.json())

    # ================================================================
    #  Cancel — 取消任务
    # ================================================================

    async def cancel_task(self, task_id: str) -> bool:
        """取消单个任务及其子任务链。

        对应 POST /v1/tasks/{task_id}/cancel。

        Returns:
            True 表示取消成功，False 表示任务已不存在或已完成
        """
        resp = await self._http().post(
            f"{self._base_url}/v1/tasks/{_path_id(task_id)}/cancel",
        )
        return resp.status_code < 400

    async def cancel_active_tasks(self, session_id: str) -> bool:
        """取消指定 session 中所有活跃任务。

        对应 POST /v1/sessions/{session_id}/cancel_active_tasks。

        Returns:
            True 表示请求成功
        """
        resp = await self._http().post(
            f"{self._base_url}/v1/sessions/{_path_id(session_id)}/cancel_active_tasks",
        )
        return resp.status_code < 400

    # ================================================================
    #  Preempt — 打断正在运行的任务（Preempt V2）
    # ================================================================

    async def preempt_task(
        self,
        task_id: str,
        *,
        message: str = "",
        attachments: list[dict[str, Any]] | None = None,
        memory_hints: dict[str, Any] | None = None,
        output_guide: dict[str, Any] | None = None,
    ) -> bool:
        """向正在运行的任务注入 preempt 请求。

        对应 POST /v1/tasks/{task_id}/preempt。
        被打断的任务会在当前原子操作完成后保存上下文快照并退出，
        新消息通过 message 参数注入到任务中继续处理。

        Args:
            task_id: 要打断的任务 ID
            message: 注入的新消息文本
            attachments: 注入的附件列表（可选）
            output_guide: 新消息那一刻的平台输出说明；不传就沿用任务原有的，传一段都没有的就是清掉。

        Returns:
            True 表示 preempt 请求已被 Supervisor 接受
        """
        body: dict[str, Any] = {"message": message}
        if attachments:
            body["attachments"] = attachments
        if memory_hints is not None:
            body["memory_hints"] = memory_hints
        if output_guide is not None:
            body["output_guide"] = output_guide
        resp = await self._http().post(
            f"{self._base_url}/v1/tasks/{_path_id(task_id)}/preempt", json=body,
        )
        if resp.status_code == 200:
            return bool(resp.json().get("ok"))
        return False

    # ================================================================
    #  Query — 查询状态
    # ================================================================

    async def get_running_tasks(self, session_id: str) -> list[RunningTask]:
        """查询指定 session 的活跃任务列表。

        对应 GET /v1/sessions/{session_id}/running_tasks。
        Supervisor 端会自动收割 lease 过期的僵尸任务。

        Returns:
            RunningTask 列表；session 不存在时返回空列表而非抛异常
        """
        resp = await self._http().get(
            f"{self._base_url}/v1/sessions/{_path_id(session_id)}/running_tasks",
        )
        if resp.status_code != 200:
            return []
        tasks_data = resp.json().get("tasks", [])
        return [
            RunningTask(
                task_id=t.get("task_id", ""),
                node_id=t.get("node_id", ""),
                status=t.get("status", ""),
                created_at=t.get("created_at", ""),
                caller_task_id=t.get("caller_task_id", ""),
                is_user_entry=bool(t.get("is_user_entry", False)),
                source_inbound_seq=t.get("source_inbound_seq"),
            )
            for t in tasks_data
        ]

    async def get_health(self) -> HealthInfo:
        """查询 Supervisor 健康状态。

        对应 GET /v1/health。
        提取自 bot_adapter.py on_ready() 中获取 workspace_root 的逻辑。
        启动时可通过此方法动态获取工作区路径；run_id、workspace_root、started_at 只回给带了管理员令牌的请求，
        没带令牌时这几项是空串。

        Raises:
            httpx.HTTPStatusError: Supervisor 不可达时抛出
        """
        resp = await self._http().get(f"{self._base_url}/v1/health")
        resp.raise_for_status()
        d = resp.json()
        return HealthInfo(
            status=d.get("status", "ok"),
            run_id=d.get("run_id", ""),
            workspace_root=d.get("workspace_root", ""),
            started_at=str(d.get("started_at", "")),
            uptime_seconds=float(d.get("uptime_seconds", 0)),
        )

    async def get_openai_config(self) -> OpenAIConfig:
        """查询当前 OpenAI 兼容 API 配置（公开信息）。

        对应 GET /v1/config/openai。
        提取自 bot_adapter.py !model show 命令。

        Raises:
            httpx.HTTPStatusError: 请求失败时抛出
        """
        resp = await self._http().get(f"{self._base_url}/v1/config/openai")
        resp.raise_for_status()
        d = resp.json()
        return OpenAIConfig(
            base_url=d.get("base_url", ""),
            model=d.get("model", ""),
            api_key_present=bool(d.get("api_key_present", False)),
        )

    async def update_openai_config(
        self, **kwargs: Any,
    ) -> dict[str, Any]:
        """更新 OpenAI 兼容 API 配置。

        对应 POST /v1/config/openai。
        提取自 bot_adapter.py !model set/key/url 命令。

        Args:
            **kwargs: 要更新的字段，可选 model, base_url, api_key

        Returns:
            更新后的完整配置 dict（AppConfigPublic 格式）

        Raises:
            httpx.HTTPStatusError: 请求失败时抛出
        """
        resp = await self._http().post(
            f"{self._base_url}/v1/config/openai", json=kwargs,
        )
        resp.raise_for_status()
        return resp.json()

    # ---- Memory ----

    async def run_dream_now(
        self, *, notify_conversation_key: str = "", notify_channel: str = "",
    ) -> dict[str, Any]:
        """手动触发一次记忆整理，对应 POST /v1/memory/dream/run。

        整理要跑几分钟，这里只等到「已受理」。给了 notify_conversation_key 的话，
        引擎跑完会把摘要推回那个会话。

        Returns:
            {"ok": bool, "status": "started" | "busy" | "unavailable"}
        """
        resp = await self._http().post(
            f"{self._base_url}/v1/memory/dream/run",
            json={
                "notify_conversation_key": notify_conversation_key,
                "notify_channel": notify_channel,
            },
        )
        resp.raise_for_status()
        return resp.json()

    # ---- Session Provider Override ----

    async def get_session_provider_override(self, session_id: str) -> dict[str, Any]:
        """查询 session 的 provider 覆写配置。"""
        resp = await self._http().get(
            f"{self._base_url}/v1/sessions/{_path_id(session_id)}/provider_override",
        )
        resp.raise_for_status()
        return resp.json()

    async def set_session_provider_override(
        self, session_id: str, override: dict[str, Any],
    ) -> dict[str, Any]:
        """设置 session 的 provider 覆写配置。"""
        resp = await self._http().put(
            f"{self._base_url}/v1/sessions/{_path_id(session_id)}/provider_override",
            json=override,
        )
        resp.raise_for_status()
        return resp.json()

    async def clear_session_provider_override(self, session_id: str) -> dict[str, Any]:
        """清除 session 的 provider 覆写配置。"""
        resp = await self._http().delete(
            f"{self._base_url}/v1/sessions/{_path_id(session_id)}/provider_override",
        )
        resp.raise_for_status()
        return resp.json()

    async def restart(
        self,
        target: str,
        *,
        reason: str | None = None,
        approval_id: str | None = None,
        session_id: str | None = None,
    ) -> bool:
        """触发 Engine 或全量重启。

        对应 POST /v1/admin/restart。

        Args:
            target: "engine"（仅重启引擎）或 "all"（全量重启）
            reason: 重启原因（可选）
            approval_id: 关联的审批 ID（可选）
            session_id: 关联的会话 ID（可选，用于重启后向该会话发通知）

        Returns:
            True 表示重启已调度
        """
        body: dict[str, Any] = {"target": target}
        if reason is not None:
            body["reason"] = reason
        if approval_id is not None:
            body["approval_id"] = approval_id
        if session_id is not None:
            body["session_id"] = session_id
        resp = await self._http().post(
            f"{self._base_url}/v1/admin/restart", json=body,
        )
        if resp.status_code < 400:
            return bool(resp.json().get("scheduled", False))
        return False

    # ================================================================
    #  Attachments — 文件上传
    # ================================================================

    async def upload_attachment(
        self,
        file_bytes: bytes,
        filename: str,
        *,
        conversation_key: str = "default",
        content_type: str | None = None,
    ) -> dict[str, Any]:
        """上传附件到 Supervisor，返回服务端路径等信息。

        对应 POST /v1/attachments/upload。

        Args:
            file_bytes: 文件二进制内容
            filename: 文件名（含扩展名）
            conversation_key: 附件归属的对话标识
            content_type: MIME 类型，不传则由服务端推断

        Returns:
            包含 path, name, size, mime_type, type 的字典
        """
        files = {"file": (filename, file_bytes, content_type or "application/octet-stream")}
        resp = await self._http().post(
            f"{self._base_url}/v1/attachments/upload",
            params={"conversation_key": conversation_key},
            files=files,
        )
        resp.raise_for_status()
        return resp.json()

    # ================================================================
    #  Lifecycle — 资源管理
    # ================================================================

    async def close(self) -> None:
        """关闭底层 HTTP 连接。

        应在 Bot 关闭时调用，释放连接池资源。
        重复调用安全。
        """
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
