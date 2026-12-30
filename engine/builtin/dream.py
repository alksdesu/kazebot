"""Built-in supervisor hook handler for scheduled memory dream tasks."""
from __future__ import annotations

import json
import logging
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import config_layout
from clonoth_runtime import (
    TASK_REAP_INTERVAL_SECONDS,
    get_bool,
    get_str,
    load_runtime_config,
    task_max_running_seconds,
)
from engine.cron import cron_match
from engine.builtin.knowledge_inject import (
    MemoryBookUnreadable,
    _as_int,
    _first_report,
    _is_tool_writable,
    _load_book,
    _memory_write_lock,
    _save_book,
    _short_text,
    memory_entry_constant,
    memory_entry_enabled,
    namespace_origin,
    skill_files,
)
from engine.builtin.memory_extract import _format_transcript_for_extract
from engine import memory_subjects
from engine.memory_origin import TASK_ORIGIN_KEY
from engine.memory_expiry import (
    REVIEWED_AT,
    entry_expired,
    entry_expiry,
    expiry_field,
    memory_timezone,
    now_text,
)
from engine.memory_hit_cache import HitCacheUnreadable, hit_timestamp, read_hit_cache, warn_unreadable
from engine.memory_namespace import (
    InvalidMemoryNamespace,
    conversation_namespace,
    is_namespace_conversation_key,
    memory_book_files,
    memory_dir,
    memory_root,
    namespace_conversation_key,
    subject_namespace,
)


log = logging.getLogger(__name__)


# [AutoC 2026-05-31] Why: Dream now runs as a bounded preprocessing
# pipeline under the scheduler lock. How: keep all limits near the handler so
# session scanning, transcript formatting, and pending polling remain predictable.
# Purpose: avoid reintroducing full memory scans or large conversation tails.
_MAX_DREAM_SESSIONS = 5
_DREAM_TRANSCRIPT_MAX_CHARS = 12000
_DREAM_PENDING_TIMEOUT_MINUTES = 15
_TERMINAL_TASK_STATUSES = {"completed", "failed", "cancelled", "missing"}
# 手动触发的回执要能读完，dream 的摘要可以很长。
_NOTIFY_SUMMARY_LIMIT = 800
# [AutoC 2026-06-01] Why: the final Dream node no longer has shell
# access to update scheduler state itself. How: centralize the lock note
# beside the polling constants. Purpose: keep the generated .dream-lock
# format stable and avoid scattering literal strings across the handler.
_DREAM_LOCK_NOTE = "Dream cycle completed via automated pipeline"

# 提示词里那几条清理/提升/重激活约束的判据，代码侧预筛用同一组数字。
_PRUNE_IDLE_DAYS = 30
_PROMOTE_MIN_AGE_DAYS = 7
_PROMOTE_RECENT_HIT_DAYS = 7
_PROMOTE_MIN_CHARS = 200
_REACTIVATE_IDLE_DAYS = 20
_MAX_MAINTENANCE_PER_KIND = 20

# 时效和长期价值审查：每个 namespace 每晚送审几条、每条给模型看多长的正文、审过多久再审一遍。
# 补到期时间要用 save_memory 整条重写，正文给不全的条目只能删或不动，所以这里给得宽。
_MAX_REVIEW_PER_NAMESPACE = 20
_REVIEW_CONTENT_CHARS = 2000
_REVIEW_AGAIN_DAYS = 90
# 「目前」「尚未」这类没有明确期限的状态记忆，从记下那天算起的保质期。
_STATE_SHELF_LIFE_DAYS = 30

# 一轮 dream 要把同一批记忆本读好几遍：同一本写坏的同一版，每种用途只记一次日志。
_WARNED_BOOKS: OrderedDict[tuple[str, str], tuple[int, int, int] | None] = OrderedDict()

# 命中侧车读不了时 <hit_cache> 里放的话。块头写着「不在表内 = 从未命中」，放空表就是让模型把整个语料当成过期。
_HITS_UNKNOWN = "(这一轮读不到命中记录：每一条都不知道最后命中时间，不在这里不代表从未命中，不要按命中时间清理或合并)"


