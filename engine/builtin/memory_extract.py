"""Built-in supervisor hook handler for automatic memory extraction."""
from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from clonoth_runtime import get_bool, get_int, get_str, load_runtime_config
from engine.memory_expiry import local_stamp, memory_timezone, now_text
from engine.memory_namespace import (
    InvalidMemoryNamespace,
    conversation_namespace,
    memory_book_files,
    memory_dir,
    namespace_conversation_key,
    task_memory_namespace,
)
from engine.memory_origin import TASK_ORIGIN_KEY, task_origin
from engine.node import load_node


log = logging.getLogger(__name__)


# Why: the built-in loader discovers handlers from per-file metadata.
# How: declare the handler class, hook methods, and priority in one place.
# Purpose: remove central hard-coded registration while keeping this handler self-describing.
PLUGIN_META = {
    "handler_class": "MemoryExtractHandler",
    "hook_points": [
        ("on_entry_task_complete", "on_task_complete"),
        ("on_inbound_message", "on_inbound"),
    ],
    "priority": 100,
    # Why: memory_extract writes new entries that knowledge_inject must cache-invalidate.
    # How: declare the dependency so loader ensures knowledge_inject loads first.
    # Purpose: fail clearly if knowledge_inject is missing rather than silent runtime errors.
    "requires": ["knowledge_inject"],
}


