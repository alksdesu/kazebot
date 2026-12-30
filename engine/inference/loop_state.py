"""推理循环共享状态与上下文持久化辅助。

从 ai_step.py 抽出，供 ai_step、llm_call、pseudo_handlers 共用。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TYPE_CHECKING

from toolbox.context import ToolContext, project_origin_of, project_root_of
from toolbox.registry import ToolRegistry
from providers.base import BaseProvider
from ..node import Node
from ..context_store import save_context_snapshot, write_context_snapshot
from ..conversation_store import ConversationWriter, WriteFailure
from ..memory_origin import task_origin

if TYPE_CHECKING:
    from ..context import RunContext
    from .tool_format import ToolFormatter


logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
#  辅助函数
# ---------------------------------------------------------------------------

# 终止型伪工具：同一轮里放到真工具之后执行，执行后任务结束
TERMINAL_TOOLS = frozenset({"finish", "ask"})

# 工具产出图片时补的那条 user 消息；运行期 _meta 和落盘 message_type 用同一个值，按它认出这不是新的用户输入
TOOL_RESULT_ATTACHMENT_TYPE = "tool_result_attachment"

CONVERSATION_WRITE_FAILED = "conversation_write_failed"
# 事件里最多列这么多条消息 id，条数照实写在 failed_count
_REPORTED_MESSAGE_IDS = 20


def _short(s: str, n: int) -> str:
    return s if len(s) <= n else s[:n] + "...<truncated>"


def _sanitize_context_id(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", (text or "ctx").strip() or "ctx")[:80]


def _persist_node_context(
    workspace_root: Path,
    session_id: str,
    task_id: str,
    node_id: str,
    messages: list[dict[str, Any]],
    *,
    step_count: int,
    context_ref: str = "",
    last_message_id: str = "",
) -> str:
    # DEPRECATED — Child Session 隔离（Phase D）
    # 本函数仅在 child session 模式关闭时（主节点 + compact dispatch）使用。
    # _persist_ctx 已在 child session 模式下跳过调用。
    # 待 child session 稳定后可删除。
    # [2026-05-07] 快照写入前清理控制流工具历史。
    # 原因：旧 snapshot 路径仍可能保存 finish tool_call/tool_result，后续恢复会造成 native 配对错误。
    # 做法：复用 L2 的控制流清洗，再过滤 dynamic/ephemeral/retry_hint。
    # 目的：ConversationStore 与旧 snapshot 两条持久化路径保持同一语义。
    from .tool_format import sanitize_control_tool_history
    _clean_history = sanitize_control_tool_history(messages)
    _persisted_msgs = [m for m in _clean_history if not m.get("_dynamic") and not m.get("_ephemeral") and not m.get("_retry_hint")]
    # Phase 3 (Session Conversation Store): snapshot version 升至 2，
    # 新增 last_message_id 字段指向 ConversationStore 中最后一条影子写入的消息。
    # messages 数组暂时保留（向后兼容），后续 Phase 可移除。
    snapshot: dict[str, Any] = {
        "version": 2,
        "node_id": node_id,
        "messages": _persisted_msgs,
        "step_count": int(step_count),
    }
    if last_message_id:
        snapshot["last_message_id"] = last_message_id
    if context_ref:
        return write_context_snapshot(workspace_root, context_ref, snapshot)
    context_id = _sanitize_context_id(f"{task_id}_{node_id}")
    return save_context_snapshot(workspace_root, session_id, snapshot, context_id=context_id)


# ---------------------------------------------------------------------------
#  推理循环共享状态
# ---------------------------------------------------------------------------

@dataclass
class _LoopState:
    """推理循环中的共享状态，供各子函数读写。"""

    # ---- 核心引用 ----
    rctx: "RunContext"
    node: Node
    # [provider-registry 2026-05-03] 推理状态只保存通用 provider 接口。
    # 原因：registry 可返回任意 BaseProvider 子类；做法：把类型改为 BaseProvider；
    # 目的：消除循环状态中的硬编码 provider 类型。
    provider: BaseProvider
    registry: ToolRegistry
    run_id: str
    context_ref: str
    runtime_cfg: dict[str, Any]
    streaming: bool

    # ---- 消息与工具 ----
    messages: list[dict[str, Any]]
    system_prompt: list[dict[str, Any]]
    is_block_mode: bool
    openai_tools: list[dict[str, Any]]
    history: list[dict[str, Any]]

    # ---- 附件 ----
    collected_attachments: list[dict[str, Any]]
    tool_produced_attachments: list[dict[str, Any]]

    # ---- 压缩 ----
    compact_threshold: int = 0
    compact_keep_recent: int = 6
    # 软阈值触发后台压缩、硬阈值才挂起当轮同步压；keep_recent_tokens > 0 时按 token
    # 决定保留多少原文，keep_recent 的段数语义退居兼容路径。
    compact_hard_threshold: int = 0
    compact_keep_recent_tokens: int = 0
    compacted: bool = False
    compact_async_requested: bool = False
    # 同步压缩失败过一次，本任务内不再挂起当轮去压：当前段自己超限时 supervisor 压不出东西，再发只会来回空转
    hard_compact_disabled: bool = False
    resume_data: dict[str, Any] | None = None
    last_prompt_tokens: int | None = None
    last_usage: dict | None = None  # 最近一次 LLM resp.usage，用于写入 assistant 消息 meta
    status_snapshot: dict[str, Any] | None = None
    status_refresh_count: int = 0
    status_can_refresh: bool = True

    # ---- LLM 重试 ----
    retry_max: int = 3
    retry_initial_delay: float = 1.0
    retry_max_delay: float = 30.0
    retry_backoff: float = 2.0
    plaintext_retry_count: int = 0
    plaintext_retry_max: int = 2
    truncation_retry_count: int = 0
    truncation_retry_max: int = 2

    # ---- Preempt ----
    preempt_after_step: bool = False
    preempt_inject_info: dict[str, Any] | None = None

    # ---- 流式 ----
    use_stream: bool = False

    # ---- 工具格式 ----
    formatter: ToolFormatter | None = None

    # ---- 已授权的真工具名集合（由 _filter_tool_specs 输出决定）----
    allowed_real_tools: set = field(default_factory=set)

    # ---- 可委派的目标节点（node.delegate_targets 去掉被 gating 摘掉的）----
    # 和上面那份一样，装的是「给模型看的那一份」。执行时拿它复核：
    # dispatch 目标是从工具名反查的，反查表是进程内全局的，别的节点注册过就查得到。
    allowed_dispatch_targets: set = field(default_factory=set)
    # 委派工具带了 isolation、repo 的目标：模型给别的目标硬塞隔离参数时按它拒绝
    isolating_targets: set = field(default_factory=set)

    # ---- 本任务内真实工具执行记录 ----
    # [AutoC 2026-07-11] Why: 某些绘图/媒体节点的模型会“伪造工具调用”——
    # 在自然语言里编造 tool result 说生图成功，却从未真正调用 nai_generate_*，
    # 导致 finish 谎报成功、图片从未生成也从未发送。How: 每次真实工具执行完成后，
    # 记录成功执行过的真实工具名，供 finish 硬校验钩子核对。Purpose: 让节点无法在
    # 没有真实成功工具调用的情况下 finish 报成功。
    succeeded_real_tools: set = field(default_factory=set)
    failed_real_tools: set = field(default_factory=set)

    # 最近一轮工具调用被 before_tool_call 整轮拦下：步数用完收尾时，这一轮的正文不能当结论交付
    last_round_blocked: bool = False

    # ---- Phase 3 (Session Conversation Store): 最近一次 shadow write 的 Message.id ----
    # 由 _shadow_write() 更新，_persist_ctx() 写入 snapshot 的 last_message_id 字段，
    # 为后续 snapshot 瘦身（不再存完整 messages 数组）做准备。
    last_shadow_message_id: str = ""

    # ---- 待办清单：节点 yaml 声明 todo: true、且不是系统任务时才启用 ----
    todo_enabled: bool = False
    todos: list = field(default_factory=list)
    # 恢复后的第一步要从本任务的调用记录重建一次清单，之后不再重建
    todos_restored: bool = False

    # ---- 上下文管理 ----
    # 和 last_prompt_tokens 同一次请求的字符数，请求视图按两者的比例估 token
    last_prompt_chars: int = 0
    # 模型的上下文窗口（查不到为 None）；第一次 before_step 时按它收紧压缩阈值，每个 loop state 只算一次
    context_window: int | None = None
    context_window_checked: bool = False
    # 本任务较早轮次的进度摘要（engine.task_digest.TaskDigest），只换请求视图；挂起后恢复时从磁盘读回一次
    task_digest: Any = None
    task_digest_restored: bool = False

    # ---- 这一次请求的思考起止时间：流式里第一个思考 token、第一个正文 token；每次发请求前清空 ----
    _reasoning_started_iso: str = ""
    _reasoning_ended_iso: str = ""


def _reasoning_fields(ls: _LoopState, resp: Any) -> dict[str, Any]:
    """模型这次回复的思维链和思考计时，展开进 MessageMeta。

    凡是把模型真实回复写进历史的路径都要带上：DeepSeek 思考模式带工具时，之后每次请求都要把它原样传回。
    """
    reasoning = str(getattr(resp, "reasoning", "") or "")
    return {
        "reasoning": reasoning,
        "has_reasoning": bool(reasoning),
        "reasoning_started_at": str(getattr(ls, "_reasoning_started_iso", "") or ""),
        "reasoning_ended_at": str(getattr(ls, "_reasoning_ended_iso", "") or ""),
    }


def conversation_writer(rctx: Any) -> ConversationWriter | None:
    """本任务的对话写入器，挂着 conversation_store 才有。"""
    writer = getattr(rctx, "conversation_writer", None)
    if isinstance(writer, ConversationWriter):
        return writer
    store = getattr(rctx, "conversation_store", None)
    if store is None:
        return None
    writer = ConversationWriter(store)
    rctx.conversation_writer = writer
    return writer


async def flush_conversation_writes(rctx: Any) -> None:
    """等本任务提交过的对话写入全部落盘。重试过仍没写进去的发一条会话事件报出来，任务照常往下走。"""
    writer = getattr(rctx, "conversation_writer", None)
    if not isinstance(writer, ConversationWriter):
        return
    await writer.flush()
    failures = writer.take_failures()
    if failures:
        await _report_write_failures(rctx, failures)


async def _report_write_failures(rctx: Any, failures: list[WriteFailure]) -> None:
    emit = getattr(rctx, "emit_event", None)
    for payload in _write_failure_payloads(failures, task_id=str(getattr(rctx, "task_id", "") or "")):
        delivered = False
        if callable(emit):
            # 上报点多在 finally 里，这里抛出去会顶掉任务本来的结果
            try:
                delivered = bool(await emit(CONVERSATION_WRITE_FAILED, payload))
            except Exception:
                logger.debug("conversation_write_failed event could not be sent", exc_info=True)
        if not delivered:
            logger.warning("conversation write failure was not reported to the supervisor: %s", payload["message"])


def _write_failure_payloads(failures: list[WriteFailure], *, task_id: str = "") -> list[dict[str, Any]]:
    """每个会话一条 conversation_write_failed 的 payload，message 是给人看的一句话。"""
    by_session: dict[str, list[WriteFailure]] = {}
    for failure in failures:
        by_session.setdefault(failure.session_id, []).append(failure)
    payloads: list[dict[str, Any]] = []
    for session_id, items in by_session.items():
        reason = "；".join(dict.fromkeys(item.reason for item in items))
        payload: dict[str, Any] = {
            "message": f"对话历史有 {len(items)} 条没写进会话 {session_id}：{reason}",
            "session_id": session_id,
            "failed_count": len(items),
            "message_ids": [item.message_id for item in items[:_REPORTED_MESSAGE_IDS]],
            "reason": reason,
        }
        if task_id:
            payload["task_id"] = task_id
        payloads.append(payload)
    return payloads


def compact_target_session_id(ls: _LoopState) -> str:
    """压缩应该改写哪个 durable session。

    accumulate 模式的子节点历史存在自己的 JSONL 里，压它自己的 session；没有
    child_session_id 时（entry branch）才回落到父会话，否则改写的是马上要删的分支。
    自动压缩、手动 compact_context、L2 snip 必须用同一个答案 —— 少一处就会把子节点
    的摘要写进父会话，把父会话历史整段换成「子节点干了什么」。
    """
    return context_archive_session_id(ls.rctx)


def context_archive_session_id(rctx: Any) -> str:
    """compact_target_session_id 的同一个答案，只要 RunContext：循环状态还没建起来的地方也要用它。

    context archive、超长工具输出落盘和 read_tool_output 都按这个会话键存取。
    """
    child_sid = str(getattr(rctx, "child_session_id", "") or "").strip()
    if child_sid:
        return child_sid
    return str(getattr(rctx, "parent_session_id", "") or getattr(rctx, "session_id", "") or "").strip()


# ToolContext 之外挂在实例上的节点级属性；后台快照要照这份清单一起复制
TOOL_CONTEXT_EXTRA_ATTRS: tuple[str, ...] = (
    "_node_id", "_node_extra", "_memory_subjects", "_memory_origin",
    "_route_conversation_key", "_parent_conversation_key",
    "_context_archive_session_id",
)


def build_tool_context(ls: _LoopState, *, tool_call_id: str = "") -> ToolContext:
    """当前节点调工具、做策略判定用的 ToolContext；真工具和伪工具共用这一份。"""
    task_context = getattr(ls.rctx, "task_context", None) or {}
    ctx = ToolContext(
        supervisor_url=ls.rctx.supervisor_url,
        session_id=ls.rctx.session_id,
        run_id=ls.rctx.task_id or ls.run_id or ls.node.id,
        worker_id=ls.rctx.worker_id,
        workspace_root=ls.rctx.workspace_root,
        project_root=project_root_of(ls.rctx),
        project_origin=project_origin_of(ls.rctx),
        http=ls.rctx.http,
        registry=ls.registry,
        task_id=ls.rctx.task_id,
        session_generation=ls.rctx.session_generation,
        # 节点跑在入口分支上时，审批和工具事件要落到持久的主会话
        parent_session_id=getattr(ls.rctx, "parent_session_id", "") or "",
        conversation_key=str(task_context.get("conversation_key", "")).strip(),
        platform_auth=dict(task_context.get("platform_auth") or {}),
        # 审批卡按 tool_call_id 挂到对应的工具卡片上
        tool_call_id=tool_call_id,
        node_id=ls.node.id,
        claim_id=str(getattr(ls.rctx, "claim_id", "") or ""),
    )
    attach_node_scope(ctx, ls.node, task_context)
    ctx._context_archive_session_id = compact_target_session_id(ls)
    return ctx


def attach_node_scope(ctx: ToolContext, node: Node, task_context: dict[str, Any]) -> None:
    """工具替哪个节点跑就挂哪个节点的配置和记忆去向；节点自己调用和替它跑的独立工具任务共用。"""
    # 插件（如 save_memory）从 node.extra 读节点级配置，不必再读一遍 yaml
    ctx._node_id = node.id  # type: ignore[attr-defined]
    ctx._node_extra = node.extra  # type: ignore[attr-defined]
    # 注入了谁的跨会话档案，就得让记忆工具够得着那份档案 —— 否则模型只改 content
    # 的一次更新会在会话 namespace 里新长一条，读的时候又被档案那份去重盖掉。
    ctx._memory_subjects = list(  # type: ignore[attr-defined]
        (task_context.get("memory_hints") or {}).get("subjects") or []
    )
    # dispatch 子节点的运行期 conversation_key 是 agent:...（fresh/fork 还带 uuid）；
    # 记忆工具要落到发起会话的 namespace，和注入侧算出同一个答案。
    ctx._route_conversation_key = str(task_context.get("route_conversation_key") or "")  # type: ignore[attr-defined]
    ctx._parent_conversation_key = str(task_context.get("parent_conversation_key") or "")  # type: ignore[attr-defined]
    ctx._memory_origin = task_origin(task_context)  # type: ignore[attr-defined]


def _persist_ctx(ls: _LoopState, step_count: int) -> str:
    """便捷函数：持久化当前节点上下文快照。

    Phase 3: 将 ls.last_shadow_message_id 传入 snapshot，
    记录 ConversationStore 中最后一条影子写入消息的 ID。

    Child Session 隔离（Phase B）：child session 模式下跳过 snapshot 写入，
    所有消息已实时写入 child session 的 JSONL，不需要冗余 snapshot。
    返回空字符串，task result 中不产生 context_ref。

    Step 2（2026-04-16）：主节点切 ConversationStore 时同样跳过 snapshot。
    engine.child_session.main_session_enabled=true 时，主节点的消息
    同样由 _shadow_write 实时写入 data/conversations/{session_id}.jsonl，
    写 snapshot 是冗余的。flag 关闭时回退到旧行为。
    """
    # Child Session 模式：消息已实时写入 JSONL，不需要 snapshot
    child_sid = getattr(ls.rctx, 'child_session_id', '')
    if child_sid:
        return ""  # 不产生 context_ref
    # Step 2：主节点 ConversationStore 模式也跳过 snapshot
    try:
        from clonoth_runtime import load_runtime_config, main_session_enabled
        _rc = load_runtime_config(ls.rctx.workspace_root)
        if main_session_enabled(_rc):
            return ""
    except Exception:
        pass
    # 旧路径（flag 关闭时的回退）：正常写 snapshot
    return _persist_node_context(
        ls.rctx.workspace_root, ls.rctx.session_id,
        ls.rctx.task_id or ls.run_id or ls.node.id, ls.node.id, ls.messages,
        step_count=step_count, context_ref=ls.context_ref,
        last_message_id=ls.last_shadow_message_id,
    )