def _days_since(stamp: str, *, now: datetime) -> int | None:
    """ISO 时间戳距今多少天；空值或解析失败返回 None。"""
    text = str(stamp or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return max(0, (now - parsed).days)


# Why: the built-in loader discovers handlers from per-file metadata.
# How: declare the handler class, hook methods, and priority in one place.
# Purpose: remove central hard-coded registration while keeping this handler self-describing.
PLUGIN_META = {
    "handler_class": "DreamHandler",
    "hook_points": [
        ("on_schedule_tick", "on_tick"),
    ],
    "priority": 100,
    # Why: dream reorganizes memory entries that knowledge_inject caches.
    # How: declare the dependency so loader ensures knowledge_inject loads first.
    # Purpose: fail clearly if knowledge_inject is missing.
    "requires": ["knowledge_inject"],
}


class DreamHandler:
    """Handle scheduled dream creation through injected supervisor callbacks.

    Why: dream was a supervisor-side handler that imported SupervisorState. How:
    read workspace, session counts, and task creation from ctx callbacks instead.
    Purpose: keep the schedule gate while allowing all built-ins to live under
    engine.builtin without supervisor imports.
    """

    name = "dream"

    def __init__(self) -> None:
        # Why: duplicate suppression belongs to the dream feature. How: keep the
        # last fired minute on the handler. Purpose: remove dream-specific fields
        # from SchedulerThread while preserving behavior.
        self._last_dream_fired: str = ""
        # [AutoC 2026-06-01] Why: Dream now waits for memory_extractor
        # tasks and then for the final organizer tasks. How: store the
        # extractor entries and final dream_task_ids in handler memory only.
        # Purpose: update .dream-lock after success without reintroducing
        # execute_command access to the Dream node.
        self._dream_pending: dict[str, Any] | None = None

    def on_tick(self, ctx: dict[str, Any]) -> None:
        """Advance the scheduled Dream preprocessing state machine."""
        if str(ctx.get("schedule_type") or "").strip() != "dream":
            return

        workspace_root = ctx.get("workspace_root")
        if workspace_root is None:
            return
        workspace_root = Path(workspace_root)
        now_value = ctx.get("now")
        now = now_value if isinstance(now_value, datetime) else datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        now_key = str(ctx.get("now_key") or now.strftime("%Y-%m-%d %H:%M"))

        # [AutoC 2026-06-01] Why: pending completion can happen after the cron
        # minute has passed, and pending now covers both extractor tasks and the
        # final Dream task. How: poll the pipeline before cron checks. Purpose:
        # finish a Dream run and update .dream-lock as soon as the task is ready.
        # 手动触发跳过 enabled / cron / 同分钟去重，但仍受在飞那轮的互斥约束。
        # 不碰 _last_dream_fired：那是 cron 的去重游标，手动跑一次不该顶掉当天的自动整理。
        manual = bool(ctx.get("manual"))
        outcome = ctx.get("outcome")
        if not isinstance(outcome, dict):
            outcome = {}

        # 在飞的那轮先轮到终态再谈 enabled/cron：关掉 dream 不该把一个已经派出去的
        # 整理任务留在 pending 里。真正会造成冻结的是 organizer 没有轮询期限，
        # 见 _organizer_expired。
        if self._dream_pending is not None:
            outcome["status"] = "busy"
            self._poll_and_create_dream(ctx=ctx, workspace_root=workspace_root, now=now)
            return

        if not manual:
            runtime_cfg = load_runtime_config(workspace_root)
            if not get_bool(runtime_cfg, "memory.dream.enabled", False):
                return

            cron_expr = get_str(runtime_cfg, "memory.dream.cron", "0 3 * * *").strip()
            if not cron_expr:
                return

            if self._last_dream_fired == now_key:
                return

            if not cron_match(cron_expr, now):
                return

            self._last_dream_fired = now_key

        self._start_dream_run(
            ctx=ctx, workspace_root=workspace_root, now=now, now_key=now_key,
            notify_session_id=str(ctx.get("notify_session_id") or ""),
        )
        outcome["status"] = "started" if self._dream_pending is not None else "unavailable"

    def _start_dream_run(
        self,
        *,
        ctx: dict[str, Any],
        workspace_root: Path,
        now: datetime,
        now_key: str,
        notify_session_id: str = "",
    ) -> None:
        """Create extractor tasks and compute keyword topology for one Dream run."""
        create_task = ctx.get("create_task")
        if not callable(create_task):
            return

        session_ids = self._recent_active_session_ids(workspace_root)
        targets = self._session_memory_targets(workspace_root, session_ids)
        extractors: list[dict[str, str]] = []
        extractor_node = "system.memory_extractor"
        generation_cb = ctx.get("current_session_generation")
        current_time = now_text(memory_timezone(workspace_root), now)

        for sid in session_ids:
            conversation_key, namespace = targets.get(sid, ("", ""))
            if not namespace:
                log.debug("[scheduler] dream skipped session without conversation_key: %s", sid)
                continue
            transcript = self._session_transcript(workspace_root=workspace_root, ctx=ctx, session_id=sid)
            if not transcript.strip():
                continue
            try:
                session_generation = int(generation_cb(sid) or 1) if callable(generation_cb) else 1
            except Exception:
                session_generation = 1
            child_sid = f"child_{uuid.uuid4().hex[:12]}"
            # [AutoC 2026-05-31] Why: Dream extractor prompts need the same dynamic
            # book guidance as automatic extraction. How: pass the book list into
            # each instruction builder. Purpose: avoid stale hard-coded categories.
            # 每个会话读自己 namespace 的 book：提取器建议的 book 名要落在同一目录，
            # 否则模型会照着别的群的 book 名分类。
            instruction = self._build_extractor_instruction(
                transcript,
                book_list=self._build_book_list(workspace_root, namespace),
                current_time=current_time,
            )
            try:
                # [AutoC 2026-05-31] Why: Dream preprocessing must reuse the
                # existing memory_extractor node without changing its system
                # prompt. How: pass stricter one-shot JSON instructions through
                # the task input and isolate the run in a child session. Purpose:
                # extract signals without directly writing memory at this stage.
                task = create_task(
                    session_id=sid,
                    session_generation=max(1, session_generation),
                    kind="node",
                    node_id=extractor_node,
                    input_data={
                        "instruction": instruction,
                        "child_session_id": child_sid,
                        "_system_task": True,
                        # 提取器的 tool_access 仍 allow save_memory，只靠提示词约束它别调。
                        # 不带 conversation_key 的话那一次越权写会落进 data/memory/ 根目录，
                        # 谁都读不到还污染全局。
                        "task_context": {"conversation_key": conversation_key},
                    },
                    continuation={},
                    source_inbound_seq=None,
                    caller_task_id=None,
                )
            except Exception as exc:
                log.warning("[scheduler] dream extractor task creation failed for session=%s: %s", sid, exc)
                continue
            task_id = str(getattr(task, "task_id", "") or "").strip()
            if task_id:
                extractors.append({"task_id": task_id, "session_id": sid, "namespace": namespace})

        # [AutoC 2026-05-31] Why: restart persistence is explicitly unnecessary
        # for this workflow. How: keep only the pending ids in process memory.
        # Purpose: orphaned extractor results can be ignored and the next cron run
        # can rebuild the same inputs.
        self._dream_pending = {
            "now_key": now_key,
            "extractors": extractors,
            "session_ids": session_ids,
            "notify_session_id": notify_session_id,
        }
        log.info(
            "[scheduler] dream preprocessing started sessions=%d extractors=%d namespaces=%d time=%s",
            len(session_ids),
            len(extractors),
            len({item["namespace"] for item in extractors}),
            now.strftime("%Y-%m-%d %H:%M UTC"),
        )

    def _notify_trigger(self, ctx: dict[str, Any], pending: dict[str, Any], text: str) -> None:
        """把整理结果回报给手动触发的人。cron 那轮没有触发者，直接跳过。

        每条退出路径都要调：手动发了指令却什么都等不到，比整理失败本身更难查。
        """
        session_id = str((pending or {}).get("notify_session_id") or "").strip()
        body = str(text or "").strip()
        if not session_id or not body:
            return
        post = ctx.get("post_outbound")
        if not callable(post):
            return
        try:
            post(session_id=session_id, text=body)
        except Exception:
            log.warning("[scheduler] dream notify failed session=%s", session_id, exc_info=True)

    @staticmethod
    def _dream_summary(snapshots: dict[str, Any], task_ids: list[str]) -> str:
        """把各整理任务的 finish 正文拼成一份回执。"""
        parts: list[str] = []
        for tid in task_ids:
            snapshot = snapshots.get(tid) if isinstance(snapshots, dict) else None
            text = str((snapshot or {}).get("result_text") or "").strip()
            if text:
                parts.append(text)
        summary = "\n".join(parts)
        if len(summary) > _NOTIFY_SUMMARY_LIMIT:
            summary = summary[:_NOTIFY_SUMMARY_LIMIT] + "…（后略）"
        return summary

    def _poll_and_create_dream(
        self,
        *,
        ctx: dict[str, Any],
        workspace_root: Path,
        now: datetime,
    ) -> None:
        """Poll Dream pipeline snapshots and advance the run."""
        pending = self._dream_pending
        if pending is None:
            return

        task_snapshots = ctx.get("task_snapshots")
        if not callable(task_snapshots):
            log.warning("[scheduler] dream pipeline cannot poll tasks: missing task_snapshots callback")
            self._notify_trigger(ctx, pending, "记忆整理没能进行下去：任务状态查不到，这一轮已放弃。")
            self._dream_pending = None
            return

        dream_task_ids = [str(tid) for tid in pending.get("dream_task_ids", []) if str(tid).strip()]
        if dream_task_ids:
            # [AutoC 2026-06-01] Why: after the final Dream tasks are created,
            # extractor polling is already complete and only the organizer results
            # matter. How: branch on dream_task_ids and poll those tasks.
            # Purpose: write .dream-lock only after the actual Dream cycle has
            # completed successfully.
            self._poll_final_dream_tasks(
                ctx=ctx,
                task_snapshots=task_snapshots,
                workspace_root=workspace_root,
                now=now,
                pending=pending,
                dream_task_ids=dream_task_ids,
            )
            return

        if self._pending_expired(pending, now=now):
            log.warning("[scheduler] dream preprocessing expired from %s; dropping pending run", pending.get("now_key"))
            self._notify_trigger(ctx, pending, "记忆整理超时了（提取阶段），这一轮已放弃。")
            self._dream_pending = None
            return

        extractors = [item for item in pending.get("extractors", []) if isinstance(item, dict)]
        task_ids = [str(item.get("task_id") or "") for item in extractors]
        task_ids = [tid for tid in task_ids if tid]
        snapshots = task_snapshots(task_ids)
        if not isinstance(snapshots, dict):
            return
        if any(str(snapshots.get(tid, {}).get("status") or "") not in _TERMINAL_TASK_STATUSES for tid in task_ids):
            return

        signals_by_namespace: dict[str, list[dict[str, Any]]] = {}
        for item in extractors:
            tid = str(item.get("task_id") or "")
            namespace = str(item.get("namespace") or "")
            if not tid or not namespace:
                continue
            signals_by_namespace.setdefault(namespace, [])
            snapshot = snapshots.get(tid, {})
            if str(snapshot.get("status") or "") != "completed":
                continue
            text = str(snapshot.get("result_text") or "").strip()
            if not text:
                continue
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                log.warning("[scheduler] dream extractor result is not JSON array task=%s error=%s", tid[:8], exc)
                continue
            if not isinstance(parsed, list):
                log.warning("[scheduler] dream extractor result ignored task=%s type=%s", tid[:8], type(parsed).__name__)
                continue
            for entry in parsed:
                if isinstance(entry, dict):
                    signals_by_namespace[namespace].append(entry)

        runtime_cfg = load_runtime_config(workspace_root)
        skill_list = self._load_skill_list(workspace_root)
        created: list[str] = []
        # 整理任务 id → 它送审的条目；任务跑完才把这些条目标成审过。
        reviews: dict[str, dict[str, Any]] = {}
        for namespace, signals in sorted(signals_by_namespace.items()):
            task_id = self._create_namespace_dream_task(
                ctx=ctx,
                runtime_cfg=runtime_cfg,
                workspace_root=workspace_root,
                now=now,
                namespace=namespace,
                signals=signals,
                skill_list=skill_list,
                reviews=reviews,
            )
            if task_id:
                created.append(task_id)

        created.extend(self._create_profile_dream_tasks(
            ctx=ctx, runtime_cfg=runtime_cfg, workspace_root=workspace_root, now=now, reviews=reviews,
        ))

        if not created:
            # 没有任何 namespace 需要整理时直接收尾：过去这里无条件建任务，
            # 于是每晚都拿空 signals + 空 topology 烧一次模型调用。
            log.info("[scheduler] dream found nothing to organize; skipping final tasks")
            self._notify_trigger(ctx, pending, "扫过一遍，没有需要整理的记忆。")
            self._dream_pending = None
            return

        # [AutoC 2026-06-01] Why: clearing pending here loses the only link
        # between this scheduler run and the final Dream tasks. How: retain the
        # pending payload and add the final task ids plus creation time. Purpose:
        # a later tick can detect successful completion and write .dream-lock.
        pending["dream_task_ids"] = created
        pending["reviews"] = reviews
        pending["dream_created_at"] = now.astimezone().isoformat(timespec="seconds")
        log.info(
            "[scheduler] dream tasks created after preprocessing extractors=%d namespaces=%d tasks=%d",
            len(task_ids),
            len(signals_by_namespace),
            len(created),
        )

    def _create_profile_dream_tasks(
        self,
        *,
        ctx: dict[str, Any],
        runtime_cfg: dict[str, Any],
        workspace_root: Path,
        now: datetime,
        reviews: dict[str, dict[str, Any]],
    ) -> list[str]:
        """给每份人物档案建一个整理任务：去重，审时效和长期价值。

        档案跨会话共享、又不参与年龄淘汰，同一件事被反复记成好几条只增不减，
        长期会把注入预算吃满。这里用的是不带 create_or_update_skill 的专用节点：
        整理人物记忆不该有能力改变 bot 自己的行为。
        """
        if not get_bool(runtime_cfg, "memory.dream.organize_profiles", True):
            return []
        node_id = get_str(
            runtime_cfg, "memory.dream.profile_node_id", "system.dream_profile",
        ).strip()
        skill_list = ""
        created: list[str] = []
        for subject in sorted(memory_subjects.enrolled_subjects(workspace_root)):
            namespace = subject_namespace(subject)
            if not namespace:
                continue
            entries = self._load_memory_topology_entries(workspace_root, namespace, now=now)
            review = self._review_candidates(workspace_root, namespace, now=now)
            # 一条记忆无从谈起重复，两条起才有合并的余地；只有一条也得审它过没过时、值不值得留。
            if len(entries) < 2 and not review:
                continue
            hit_cache_json, maintenance_json = self._hit_blocks(workspace_root, namespace, entries, now=now)
            instruction = self._build_dream_instruction(
                run_id=str(uuid.uuid4()),
                now=now,
                signals=[],
                topology_json=self._build_keyword_topology_json(workspace_root, namespace, now=now),
                hit_cache_json=hit_cache_json,
                maintenance_json=maintenance_json,
                skill_list=skill_list,
                book_list=self._build_book_list(workspace_root, namespace),
                review_json=self._review_json(review),
                current_time=now_text(memory_timezone(workspace_root), now),
            )
            task_id = self._create_final_dream_task(
                ctx=ctx,
                runtime_cfg=runtime_cfg,
                now=now,
                namespace=namespace,
                instruction=f"整理 {subject} 的人物档案。subject 参数一律填 {subject}。\n\n{instruction}",
                node_id=node_id,
                subject=subject,
                origin=namespace_origin(workspace_root, namespace),
            )
            if task_id:
                created.append(task_id)
                self._remember_review(reviews, task_id, namespace, review)
        return created

    def _create_namespace_dream_task(
        self,
        *,
        ctx: dict[str, Any],
        runtime_cfg: dict[str, Any],
        workspace_root: Path,
        now: datetime,
        namespace: str,
        signals: list[dict[str, Any]],
        skill_list: str,
        reviews: dict[str, dict[str, Any]],
    ) -> str:
        """Create one final Dream task scoped to a single memory namespace."""
        entries = self._load_memory_topology_entries(workspace_root, namespace, now=now)
        if not signals and not entries:
            return ""
        review = self._review_candidates(workspace_root, namespace, now=now)
        # book 列表在建整理任务时现取：预处理期间新建的 book 也要让它看见。
        hit_cache_json, maintenance_json = self._hit_blocks(workspace_root, namespace, entries, now=now)
        instruction = self._build_dream_instruction(
            run_id=str(uuid.uuid4()),
            now=now,
            signals=signals,
            topology_json=self._build_keyword_topology_json(workspace_root, namespace, now=now),
            hit_cache_json=hit_cache_json,
            maintenance_json=maintenance_json,
            skill_list=skill_list,
            book_list=self._build_book_list(workspace_root, namespace),
            review_json=self._review_json(review),
            current_time=now_text(memory_timezone(workspace_root), now),
        )
        task_id = self._create_final_dream_task(
            ctx=ctx,
            runtime_cfg=runtime_cfg,
            now=now,
            namespace=namespace,
            instruction=instruction,
            origin=namespace_origin(workspace_root, namespace),
        )
        if task_id:
            self._remember_review(reviews, task_id, namespace, review)
        return task_id

    @staticmethod
    def _remember_review(
        reviews: dict[str, dict[str, Any]], task_id: str, namespace: str, review: list[dict[str, Any]],
    ) -> None:
        """记下这个整理任务送审的是哪几条的哪一版：任务跑完后只标这一版。"""
        if not review:
            return
        reviews[task_id] = {
            "namespace": namespace,
            "items": [
                {"file": item["file"], "id": item["id"], "updated_at": item["updated_at"]}
                for item in review
            ],
        }

    def _create_final_dream_task(
        self,
        *,
        ctx: dict[str, Any],
        runtime_cfg: dict[str, Any],
        now: datetime,
        namespace: str,
        instruction: str,
        node_id: str = "",
        subject: str = "",
        origin: str = "",
    ) -> str:
        """Create the final system.dream task and return its task id."""
        create_task = ctx.get("create_task")
        if not callable(create_task):
            return ""
        node_id = node_id or get_str(runtime_cfg, "memory.dream.node_id", "system.dream").strip()
        # conversation_key 直接点名目标 namespace：save_memory/delete_memory 只认
        # ToolContext.conversation_key 推出来的目录，写死 system:dream 的话整理动作
        # 全部落在 Dream 自己的目录里。不用真实 key，是因为真实 key 形如 qq_group:xxx，
        # 会命中 supervisor 的 QQ 非管理员硬限制，data/ 直接写不进去。
        conv_key = namespace_conversation_key(namespace)
        channel = "system"
        msg_id = f"dream:{uuid.uuid4()}"
        try:
            # [AutoC 2026-06-01] Why: the scheduler must later know which final
            # Dream task finished. How: keep using the generic create_task hook but
            # capture the returned Task object's task_id. Purpose: make lock-file
            # updates depend on actual task completion rather than task creation.
            task = create_task(
                channel=channel,
                conversation_key=conv_key,
                kind="node",
                node_id=node_id,
                input_data={
                    "instruction": instruction,
                    "context_ref": "",
                    "resume_data": {},
                    "use_context": False,
                    "_system_task": True,
                    "task_context": {
                        "conversation_key": conv_key,
                        "channel": channel,
                        "message_id": msg_id,
                        "entry_node_id": node_id,
                        "is_system_task": True,
                        "use_context": False,
                        # 会话键本身就是档案目录；这里再点一次名，记忆工具寻址不只押在会话键这一条路上。
                        **({"memory_hints": {"subjects": [subject]}} if subject else {}),
                        **({TASK_ORIGIN_KEY: origin} if origin else {}),
                    },
                },
                continuation={},
                source_inbound_seq=None,
                caller_task_id=None,
            )
            task_id = str(getattr(task, "task_id", "") or "").strip()
            if not task_id:
                log.warning("[scheduler] dream inject returned task without task_id")
                return ""
            return task_id
        except Exception as exc:
            log.warning("[scheduler] dream inject failed: %s", exc)
            return ""

    def _poll_final_dream_tasks(
        self,
        *,
        ctx: dict[str, Any],
        task_snapshots: Any,
        workspace_root: Path,
        now: datetime,
        pending: dict[str, Any],
        dream_task_ids: list[str],
    ) -> None:
        """Poll the final Dream tasks and write the lock once all of them succeed."""
        snapshots = task_snapshots(dream_task_ids)
        if not isinstance(snapshots, dict):
            return
        statuses = {tid: str(snapshots.get(tid, {}).get("status") or "").strip() for tid in dream_task_ids}
        if any(status not in _TERMINAL_TASK_STATUSES for status in statuses.values()):
            if self._organizer_expired(pending, now=now):
                log.warning(
                    "[scheduler] dream organizer stuck since %s (statuses=%s); dropping pending run",
                    pending.get("dream_created_at"),
                    ",".join(sorted(set(statuses.values()))),
                )
                self._notify_trigger(ctx, pending, "记忆整理超时了（整理阶段），这一轮已放弃。")
                self._dream_pending = None
            return

        # 按任务分开标：一个档案的整理失败了，不该连累别的档案这一轮审过的条目明晚再审一遍。
        self._mark_reviewed(workspace_root=workspace_root, now=now, pending=pending, statuses=statuses)
        failed = [tid for tid, status in statuses.items() if status != "completed"]
        if not failed:
            # 写锁失败也要照常清 pending：锁文件全仓没有任何读取方，丢一次远比把
            # dream 冻结到下次 supervisor 重启轻。
            self._write_dream_lock(workspace_root=workspace_root, completed_at=now)
            log.info(
                "[scheduler] dream tasks completed; lock updated tasks=%d created_at=%s",
                len(dream_task_ids),
                pending.get("dream_created_at"),
            )
            summary = self._dream_summary(snapshots, dream_task_ids)
            self._notify_trigger(
                ctx, pending,
                f"记忆整理完成。\n{summary}" if summary else "记忆整理完成。",
            )
        else:
            # [AutoC 2026-06-01] Why: failed, cancelled, or missing final Dream
            # tasks must not mark the cycle as successful. How: clear the pending
            # run without writing .dream-lock. Purpose: allow a future cron fire to
            # retry while preserving the lock as the last known successful run.
            log.warning(
                "[scheduler] dream ended without lock update failed=%d/%d statuses=%s",
                len(failed),
                len(dream_task_ids),
                ",".join(sorted({statuses[tid] for tid in failed})),
            )
            self._notify_trigger(
                ctx, pending,
                f"记忆整理没能完成：{len(dream_task_ids)} 个整理任务里有 {len(failed)} 个失败。",
            )
        self._dream_pending = None

    def _mark_reviewed(
        self,
        *,
        workspace_root: Path,
        now: datetime,
        pending: dict[str, Any],
        statuses: dict[str, str],
    ) -> None:
        """跑完了的整理任务，把它送审的条目标成审过；失败、取消的不标，下一晚重审。"""
        reviews = pending.get("reviews")
        if not isinstance(reviews, dict):
            return
        for task_id, batch in reviews.items():
            if statuses.get(task_id) == "completed" and isinstance(batch, dict):
                self._mark_batch_reviewed(workspace_root, batch, now=now)

    def _mark_batch_reviewed(self, workspace_root: Path, batch: dict[str, Any], *, now: datetime) -> None:
        """只标还是送审那一版的条目：这一轮里被改写过的（updated_at 变了）明晚接着审。"""
        namespace = str(batch.get("namespace") or "")
        mem_dir = self._namespace_dir(workspace_root, namespace)
        if mem_dir is None:
            return
        versions: dict[str, dict[str, str]] = {}
        for item in batch.get("items") or []:
            name = str(item.get("file") or "")
            # 文件名是送审时从目录里列出来的；再核一遍只是一个文件名，不让它指到目录外面。
            if name and Path(name).name == name:
                versions.setdefault(name, {})[str(item.get("id") or "")] = str(item.get("updated_at") or "")
        zone = memory_timezone(workspace_root)
        stamp = now.astimezone(timezone.utc).isoformat()
        marked = 0
        try:
            # 和记忆工具同一把锁：读完到写回之间插进来的那次保存，会被这次整本写回盖掉。
            with _memory_write_lock(workspace_root):
                for name, wanted in versions.items():
                    path = mem_dir / name
                    if not path.is_file():
                        continue
                    data = self._read_book(path, "review marks")
                    if data is None:
                        continue
                    changed = False
                    for entry in data["entries"]:
                        if not isinstance(entry, dict):
                            continue
                        eid = str(entry.get("id") or "").strip()
                        if eid not in wanted or str(entry.get("updated_at") or "") != wanted[eid]:
                            continue
                        if entry_expiry(entry, zone) is not None:
                            continue
                        entry[REVIEWED_AT] = stamp
                        changed = True
                        marked += 1
                    if changed:
                        _save_book(path, data)
        except (OSError, TimeoutError) as exc:
            log.warning("[scheduler] dream could not mark reviewed memories in %s: %s", namespace or "(root)", exc)
            return
        if marked:
            log.info("[scheduler] dream marked %d memories reviewed in %s", marked, namespace or "(root)")

    def _write_dream_lock(self, *, workspace_root: Path, completed_at: datetime) -> bool:
        """Write data/memory/.dream-lock for a successful Dream cycle."""
        try:
            # [AutoC 2026-06-01] Why: the final Dream prompt cannot use
            # execute_command, but existing scheduling state expects this lock file.
            # How: write a small JSON document from the supervisor hook after the
            # final task reaches completed. Purpose: keep Dream completion durable
            # without giving the Dream node shell access.
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=timezone.utc)
            mem_dir = memory_root(workspace_root)
            mem_dir.mkdir(parents=True, exist_ok=True)
            payload = {
                "last_run": completed_at.astimezone().isoformat(timespec="seconds"),
                "note": _DREAM_LOCK_NOTE,
            }
            (mem_dir / ".dream-lock").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            return True
        except Exception as exc:
            log.warning("[scheduler] dream lock update failed: %s", exc)
            return False

    def _recent_active_session_ids(self, workspace_root: Path) -> list[str]:
        """Return up to five recent user-facing sessions by updated activity."""
        conversations_dir = workspace_root / "data" / "conversations"
        if not conversations_dir.exists():
            return []

        allowed_sessions = self._active_session_ids_from_registry(workspace_root)
        registry_updates = self._active_session_updates_from_registry(workspace_root)
        ranked: list[tuple[float, str]] = []
        for path in conversations_dir.glob("*.jsonl"):
            sid = path.stem.strip()
            if not sid or sid.startswith("child_") or sid.startswith("branch_"):
                continue
            if allowed_sessions is not None and sid not in allowed_sessions:
                continue
            try:
                file_mtime = path.stat().st_mtime
            except OSError:
                continue
            # [AutoC 2026-05-31] Why: the Dream design asks for active sessions
            # ordered by updated_at, but older sessions.json rows may only have a
            # created_at field. How: prefer explicit updated_at/last_active_at
            # values when present, and fall back to the conversation JSONL mtime.
            # Purpose: honor newer registry metadata without losing compatibility
            # with existing deployments.
            rank_time = registry_updates.get(sid, file_mtime) if registry_updates is not None else file_mtime
            ranked.append((rank_time, sid))

        ranked.sort(key=lambda item: item[0], reverse=True)
        return [sid for _mtime, sid in ranked[:_MAX_DREAM_SESSIONS]]

    def _load_session_registry(self, workspace_root: Path) -> dict[str, dict[str, Any]] | None:
        """Read sessions.json rows keyed by session id, or None when unavailable."""
        path = workspace_root / "data" / "sessions.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        rows: dict[str, dict[str, Any]] = {}
        for sid, entry in data.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("reset") or entry.get("is_child"):
                continue
            rows[str(entry.get("session_id") or sid)] = entry
        return rows

    def _active_session_ids_from_registry(self, workspace_root: Path) -> set[str] | None:
        """Read sessions.json and return active non-child session ids when available."""
        rows = self._load_session_registry(workspace_root)
        if rows is None:
            return None

        active: set[str] = set()
        for sid, entry in rows.items():
            conv_key = str(entry.get("conversation_key") or "")
            channel = str(entry.get("channel") or "")
            # 只整理真人会话。Dream 自己的整理任务拿 namespace_conversation_key 点名目标目录当会话键，
            # 不排掉的话下一轮会把上一轮的整理记录当成活跃会话再提取一次。
            if conv_key.startswith("system:") or channel == "internal":
                continue
            if is_namespace_conversation_key(conv_key):
                continue
            active.add(sid)
        return active

    def _active_session_updates_from_registry(self, workspace_root: Path) -> dict[str, float] | None:
        """Read explicit activity timestamps from sessions.json when available."""
        rows = self._load_session_registry(workspace_root)
        if rows is None:
            return None

        updates: dict[str, float] = {}
        for sid, entry in rows.items():
            raw_updated = str(entry.get("updated_at") or entry.get("last_active_at") or "").strip()
            if not raw_updated:
                continue
            try:
                updated_at = datetime.fromisoformat(raw_updated)
            except Exception:
                continue
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            updates[sid] = updated_at.timestamp()
        return updates

    def _session_memory_targets(self, workspace_root: Path, session_ids: list[str]) -> dict[str, tuple[str, str]]:
        """Map session ids to their (conversation_key, memory namespace) pair."""
        rows = self._load_session_registry(workspace_root) or {}
        targets: dict[str, tuple[str, str]] = {}
        for sid in session_ids:
            conv_key = str((rows.get(sid) or {}).get("conversation_key") or "").strip()
            namespace = conversation_namespace(conv_key)
            if namespace:
                targets[sid] = (conv_key, namespace)
        return targets

    def _session_transcript(self, *, workspace_root: Path, ctx: dict[str, Any], session_id: str) -> str:
        """Format one session transcript with the memory extractor formatter."""
        # 这里整理的多是前一天的对话：说话时间得标在记录里，不然「明天」会按整理那一刻去换算。
        zone = memory_timezone(workspace_root)
        try:
            messages = self._load_recent_conversation_messages(workspace_root=workspace_root, session_id=session_id)
            transcript = _format_transcript_for_extract(messages, max_chars=_DREAM_TRANSCRIPT_MAX_CHARS, zone=zone)
            if transcript.strip():
                return transcript
        except Exception as exc:
            log.debug("[scheduler] dream conversation tail read failed session=%s error=%s", session_id, exc)

        session_messages = ctx.get("session_messages")
        if not callable(session_messages):
            return ""
        try:
            messages = session_messages(session_id, 200)
        except Exception:
            return ""
        return _format_transcript_for_extract(messages, max_chars=_DREAM_TRANSCRIPT_MAX_CHARS, zone=zone)

    def _load_recent_conversation_messages(self, *, workspace_root: Path, session_id: str) -> list[dict[str, Any]]:
        """Read a bounded recent JSONL window for one conversation session."""
        path = workspace_root / "data" / "conversations" / f"{session_id}.jsonl"
        if not path.exists():
            return []
        # [AutoC 2026-05-31] Why: Dream preprocessing runs while the scheduler
        # holds the supervisor lock, so loading an entire large ConversationStore
        # file would increase lock hold time. How: read only a bounded tail chunk,
        # parse valid JSONL rows, then keep the most recent rows that fit the
        # transcript budget. Purpose: provide the extractor useful recent context
        # without reviving the old full-tail scan behavior.
        max_bytes = max(_DREAM_TRANSCRIPT_MAX_CHARS * 8, 65536)
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            start = max(0, size - max_bytes)
            handle.seek(start)
            raw = handle.read().decode("utf-8", errors="ignore")
        if start > 0 and "\n" in raw:
            raw = raw.split("\n", 1)[1]

        parsed: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except Exception:
                continue
            if isinstance(item, dict):
                parsed.append(item)

        recent_reversed: list[dict[str, Any]] = []
        total = 0
        for item in reversed(parsed):
            role = str(item.get("role") or "")
            if role == "system":
                continue
            content = item.get("content", "")
            if isinstance(content, list):
                content_len = sum(len(str(part.get("text") or "")) for part in content if isinstance(part, dict))
            else:
                content_len = len(str(content or ""))
            total += content_len + len(role) + 16
            if recent_reversed and total > _DREAM_TRANSCRIPT_MAX_CHARS:
                break
            recent_reversed.append(item)
        return list(reversed(recent_reversed))

    def _build_extractor_instruction(self, transcript: str, book_list: str = "", current_time: str = "") -> str:
        """Build the one-shot instruction that turns memory_extractor into a signal emitter."""
        # book 列表每次现取：提取器建议的 book 名要落在已有的 book 里，又不拦着它开新的。
        return f"""本次调用来自 Dream 预处理流水线。
当前时间：{current_time}
以下是当前 memory book 列表：
<book_list>
{book_list}
</book_list>
保存时优先使用已有 book，也可以创建新 book。

禁止调用 save_memory、delete_memory、list_memories。
只分析下方 transcript，按节点提示词里的标准挑：以后用不上的不要列出来。
最终必须调用 finish，finish 的 text 必须是纯 JSON 数组：
[{{"id": "...", "book": "...", "content": "...", "keywords": ["..."], "expires_at": "YYYY-MM-DD"}}]
expires_at 只给有期限的条目，长期有效的不写这个键。
无可保存信息时返回 []。

--- 以下是对话记录 ---
{transcript}"""

    def _build_book_list(self, workspace_root: Path, namespace: str) -> str:
        """Return current memory book names with entry counts for one namespace."""
        # 记忆按会话落在 data/memory/conv_<hash>/ 下，扫顶层拿不到任何 book；
        # 空 namespace 只会命中未隔离的历史 book。
        # 带条目数：提示词让模型「合并条目数 ≤ 5 的碎片 book」，只给名字它只能靠猜，
        # 或者去全量 list_memories —— 那正是约束 1 禁止的。
        # 读不了的本照样列出来、标明读不了：写成 (0) 模型会把它当碎片 book 去合并。
        mem_dir = self._namespace_dir(workspace_root, namespace)
        if mem_dir is None or not mem_dir.exists():
            return "(no books found)"
        books: list[str] = []
        for path in memory_book_files(mem_dir):
            data = self._read_book(path, "book list")
            books.append(f"{path.stem}(读不了，别往里存)" if data is None else f"{path.stem}({len(data['entries'])})")
        return ", ".join(books) if books else "(no books found)"

    @staticmethod
    def _read_book(path: Path, purpose: str) -> dict[str, Any] | None:
        """读一本记忆，读不了时是 None。日志只有位置和问题，同一版每种用途只记一次：出错那一行是用户的原话。"""
        stamp = config_layout.file_stamp(path)
        try:
            return _load_book(path)
        except MemoryBookUnreadable as exc:
            if _first_report(_WARNED_BOOKS, (purpose, str(path)), stamp):
                log.warning("[scheduler] dream %s: memory book %s is unreadable: %s", purpose, path.name, exc.reason)
            return None

    def _build_keyword_topology_json(
        self, workspace_root: Path, namespace: str, *, now: datetime | None = None,
    ) -> str:
        """Build Jaccard keyword clusters from one namespace's memory books."""
        entries = self._load_memory_topology_entries(workspace_root, namespace, now=now)
        clusterable = [entry for entry in entries if entry["keyword_set"]]
        parent = list(range(len(clusterable)))

        def find(index: int) -> int:
            while parent[index] != index:
                parent[index] = parent[parent[index]]
                index = parent[index]
            return index

        def union(left: int, right: int) -> None:
            root_left = find(left)
            root_right = find(right)
            if root_left != root_right:
                parent[root_right] = root_left

        keyword_index: dict[str, list[int]] = {}
        for idx, entry in enumerate(clusterable):
            for keyword in entry["keyword_set"]:
                keyword_index.setdefault(keyword, []).append(idx)

        seen_pairs: set[tuple[int, int]] = set()
        for bucket in keyword_index.values():
            for pos, left in enumerate(bucket):
                left_keywords = clusterable[left]["keyword_set"]
                for right in bucket[pos + 1:]:
                    pair = (left, right) if left < right else (right, left)
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    right_keywords = clusterable[right]["keyword_set"]
                    intersection = len(left_keywords & right_keywords)
                    union_size = len(left_keywords | right_keywords)
                    if union_size and intersection / union_size > 0.5:
                        union(left, right)

        grouped: dict[int, list[dict[str, Any]]] = {}
        for idx, entry in enumerate(clusterable):
            grouped.setdefault(find(idx), []).append(entry)

        clusters: list[dict[str, Any]] = []
        for members in grouped.values():
            if len(members) < 2:
                continue
            member_keys = sorted(f"{m['book']}:{m['id']}" for m in members)
            cluster_id = f"cluster_{uuid.uuid5(uuid.NAMESPACE_URL, '|'.join(member_keys)).hex[:12]}"
            clusters.append(
                {
                    "cluster_id": cluster_id,
                    "entries": [
                        {
                            "book": m["book"],
                            "id": m["id"],
                            "content_preview": m["content_preview"],
                            "content_chars": m["content_chars"],
                            "keywords": m["keywords"],
                            "constant": m["constant"],
                            "source": m["source"],
                            "created_at": m["created_at"],
                            "priority": m["priority"],
                            "expires_at": m["expires_at"],
                        }
                        for m in sorted(members, key=lambda item: (item["book"], item["id"]))
                    ],
                    "suggested_action": "merge_candidates",
                }
            )
        clusters.sort(key=lambda cluster: len(cluster.get("entries", [])), reverse=True)
        payload = {
            "clusters": clusters,
            "total_entries": len(entries),
            "total_clusters": len(clusters),
        }
        return json.dumps(payload, ensure_ascii=False)

    @staticmethod
    def _namespace_dir(workspace_root: Path, namespace: str) -> Path | None:
        """namespace 的目录；用不了（比如被链到 data/memory 外面）时记一笔，这一轮当它没有记忆。"""
        try:
            return memory_dir(workspace_root, namespace)
        except InvalidMemoryNamespace as exc:
            log.warning("[scheduler] dream skipped memory namespace %s: %s", namespace, exc)
            return None

    def _load_memory_topology_entries(
        self, workspace_root: Path, namespace: str, *, now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Read minimal memory fields required for topology clustering.

        已经到期、只等清理删掉的条目不算：拿它去合并，会把作废的内容并进还有效的那条。
        """
        mem_dir = self._namespace_dir(workspace_root, namespace)
        if mem_dir is None or not mem_dir.is_dir():
            return []

        zone = memory_timezone(workspace_root)
        moment = now or datetime.now(timezone.utc)
        result: list[dict[str, Any]] = []
        for yaml_path in memory_book_files(mem_dir):
            data = self._read_book(yaml_path, "topology")
            if data is None:
                continue
            book = str(data.get("book") or yaml_path.stem).strip() or yaml_path.stem
            for entry in data["entries"]:
                if not isinstance(entry, dict):
                    continue
                eid = str(entry.get("id") or "").strip()
                if not eid or entry_expired(entry, zone, moment):
                    continue
                raw_keywords = entry.get("keywords")
                if isinstance(raw_keywords, list):
                    keywords = [str(keyword).strip() for keyword in raw_keywords if str(keyword).strip()]
                elif isinstance(raw_keywords, str) and raw_keywords.strip():
                    keywords = [raw_keywords.strip()]
                else:
                    keywords = []
                content = str(entry.get("content") or "").strip()
                # [AutoC 2026-05-31] Why: the final Dream node must not scan full
                # memory files, but it still needs enough metadata to avoid
                # deleting protected entries. How: expose a small preview plus the
                # source/constant protection fields, not the full Task or raw YAML.
                # Purpose: make topology cleanup precise and safe.
                result.append(
                    {
                        "book": book,
                        "id": eid,
                        "content_preview": content[:50],
                        "content_chars": len(content),
                        "keywords": keywords,
                        "keyword_set": set(keywords),
                        "constant": memory_entry_constant(entry),
                        "source": str(entry.get("source") or ""),
                        # 提示词按 created_at 判 30 天过期、7 天提升，按 priority 挑重激活候选，
                        # 按 content 长度判该不该提升成 skill —— 不发这几个字段，那几条约束就只能靠猜。
                        "created_at": str(entry.get("created_at") or ""),
                        # 和注入同一套读法：写成 high、.inf 的不能让整轮整理崩掉。
                        "priority": _as_int(entry.get("priority"), 0),
                        # 合并时要把到期时间带到留下的那条上，否则有期限的事会变成长期记忆。
                        "expires_at": expiry_field(entry, zone),
                    }
                )
        return result

    def _pending_expired(self, pending: dict[str, Any], *, now: datetime) -> bool:
        """Return whether a pending Dream run has exceeded its polling window."""
        raw_key = str(pending.get("now_key") or "").strip()
        try:
            started = datetime.strptime(raw_key, "%Y-%m-%d %H:%M").replace(tzinfo=now.tzinfo or timezone.utc)
        except Exception:
            return False
        return now - started > timedelta(minutes=_DREAM_PENDING_TIMEOUT_MINUTES)

    def _organizer_expired(self, pending: dict[str, Any], *, now: datetime) -> bool:
        """Return whether the organizer phase has outlived its polling window.

        15 分钟那道超时只覆盖提取阶段。整理任务一旦进入 pending，轮询就再没有任何
        期限：只要状态不落在终态集合里（suspended 也不在）就直接 return，而
        `_dream_pending` 只在内存里 —— 唯一的恢复方式是重启 supervisor。
        """
        raw = str(pending.get("dream_created_at") or "").strip()
        if not raw:
            return False
        try:
            # 这里写的是带时区偏移的 isoformat，不能照抄 _pending_expired 的 strptime
            # ——那会抛异常并被外层吞掉，等于永不超时。
            started = datetime.fromisoformat(raw)
        except Exception:
            return False
        if started.tzinfo is None:
            started = started.replace(tzinfo=now.tzinfo or timezone.utc)
        # 跑过硬上限的任务，supervisor 最迟一个回收周期内就会判失败；这里再多等一个周期
        # 给轮询和锁竞争，免得抢先放手、把一个还在跑的整理任务判成卡死。
        deadline_sec = task_max_running_seconds() + 2 * TASK_REAP_INTERVAL_SECONDS
        return now - started > timedelta(seconds=deadline_sec)

    def _maintenance_candidates(
        self,
        entries: list[dict[str, Any]],
        hits: dict[str, str] | None,
        *,
        now: datetime,
    ) -> dict[str, list[dict[str, Any]]]:
        """按提示词里的清理/提升/重激活约束预筛候选条目。

        topology 只输出 ≥2 成员的重复簇，一条孤立的过期记忆压根不会出现在里面 ——
        「30 天未命中就清理」「7 天以上且仍被命中就提升成 skill」这几条约束因此常年
        没有操作对象。判龄和命中间隔是纯算术，在代码里筛完只把少量候选交给模型判断。

        hits 是 None（命中侧车读不了）时三类都不给：都按命中间隔挑，当成「全没命中」会把整个语料送进 prune。
        """
        if hits is None:
            return {"prune": [], "promote": [], "reactivate": []}
        prune: list[dict[str, Any]] = []
        promote: list[dict[str, Any]] = []
        reactivate: list[dict[str, Any]] = []

        for entry in entries:
            if entry.get("constant"):
                continue
            stamp = str(hits.get(str(entry.get("id") or "")) or "")
            idle_days = _days_since(stamp, now=now)
            age_days = _days_since(str(entry.get("created_at") or ""), now=now)
            item = {
                "book": entry.get("book", ""),
                "id": entry.get("id", ""),
                "content_preview": entry.get("content_preview", ""),
                "content_chars": entry.get("content_chars", 0),
                "priority": entry.get("priority", 0),
                "created_at": entry.get("created_at", ""),
                "last_hit_at": stamp or "(never)",
                "age_days": age_days,
                "idle_days": idle_days,
            }
            is_auto = str(entry.get("source") or "") == "auto"
            # 从未命中的条目 idle_days 是 None，按「最老」处理：它们才是最该清理的，
            # 而 hit_cache 里根本没有它们的键，模型无从判断。
            stale = idle_days is None or idle_days >= _PRUNE_IDLE_DAYS
            old_enough = age_days is not None and age_days >= _PRUNE_IDLE_DAYS
            if is_auto and stale and old_enough:
                prune.append(item)
            elif (
                is_auto
                and age_days is not None and age_days >= _PROMOTE_MIN_AGE_DAYS
                and idle_days is not None and idle_days <= _PROMOTE_RECENT_HIT_DAYS
                and int(entry.get("content_chars") or 0) > _PROMOTE_MIN_CHARS
            ):
                promote.append(item)
            elif (
                int(entry.get("priority") or 0) > 0
                and idle_days is not None
                and _REACTIVATE_IDLE_DAYS <= idle_days < _PRUNE_IDLE_DAYS
            ):
                reactivate.append(item)

        def _top(items: list[dict[str, Any]], *, key: str, reverse: bool) -> list[dict[str, Any]]:
            ordered = sorted(items, key=lambda i: (i.get(key) is None, i.get(key) or 0), reverse=reverse)
            return ordered[:_MAX_MAINTENANCE_PER_KIND]

        return {
            "prune": _top(prune, key="idle_days", reverse=True),
            "promote": _top(promote, key="content_chars", reverse=True),
            "reactivate": _top(reactivate, key="idle_days", reverse=True),
        }

    def _hit_stamps(self, workspace_root: Path, namespace: str, entry_ids: set[str]) -> dict[str, str] | None:
        """entry_id → 最后命中时间。命中侧车读不了时是 None：不知道，不是「都没命中」。

        命中查找必须走 hit_timestamp：升级前的记录是不带 namespace 的扁平 key，只认新 key
        会让全部历史命中一夜之间变成「从未命中」，整个语料一次性进 Prune 候选。
        """
        if not entry_ids:
            return {}
        try:
            data = read_hit_cache(workspace_root)
        except HitCacheUnreadable as exc:
            warn_unreadable(exc, "dream proposes no pruning, promotion or reactivation until it is fixed")
            return None
        stamps: dict[str, str] = {}
        for eid in entry_ids:
            stamp = hit_timestamp(data, namespace, eid)
            if stamp:
                stamps[str(eid)] = stamp
        return stamps

    def _hit_blocks(
        self, workspace_root: Path, namespace: str, entries: list[dict[str, Any]], *, now: datetime,
    ) -> tuple[str, str]:
        """(<hit_cache> 块, <maintenance_candidates> 块)。侧车只读一次，两块按的是同一份命中记录。"""
        # 每个 Dream 任务只能操作自己那个 namespace，传全量会让模型引用它删不掉的 id。
        hits = self._hit_stamps(workspace_root, namespace, {entry["id"] for entry in entries})
        return (
            self._hit_cache_json(hits, now=now),
            json.dumps(self._maintenance_candidates(entries, hits, now=now), ensure_ascii=False),
        )

    def _hit_cache_json(self, stamps: dict[str, str] | None, *, now: datetime | None = None) -> str:
        """近 60 天的命中时间压成一段 JSON 交给整理任务判断过期；命中记录读不了时换成一句说明。

        只留 60 天内的，instruction 才不会随语料无限变长。
        """
        if stamps is None:
            return _HITS_UNKNOWN
        if not stamps:
            return "{}"
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=60)
        filtered: dict[str, str] = {}
        for eid, stamp in stamps.items():
            try:
                ts = datetime.fromisoformat(stamp)
            except Exception:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts >= cutoff:
                filtered[eid] = stamp
        return json.dumps(filtered, ensure_ascii=False)

    def _review_candidates(self, workspace_root: Path, namespace: str, *, now: datetime) -> list[dict[str, Any]]:
        """该审时效和长期价值的自动记忆：这一版没审过的先审、记得早的先审，再轮到审过很久的。

        常驻的、手写的、停用的、已经写了到期时间的不审：前两样只有人能删，停用的不注入，
        写了到期时间的到点自然会删。到期时间写得读不懂的照样送审，模型可以替它补一个能读的。
        """
        mem_dir = self._namespace_dir(workspace_root, namespace)
        if mem_dir is None or not mem_dir.is_dir():
            return []
        zone = memory_timezone(workspace_root)
        found: list[dict[str, Any]] = []
        for path in memory_book_files(mem_dir):
            data = self._read_book(path, "review")
            if data is None:
                continue
            book = str(data.get("book") or path.stem).strip() or path.stem
            for entry in data["entries"]:
                if not isinstance(entry, dict):
                    continue
                eid = str(entry.get("id") or "").strip()
                if (
                    not eid
                    or not _is_tool_writable(entry)
                    or memory_entry_constant(entry)
                    or not memory_entry_enabled(entry)
                    or entry_expiry(entry, zone) is not None
                ):
                    continue
                reviewed_days = _days_since(str(entry.get(REVIEWED_AT) or ""), now=now)
                if reviewed_days is not None and reviewed_days < _REVIEW_AGAIN_DAYS:
                    continue
                content = str(entry.get("content") or "").strip()
                created_at = str(entry.get("created_at") or "")
                found.append({
                    "file": path.name,
                    "book": book,
                    "id": eid,
                    "content": content[:_REVIEW_CONTENT_CHARS],
                    "content_chars": len(content),
                    "created_at": created_at,
                    "age_days": _days_since(created_at, now=now),
                    "updated_at": str(entry.get("updated_at") or ""),
                    "reviewed_days": reviewed_days,
                })

        def _order(item: dict[str, Any]) -> tuple[int, float]:
            if item["reviewed_days"] is None:
                age = item["age_days"]
                return 0, -(float("inf") if age is None else age)
            return 1, -item["reviewed_days"]

        found.sort(key=_order)
        return found[:_MAX_REVIEW_PER_NAMESPACE]

    @staticmethod
    def _review_json(review: list[dict[str, Any]]) -> str:
        """送给模型的那几个字段；文件名、版本号只给系统事后打标记用。"""
        rows: list[dict[str, Any]] = []
        for item in review:
            row = {
                "book": item["book"],
                "id": item["id"],
                "content": item["content"],
                "created_at": item["created_at"],
                "age_days": item["age_days"],
            }
            if item["content_chars"] > len(item["content"]):
                row["truncated"] = True
            rows.append(row)
        return json.dumps(rows, ensure_ascii=False)

    def _load_skill_list(self, workspace_root: Path) -> str:
        """现有 skill 的目录名和描述：Promote 阶段拿它判断有没有同主题的 skill，免得重复建。

        frontmatter 写坏的照样按目录名列出来，标明读不了：漏掉它，模型会再建一个同主题的。
        """
        if not config_layout.skills_dir(workspace_root).is_dir():
            return "(no skills directory)"
        lines: list[str] = []
        for skill in skill_files(workspace_root):
            if skill.problem:
                lines.append(f"- {skill.directory}: (读不了：{skill.problem})")
                continue
            description = " ".join(str(skill.meta.get("description") or "").split())
            lines.append(f"- {skill.directory}: {_short_text(description)}")
        return "\n".join(lines) if lines else "(no skills found)"

    def _build_dream_instruction(
        self,
        *,
        run_id: str,
        now: datetime,
        signals: list[dict[str, Any]],
        topology_json: str,
        hit_cache_json: str = "{}",
        maintenance_json: str = "{}",
        skill_list: str = "",
        book_list: str = "",
        review_json: str = "[]",
        current_time: str = "",
    ) -> str:
        """Assemble the final Dream task instruction from preprocessed data."""
        signals_json = json.dumps(signals, ensure_ascii=False, indent=2)
        # 结构抽象、关联链强化、重激活每次都写进约束：整理时别把反复发生的事收成一条具体记录，也别过早清掉有用的规则。
        return f"""[auto_dream]
run_id: {run_id}
time: {now.strftime('%Y-%m-%d %H:%M UTC')}
当前时间：{current_time or now.strftime('%Y-%m-%d %H:%M UTC')}

以下是从最近活跃 session 中提取的新信号：
<extracted_signals>
{signals_json}
</extracted_signals>

以下是现有记忆的关键词拓扑聚类分析：
<keyword_topology>
{topology_json}
</keyword_topology>

以下是记忆关键词命中时间记录（entry_id → 最后命中时间 ISO；不在表内 = 从未命中）：
<hit_cache>
{hit_cache_json}
</hit_cache>

以下是已按判龄和命中间隔预筛出的维护候选（idle_days / age_days 已算好，last_hit_at
为 (never) 表示从未命中）：
<maintenance_candidates>
{maintenance_json}
</maintenance_candidates>

以下是现有 skill 列表：
<skill_list>
{skill_list}
</skill_list>

以下是当前 memory book 列表：
<book_list>
{book_list}
</book_list>

以下是要审时效和长期价值的记忆（给的是完整正文，truncated 为 true 的除外；age_days 是记下至今的天数）：
<review_candidates>
{review_json}
</review_candidates>

约束：
1. 不要调用 list_memories 全量扫描。
2. 不要读取对话文件（tail/cat/read_file）。
3. 只基于上面的 signals、topology、hit_cache、maintenance_candidates、review_candidates 和 skill_list 做操作。
4. 对 signals 中的新信息：判断是否值得保存，调用 save_memory；信号带 expires_at 的原样传给 save_memory。
5. 对 topology 中的重复簇：判断是否需要合并/删除/更新，调用 save_memory/delete_memory；被合并的条目有 expires_at 的，留下的那条也带上。
6. 过期清理（Prune）：从 maintenance_candidates.prune 里逐条审查，确认无保留价值的用 delete_memory 清理。
7. 提升（Promote）：对 maintenance_candidates.promote 中的条目，检查 skill_list 是否已有同主题 skill，如有则合并，如无则用 create_or_update_skill 提升为 skill，之后 delete_memory 删除原条目。单次最多提升 3 条。
8. 单轮最多操作 20 条（含 save/delete/create_or_update_skill），第 15 条审查里的删除和补到期时间不算在内：送审的每一条都要处理完。
9. constant=true 的记忆和 source 不是 auto 的手工记忆，保持保护不删。
10. 完成后用 finish 报告操作摘要。
11. Book 整理：检查 <book_list> 中条目数 ≤ 5 的碎片 book，将其条目用 save_memory 迁移到语义最近的大 book，然后 delete_memory 删除原条目。
12. 结构抽象（Pattern Extraction）：合并重复簇（约束5）时，不要只保留最完整的一条——如果簇内多条记忆描述的是同一类事件的不同实例（如 5 条都是「在生产环境直接改代码出事」的记录），应从中归纳出一条更抽象的规则（如「所有代码修改必须先在 original 做」），而非简单保留其中一条。
13. 关联链强化（Association Discovery）：处理 topology 簇时，交叉比对 <hit_cache>。如果簇内多条记忆的最后命中时间彼此相差在 48h 内，说明它们在实际使用中经常一起被需要。用 save_memory 给它们互相补充 keywords，使它们更容易一起被激活。
14. 重激活（Reactivation）：对 maintenance_candidates.reactivate 中的条目，审查其 keywords 是否过窄导致命中率低。如果内容仍有价值，用 save_memory 拆分或优化 keywords 使其更容易被触发，而非坐等过期删除。
15. 时效和价值审查（Review）：review_candidates 里的每一条按当前时间逐条判断：
   - 说的事已经过去，或者状态多半已经变了 → delete_memory；
   - 仍然成立但有期限（计划、活动、临时状态）→ save_memory 用原 id 重写，补上 expires_at（YYYY-MM-DD，事情结束的第二天），内容里「明天」「下周」这类说法换成具体日期；
   - 「目前」「尚未」「还没」这类没写明期限的状态 → 补 expires_at，从 created_at 起算 {_STATE_SHELF_LIFE_DAYS} 天；已经超过的直接删；
   - 没有长期价值的 → delete_memory：一次性的调研话题、随口问过的东西、新闻资讯和别处查得到的公开信息、bot 自己给出的解释，以及只对当时那段对话有用的内容；
   - 身份、长期偏好、规矩、决定这类以后还用得上的 → 不动；拿不准的也不动。
   truncated 为 true 的正文没给全，不要用 save_memory 重写它，只能删或不动。
   审完的条目由系统记下，内容不改就有一段时间不会再送来。"""
