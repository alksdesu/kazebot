"""插进正在跑的任务里的补充：按到的顺序排着，engine 取走哪几条就删哪几条；任务结束时还没取走的另起一轮接着办。"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Sequence

from engine.output_guide import OUTPUT_GUIDE_KEY

from .types import PreemptNote, Task

if TYPE_CHECKING:
    from .state import SupervisorState

log = logging.getLogger(__name__)

# 引用的是被打断那条消息，另起的这一轮不是在回它
_DROPPED_ROUTE_HINTS = frozenset({"reply_message_id"})


def add_locked(task: Task, note: PreemptNote) -> None:
    task.preempt_revision += 1
    note.revision = task.preempt_revision
    task.preempt_queue.append(note)


def merged(notes: Sequence[PreemptNote]) -> dict[str, Any]:
    """几条补充并成 engine 一次注入的样子。涉及的人取并集，输出说明以最后带来的那份为准。"""
    payload: dict[str, Any] = {
        "message": "\n\n".join(note.message for note in notes if note.message),
        "attachments": [attachment for note in notes for attachment in note.attachments],
    }
    hints = [note.memory_hints for note in notes if note.memory_hints is not None]
    if hints:
        payload["memory_hints"] = {
            "subjects": list(dict.fromkeys(subject for hint in hints for subject in hint.get("subjects") or [])),
        }
    guides = [note.output_guide for note in notes if note.output_guide is not None]
    if guides:
        payload[OUTPUT_GUIDE_KEY] = dict(guides[-1])
    return payload


def take_locked(task: Task, up_to: int | None = None) -> list[PreemptNote]:
    """取走 up_to 及之前的补充，不给就全取走。engine 读完到确认之间新到的那几条留在队里。"""
    limit = task.preempt_revision if up_to is None else up_to
    taken = [note for note in task.preempt_queue if note.revision <= limit]
    task.preempt_queue = [note for note in task.preempt_queue if note.revision > limit]
    return taken


def hand_over_locked(state: "SupervisorState", task: Task, successor: Task | None = None) -> Task | None:
    """任务到头了还有用户的补充没取走：有接着做的任务就转给它，没有就在同一会话另起一轮。

    别的任务里的模型插进来的不算：它等的是这个任务的结果，结果已经交回去了。
    """
    left = [note for note in task.preempt_queue if note.from_user and note.message]
    if not left or not state._is_user_entry_task(task):
        return None
    if successor is None:
        successor = _start_round_locked(state, task, left)
    else:
        for note in left:
            add_locked(successor, note.model_copy())
    # 交出去了才清：中途出错时这次路由会重来，补充还在
    task.preempt_queue = []
    return successor


def _start_round_locked(state: "SupervisorState", task: Task, left: Sequence[PreemptNote]) -> Task | None:
    """走入站那条路：分支、身份、权限都按被打断的那一轮带上，抢占时核对过是同一个人发的。"""
    session_id = state._route_session_id_for_task_locked(task)
    info = state.sessions.get(session_id)
    if info is None or session_id in state._cancelled_sessions:
        return None
    current = state._current_session_generation_locked(session_id)
    if current and task.session_generation != current:
        return None
    delivery_id = f"{task.delivery_id}:preempt-left" if task.delivery_id else ""
    if delivery_id and state.eventlog.find_delivery_event(delivery_id, event_type="inbound_message"):
        return None
    raw_context = task.input.get("task_context")
    context: dict[str, Any] = raw_context if isinstance(raw_context, dict) else {}
    content = merged(left)
    guide = content.get(OUTPUT_GUIDE_KEY) or context.get(OUTPUT_GUIDE_KEY)
    payload: dict[str, Any] = {
        "channel": info.channel,
        "conversation_key": info.conversation_key,
        "message_id": f"preempt_left:{task.task_id}",
        "text": content["message"],
        "attachments": content["attachments"],
        "use_context": True,
        "entry_node_id": str(context.get("entry_node_id") or ""),
        "platform_auth": dict(context.get("platform_auth") or {}),
        "route_hints": {
            key: value for key, value in (context.get("route_hints") or {}).items() if key not in _DROPPED_ROUTE_HINTS
        },
        "memory_hints": dict(content.get("memory_hints") or context.get("memory_hints") or {}),
        **({OUTPUT_GUIDE_KEY: dict(guide)} if guide else {}),
        **({"delivery_id": delivery_id} if delivery_id else {}),
    }
    event = state.eventlog.append(
        session_id=session_id, component="supervisor", type_="inbound_message", payload=payload,
    )
    seq = int(event.get("seq", 0) or 0)
    state._apply_inbound_message(seq=seq, session_id=session_id, payload=payload)
    created = state._create_entry_task_for_inbound_locked(inbound_seq=seq, session_id=session_id, payload=payload)
    if created is not None:
        log.info(
            "task %s ended with %d preempt message(s) not taken; they go on as %s",
            task.task_id[:12], len(left), created.task_id[:12],
        )
    return created