class MemoryExtractHandler:
    """Handle idle automatic memory extraction through injected callbacks.

    Why: this handler now lives under engine.builtin and therefore cannot import
    supervisor internals. How: every supervisor operation is read from the hook
    context as a callback or plain value. Purpose: keep memory extraction behavior
    while removing the old supervisor -> handler -> supervisor dependency loop.
    """

    name = "memory_extract"
    # Delayed extraction is replay-safe because its intent and created-task marker
    # are durable; the effect is completed only after task creation is durable.
    post_work_idempotent = True

    def __init__(self) -> None:
        # [2026-05-23] Why: compacted conversations can shrink message counts,
        # while entry-task completions remain monotonic within this handler. How:
        # count every qualifying entry-task finish per session. Purpose: make the
        # auto-extract increment gate use task granularity instead of message offsets.
        self._memory_extract_task_counts: dict[str, int] = {}
        # [2026-05-23] Why: idle timers can be cancelled before extraction, but
        # those passed entry tasks should still count toward a later threshold.
        # How: keep a separate committed cursor that only moves when the timer
        # fires. Purpose: compute task increments correctly across cancelled idle windows.
        self._memory_extract_last_extracted_task_counts: dict[str, int] = {}
        # [AutoC 2026-05-24] Why: compact summaries can occupy many durable
        # message indexes, so a message cursor can select the wrong transcript
        # slice. How: keep the exact unextracted entry task ids per session and
        # later match ConversationStore.source_task_id. Purpose: extract only the
        # messages that belong to completed entry tasks that have not committed.
        self._memory_extract_pending_task_ids: dict[str, list[str]] = {}
        # Why: automatic extraction waits for user idleness. How: keep one daemon
        # Timer per session and replace it on later qualifying finishes. Purpose:
        # avoid extracting memory while the user is still sending follow-ups.
        self._memory_extract_timers: dict[str, threading.Timer] = {}
        # Why: pending task ids must commit only if the idle timer fires. How:
        # keep the prepared transcript until the timer callback commits it.
        # Purpose: cancelled idle windows can be retried by the next entry-node
        # finish without losing the associated source_task_id values.
        self._memory_extract_pending: dict[str, dict[str, Any]] = {}

    def on_task_complete(self, ctx: dict[str, Any]) -> None:
        """Schedule memory extraction once for one durable post-work phase."""
        task = ctx.get("task")
        if task is None:
            return
        self._maybe_trigger_memory_extract_locked(ctx=ctx, task=task)

    def on_inbound(self, ctx: dict[str, Any]) -> None:
        """Cancel pending idle extraction when a new inbound message arrives."""
        session_id = str(ctx.get("session_id") or "").strip()
        if not session_id:
            return
        cancel_persisted = ctx.get("cancel_memory_extract_intents")
        if callable(cancel_persisted):
            cancel_persisted(session_id)
        lock = ctx.get("acquire_lock")
        if lock is None:
            self._cancel_memory_extract_idle_locked(session_id)
            return
        # Why: inbound cancellation touches the same handler dictionaries as the
        # timer callback. How: use the injected re-entrant supervisor lock when it
        # is available. Purpose: keep cancellation serialized without importing
        # SupervisorState or reaching into private attributes.
        with lock:
            self._cancel_memory_extract_idle_locked(session_id)

    def _maybe_trigger_memory_extract_locked(self, *, ctx: dict[str, Any], task: Any) -> None:
        """Entry-node finish gate for automatic memory extraction."""
        # Why: only successful entry-node finishes represent complete conversation
        # turns. How: keep the old action/kind/system-task gates using only task
        # values. Purpose: prevent child tasks or internal system tasks from
        # recursively triggering extraction.
        act = str((getattr(task, "result", None) or {}).get("action") or "").strip()
        if act != "finish" or not _task_kind_is_node(task):
            log.debug("memory_extract gate: blocked by action=%s kind=%s", act, getattr(task, "kind", "?"))
            return
        task_input = getattr(task, "input", {}) or {}
        if task_input.get("_system_task"):
            log.debug("memory_extract gate: blocked by _system_task")
            return
        # 用户轮次按 task 来源判定，不比对入口节点 id：入口是"平台 × 会话 × 消息能力"
        # 三维决定的（qq.orchestrator / chat.vision / draw.* / 前端任选节点），
        # 单个全局标量不可能同时等于它们。
        if getattr(task, "source_inbound_seq", None) is None:
            log.debug("memory_extract gate: task not created from an inbound turn")
            return
        # [2026-06-04] Why: fresh child tasks are short-lived and disposable (session
        # cleaned within 24h), so extracting memory from them wastes CPU. However,
        # accumulate/persistent child nodes (like Smith) maintain long-lived sessions
        # with valuable context worth extracting. How: check dispatch_context_mode
        # from task input — only skip fresh children. Purpose: enable memory
        # extraction for persistent sub-agents while still filtering throwaway tasks.
        caller_tid = getattr(task, "caller_task_id", None)
        if caller_tid:
            ctx_mode = str(task_input.get("dispatch_context_mode") or "").strip()
            if ctx_mode == "fresh" or not ctx_mode:
                log.debug("memory_extract gate: blocked by caller_task_id=%s (fresh/unknown child)", str(caller_tid)[:8])
                return
            log.debug("memory_extract gate: allowing %s child (context_mode=%s)", str(caller_tid)[:8], ctx_mode)
        # [2026-05-23 fix] Entry tasks run on temporary branch sessions (task.session_id
        # starts with 'branch_'), but they represent real user conversation turns. The
        # on_entry_task_complete hook passes the merged parent session in ctx["session_id"].
        # Only filter by task_id prefix (which is never 'branch_' for entry tasks);
        # do NOT filter by task.session_id — that would block all entry task extractions.
        task_id_str = str(getattr(task, "task_id", "") or "")
        if task_id_str.startswith("branch_"):
            log.debug("memory_extract gate: blocked by branch task_id=%s", task_id_str[:16])
            return
        log.debug("memory_extract: entered gate check for task %s node=%s", task_id_str[:8], getattr(task, 'node_id', '?'))

        workspace_root = ctx.get("workspace_root")
        if workspace_root is None:
            log.debug("memory_extract gate: no workspace_root")
            return
        workspace_root = Path(workspace_root)
        runtime_cfg = load_runtime_config(workspace_root)
        if not get_bool(runtime_cfg, "memory.auto_extract.enabled", False):
            log.debug("memory_extract gate: auto_extract disabled")
            return
        log.debug(
            "memory_extract: passed gates for task %s runtime_session=%s route_session=%s",
            str(getattr(task, "task_id", "?") or "?")[:8],
            getattr(task, "session_id", "?"),
            ctx.get("session_id"),
        )

        # Why: a task that explicitly saved memory has already handled the turn.
        # How: preserve the old save_memory tool-name mutual exclusion. Purpose:
        # avoid duplicate memory entries from automatic extraction.
        tool_names = (getattr(task, "result", None) or {}).get("_tool_names") or []
        if "save_memory" in tool_names:
            log.debug("memory_extract TRACE: BLOCKED by save_memory in tool_names")
            return

        # [Fork/Merge 2026-05-17] Why: completed entry tasks run on temporary
        # branch sessions, while on_entry_task_complete passes the merged parent
        # session in ctx["session_id"]. How: prefer the hook route session and
        # fall back to the task runtime session for legacy/non-branch tasks.
        # Purpose: pending task ids and transcript extraction read durable parent
        # history rather than the temporary branch name after merge.
        session_id = str(ctx.get("session_id") or getattr(task, "session_id", "") or "").strip()
        if not session_id:
            log.debug("memory_extract: skip, empty session_id")
            return
        log.debug("memory_extract TRACE: session_id=%s (ctx=%s task=%s)", session_id, ctx.get('session_id'), getattr(task, 'session_id', '?'))
        try:
            memory_namespace = _source_memory_namespace(workspace_root, task)
        except InvalidMemoryNamespace as exc:
            # 在计数之前挡：配置不改，这个会话的每一轮都会再撞上一次，攒下的任务 id 只增不减。
            log.warning("memory_extract: skip session %s, its node has no usable namespace: %s", session_id, exc)
            return
        # [2026-05-23] Why: entry-task completions remain monotonic within this
        # handler and are still useful for diagnostics. How: keep the historical
        # total task counter unchanged. Purpose: preserve observability while the
        # trigger threshold below uses the unextracted pending-task-id list.
        task_count = self._memory_extract_task_counts.get(session_id, 0) + 1
        self._memory_extract_task_counts[session_id] = task_count
        # [AutoC 2026-05-24] Why: message indexes are polluted by compact summary
        # records and no longer identify new dialogue. How: append the exact entry
        # task id that passed every gate. Purpose: later build the transcript by
        # ConversationStore.source_task_id membership.
        pending_task_ids = self._memory_extract_pending_task_ids.setdefault(session_id, [])
        pending_task_ids.append(task_id_str)
        pending_task_count = len(pending_task_ids)

        min_increment = get_int(runtime_cfg, "memory.auto_extract.min_increment", 3, min_value=1, max_value=100)
        last_extracted_task_count = self._memory_extract_last_extracted_task_counts.get(session_id, 0)
        log.debug(
            "memory_extract TRACE: task_count=%d last_extracted_task_count=%d pending_task_count=%d min_incr=%d",
            task_count,
            last_extracted_task_count,
            pending_task_count,
            min_increment,
        )
        if pending_task_count < min_increment:
            log.debug(
                "memory_extract: pending_task_count=%d < min_increment=%d (task_count=%d, last_extracted_task_count=%d)",
                pending_task_count,
                min_increment,
                task_count,
                last_extracted_task_count,
            )
            # [2026-05-23 / AutoC 2026-05-24] Why: low-volume sessions may not
            # reach the task threshold quickly. How: keep the fallback idle path,
            # but prepare its transcript from pending source_task_id values instead
            # of a message cursor. Purpose: preserve low-volume extraction without
            # reintroducing msg-index slicing.
            fallback_delay = get_int(
                runtime_cfg,
                "memory.auto_extract.idle_fallback_delay_sec",
                120,
                min_value=5,
                max_value=3600,
            )
            log.debug(
                "memory_extract TRACE: scheduling FALLBACK timer (%ds) for session %s task_count=%d pending_task_count=%d",
                fallback_delay,
                session_id,
                task_count,
                pending_task_count,
            )
            pending_extract = self._prepare_memory_extract_pending_locked(
                ctx=ctx,
                task=task,
                workspace_root=workspace_root,
                runtime_cfg=runtime_cfg,
                session_id=session_id,
                task_count=task_count,
                memory_namespace=memory_namespace,
            )
            if pending_extract is not None:
                self._schedule_memory_extract_idle_locked(
                    ctx=ctx,
                    session_id=session_id,
                    pending_extract=pending_extract,
                    delay_sec=fallback_delay,
                    timer_label="fallback idle",
                )
            return
        pending_extract = self._prepare_memory_extract_pending_locked(
            ctx=ctx,
            task=task,
            workspace_root=workspace_root,
            runtime_cfg=runtime_cfg,
            session_id=session_id,
            task_count=task_count,
            memory_namespace=memory_namespace,
        )
        if pending_extract is None:
            return

        # [2026-04-26] P4b pre-injection stays removed: large memory lists polluted
        # the main session history and could exceed context budgets. The extractor
        # node prompt already contains duplicate-prevention instructions.
        idle_delay = get_int(runtime_cfg, "memory.auto_extract.idle_delay_sec", 30, min_value=5, max_value=120)
        log.debug(
            "memory_extract TRACE: scheduling NORMAL timer (%ds) for session %s task_count=%d pending_task_count=%d",
            idle_delay,
            session_id,
            task_count,
            pending_task_count,
        )
        self._schedule_memory_extract_idle_locked(
            ctx=ctx,
            session_id=session_id,
            pending_extract=pending_extract,
            delay_sec=idle_delay,
            timer_label="idle",
        )

    def _prepare_memory_extract_pending_locked(
        self,
        *,
        ctx: dict[str, Any],
        task: Any,
        workspace_root: Path,
        runtime_cfg: dict[str, Any],
        session_id: str,
        task_count: int,
        memory_namespace: str,
    ) -> dict[str, Any] | None:
        """Build the pending extraction payload shared by normal and fallback timers."""
        # [AutoC 2026-05-24] Why: msg-index ranges can include compact summaries
        # and miss the real new turn. How: copy the current uncommitted task-id
        # list and read ConversationStore directly. Purpose: prepare a transcript
        # from messages whose source_task_id exactly belongs to pending entry tasks.
        pending_task_ids = list(self._memory_extract_pending_task_ids.get(session_id, []))
        if not pending_task_ids:
            return None
        try:
            from engine.conversation_store import ConversationStore

            store = ConversationStore(workspace_root / "data" / "conversations")
            all_msgs = store.load(session_id)
        except Exception as exc:
            log.debug("memory_extract: failed to load ConversationStore for session %s: %s", session_id, exc)
            return None

        # [AutoC 2026-05-24] Why: the pending list is ordered for payload
        # observability, but membership checks should be exact and efficient. How:
        # convert it to a set only for filtering while preserving store order in
        # the resulting messages. Purpose: the transcript stays chronologically
        # readable and includes every message from each pending task.
        pending_task_id_set = set(pending_task_ids)
        task_msgs = [m for m in all_msgs if m.source_task_id in pending_task_id_set]
        transcript = _format_transcript_for_extract(task_msgs, zone=memory_timezone(workspace_root))
        if not transcript.strip():
            return None

        extractor_node = get_str(runtime_cfg, "memory.auto_extract.node_id", "system.memory_extractor").strip()
        task_input = getattr(task, "input", {}) or {}
        task_context = task_input.get("task_context") if isinstance(task_input.get("task_context"), dict) else {}
        conversation_key = str(task_context.get("conversation_key") or "").strip()
        return {
            "session_id": session_id,
            "source_task_id": str(getattr(task, "task_id", "") or ""),
            "session_generation": int(getattr(task, "session_generation", 0) or 0),
            "transcript": transcript,
            "task_count": task_count,
            "pending_task_ids": pending_task_ids,
            "extractor_node": extractor_node,
            "kind": getattr(task, "kind", "node"),
            "conversation_key": conversation_key,
            # 提取结果必须落在注入侧下一轮会读的目录：持久化子节点的会话键是 agent:...，
            # 按它派生出的目录没有任何一方会读。
            "memory_namespace": memory_namespace,
            # 提取任务自己的会话键只点名目录，看不出这段对话发生在哪个渠道。
            TASK_ORIGIN_KEY: task_origin(task_context),
        }

    def _schedule_memory_extract_idle_locked(
        self,
        *,
        ctx: dict[str, Any],
        session_id: str,
        pending_extract: dict[str, Any],
        delay_sec: int,
        timer_label: str,
    ) -> None:
        """Persist a delayed extraction intent; use a local Timer only for legacy contexts."""
        phase_id = str(ctx.get("post_phase_id") or "").strip()
        effect_id = f"{phase_id}:memory_extract_schedule" if phase_id else f"memory_extract:{session_id}"
        intent = dict(pending_extract)
        intent.update({
            "intent_id": effect_id,
            "effect_id": effect_id,
            "phase_id": phase_id,
            "post_work_id": str(ctx.get("post_work_id") or ""),
            "due_at": (datetime.now(timezone.utc) + timedelta(seconds=delay_sec)).isoformat(),
            "timer_label": timer_label,
        })
        persist_intent = ctx.get("persist_memory_extract_intent")
        if callable(persist_intent):
            # Persist first: a crash after the effect-start ledger write can no
            # longer strand a started effect without the delayed work payload.
            persisted = persist_intent(intent)
            if persisted is False:
                log.info("memory_extract: completed durable intent suppressed effect=%s", effect_id)
                return
            claim_effect = ctx.get("claim_phase_effect")
            if effect_id and callable(claim_effect):
                claim_effect(effect_id)
            self._memory_extract_pending[session_id] = intent
            log.debug(
                "memory_extract TRACE: durable intent scheduled [%s] session=%s due_at=%s",
                timer_label, session_id, intent["due_at"],
            )
            return

        old_timer = self._memory_extract_timers.pop(session_id, None)
        if old_timer is not None:
            old_timer.cancel()
        self._memory_extract_pending[session_id] = intent
        timer = threading.Timer(delay_sec, self._fire_memory_extract_idle, args=[dict(ctx), session_id])
        timer.daemon = True
        self._memory_extract_timers[session_id] = timer
        timer.start()

    def _cancel_memory_extract_idle_locked(self, session_id: str) -> None:
        """Cancel a pending idle memory extraction for one session."""
        sid = str(session_id or "").strip()
        if not sid:
            return
        timer = self._memory_extract_timers.pop(sid, None)
        if timer is not None:
            timer.cancel()
        pending = self._memory_extract_pending.pop(sid, None)
        if timer is not None or pending is not None:
            log.debug("memory_extract TRACE: INBOUND CANCEL timer for session %s (had_timer=%s had_pending=%s)", sid, timer is not None, pending is not None)

    def restore_persisted_intent(self, intent: dict[str, Any]) -> None:
        """Rebuild handler counters needed if a recovered intent is later cancelled."""
        sid = str(intent.get("session_id") or "").strip()
        if not sid:
            return
        task_count = _safe_int(intent.get("task_count"), 0)
        pending_ids = [str(item) for item in (intent.get("pending_task_ids") or []) if str(item)]
        self._memory_extract_task_counts[sid] = max(
            task_count, self._memory_extract_task_counts.get(sid, 0),
        )
        self._memory_extract_pending_task_ids[sid] = pending_ids
        self._memory_extract_pending[sid] = dict(intent)

    def _fire_memory_extract_idle(self, ctx: dict[str, Any], session_id: str) -> None:
        """Legacy local-Timer path; durable Supervisor timers call the same executor."""
        sid = str(session_id or "").strip()
        if not sid:
            return
        pending_extract = self._memory_extract_pending.get(sid)
        self._memory_extract_timers.pop(sid, None)
        if isinstance(pending_extract, dict):
            self.fire_persisted_intent(ctx, pending_extract)

    def fire_persisted_intent(self, ctx: dict[str, Any], pending_extract: dict[str, Any]) -> None:
        """Create the real extractor task once, then complete the durable intent/effect."""
        sid = str(pending_extract.get("session_id") or "").strip()
        intent_id = str(pending_extract.get("intent_id") or pending_extract.get("effect_id") or "").strip()
        transcript = str(pending_extract.get("transcript") or "")
        if not sid or not intent_id or not transcript.strip():
            raise ValueError("invalid persisted memory extraction intent")

        task_exists = ctx.get("memory_extract_task_exists")
        already_created = bool(callable(task_exists) and task_exists(intent_id))
        task_count = _safe_int(
            pending_extract.get("task_count"), self._memory_extract_task_counts.get(sid, 0),
        )
        session_generation = _safe_int(pending_extract.get("session_generation"), 0)
        if session_generation <= 0:
            current_generation = ctx.get("current_session_generation")
            session_generation = int(current_generation(sid) or 1) if callable(current_generation) else 1
        extractor_node = str(pending_extract.get("extractor_node") or "system.memory_extractor").strip()
        extractor_node = extractor_node or "system.memory_extractor"

        if not already_created:
            create_task = ctx.get("create_task")
            if not callable(create_task):
                raise RuntimeError("memory extraction create_task callback is unavailable")
            workspace_value = ctx.get("workspace_root") or pending_extract.get("workspace_root")
            workspace_root = Path(workspace_value) if workspace_value is not None else None
            try:
                memory_namespace = _intent_memory_namespace(pending_extract)
                # 会话键直接点名注入侧要读的目录：持久化子节点的 agent: 键推不出那个目录。
                memory_conversation_key = namespace_conversation_key(memory_namespace)
                book_names = _book_names(workspace_root, memory_namespace)
            except InvalidMemoryNamespace as exc:
                # 抛出去 supervisor 会隔几秒重放；坏掉的意图重放多少遍都一样，只能丢掉。
                log.warning("memory_extract: dropping intent %s: %s", intent_id, exc)
            else:
                # 换算「明天」「下周」、判断到期时间都得知道今天几号；对话记录里另外标着每段话是什么时候说的。
                header = f"当前时间：{now_text(memory_timezone(workspace_root))}\n"
                if book_names:
                    header += (
                        f"当前已有的 memory book 列表：{', '.join(book_names)}\n"
                        "保存时优先使用已有 book，也可以创建新 book。\n"
                    )
                child_sid = f"child_{uuid.uuid4().hex[:12]}"
                create_task(
                    session_id=sid,
                    session_generation=session_generation,
                    kind=pending_extract.get("kind") or "node",
                    node_id=extractor_node,
                    input_data={
                        "instruction": f"{header}\n{transcript}",
                        "child_session_id": child_sid,
                        "_system_task": True,
                        "_memory_extract_intent_id": intent_id,
                        "task_context": {
                            "conversation_key": memory_conversation_key,
                            TASK_ORIGIN_KEY: str(pending_extract.get(TASK_ORIGIN_KEY) or ""),
                        },
                    },
                    continuation={},
                    source_inbound_seq=None,
                    caller_task_id=None,
                )

        # Move cursors only after task_created is durable (or observed on recovery).
        self._memory_extract_task_counts[sid] = task_count
        self._memory_extract_last_extracted_task_counts[sid] = task_count
        self._memory_extract_pending_task_ids[sid] = []
        self._memory_extract_pending.pop(sid, None)
        complete_intent = ctx.get("complete_memory_extract_intent")
        if callable(complete_intent):
            complete_intent(intent_id)


def _source_memory_namespace(workspace_root: Path, task: Any) -> str:
    """跑完这一轮的节点在它的会话里读哪个 namespace，和注入侧同一个算法。

    节点自带 memory_book 不合规时抛 InvalidMemoryNamespace。
    """
    task_input = getattr(task, "input", None) or {}
    task_context = task_input.get("task_context") if isinstance(task_input.get("task_context"), dict) else {}
    node_id = str(getattr(task, "node_id", "") or "").strip()
    node = load_node(workspace_root, node_id) if node_id else None
    memory_book = (node.extra or {}).get("memory_book") if node is not None else None
    return task_memory_namespace(memory_book, task_context)


def _intent_memory_namespace(intent: dict[str, Any]) -> str:
    """提取结果写进哪个 namespace。持久化的意图里不一定有这一项，没有就从会话键推。"""
    if "memory_namespace" in intent:
        return str(intent.get("memory_namespace") or "").strip()
    return conversation_namespace(intent.get("conversation_key"))


def _book_names(workspace_root: Path | None, namespace: str) -> list[str]:
    if workspace_root is None:
        return []
    directory = memory_dir(workspace_root, namespace)
    return [path.stem for path in memory_book_files(directory)]


def _task_kind_is_node(task: Any) -> bool:
    """Return whether a task is a node task without depending on task enums."""
    # Why: importing the supervisor task enum would recreate the cycle this move is
    # meant to remove. How: compare the enum value when present, otherwise compare
    # the plain string. Purpose: keep the gate compatible with real tasks and
    # lightweight tests.
    kind = getattr(task, "kind", "")
    value = getattr(kind, "value", kind)
    return str(value) == "node"


def _message_time(raw: Any) -> datetime | None:
    """消息的 created_at；空的、读不懂的是 None，不带时区的按 UTC 读。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


# 隔这么久才接着说的话另标一次时间，跨了天也标：提取器要据此把「明天」「下周」换成具体日期。
_TIME_MARK_GAP = timedelta(minutes=30)


def _format_transcript_for_extract(
    messages: list[Any], *, max_chars: int = 12000, zone: tzinfo | None = None,
) -> str:
    """Format task-scoped messages into readable transcript text.

    Each message reads "User: ..." or "Assistant: ...". Given a zone, a line such as
    "[2026-10-30 21:15 周五]" marks when each stretch of the conversation was said.
    """
    lines: list[tuple[str, datetime | None]] = []
    for msg in messages:
        if isinstance(msg, dict):
            role = str(msg.get("role") or "")
            content: Any = msg.get("content", "")
            message_type = str(msg.get("message_type") or msg.get("type") or "")
            name = str(msg.get("name") or "")
            created_at = msg.get("created_at")
        else:
            role = str(getattr(msg, "role", "") or "")
            content = getattr(msg, "content", "")
            message_type = str(getattr(msg, "message_type", "") or "")
            name = str(getattr(msg, "name", "") or "")
            created_at = getattr(msg, "created_at", "")
        if role == "system":
            continue
        if isinstance(content, list):
            # Why: older session message dictionaries can contain multimodal
            # content lists. How: preserve only text parts before formatting.
            # Purpose: avoid leaking raw attachment dictionaries to the extractor.
            texts = [p.get("text", "") for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)]
            content = "\n".join(texts)
        if not isinstance(content, str):
            content = str(content)
        if not content.strip():
            continue
        is_tool_result = role == "tool" or message_type == "tool_result"
        limit = 500 if is_tool_result else 2000
        if len(content) > limit:
            content = content[:limit] + "...<truncated>"
        if is_tool_result:
            label = f"Tool ({name})" if name else "Tool"
        elif role == "user":
            label = "User"
        elif role == "assistant":
            label = "Assistant"
        else:
            label = role.capitalize() if role else "Message"
        lines.append((f"{label}: {content}", _message_time(created_at) if zone is not None else None))

    # 超预算时保留最近的几条。原来是正序累加、超了就 break，丢掉的是当条**及其后
    # 全部** —— 于是一个长回合里提取器只看得到最早的部分，跟「总结刚刚发生了什么」
    # 正好相反。（送压缩器的文本方向相反是对的：它要总结的是即将被删的最老内容。）
    kept: list[tuple[str, datetime | None]] = []
    total = 0
    for line, said_at in reversed(lines):
        if kept and total + len(line) > max_chars:
            break
        total += len(line)
        kept.append((line, said_at))
    kept.reverse()

    # 时间标记在截断之后再加：留下的第一条总带着时间。
    parts: list[str] = []
    previous: datetime | None = None
    for line, said_at in kept:
        if said_at is not None and zone is not None:
            if (
                previous is None
                or said_at.astimezone(zone).date() != previous.astimezone(zone).date()
                or said_at - previous >= _TIME_MARK_GAP
            ):
                parts.append(f"[{local_stamp(said_at, zone)}]")
            previous = said_at
        parts.append(line)
    return "\n\n".join(parts)


def _safe_int(value: Any, default: int) -> int:
    """Convert a value to int with a small fallback."""
    # Why: hook contexts can be supplied by tests or future registries. How: guard
    # integer conversion at the boundary. Purpose: keep timer callbacks best-effort
    # and avoid losing the supervisor thread to malformed context data.
    try:
        return int(value)
    except Exception:
        return default
