"""插进正在跑的任务里的补充：连着来的几条一条不丢，任务结束时还没取走的另起一轮接着办。"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from engine.memory_subjects import record_interaction  # noqa: E402
from engine.output_guide import OUTPUT_GUIDE_KEY  # noqa: E402
from supervisor import auto_continue  # noqa: E402
from supervisor.eventlog import EventLog  # noqa: E402
from supervisor.policy import PolicyEngine  # noqa: E402
from supervisor.state import SupervisorState  # noqa: E402
from supervisor.types import Task, TaskStatus  # noqa: E402

CONV = "feishu_group:oc_1"
CHAT = "chat.entry"
WORKER = "worker.coder"
AUTH = {"platform": "feishu", "user_id": "ou_1", "is_admin": True}
HINTS = {"reply_message_id": "om_1", "purpose": "direct"}
GUIDE = {"version": 1, "sections": [{"key": "split", "text": "分条写", "volatile": False}]}
PICTURE = {"path": "data/in/a.png", "name": "a.png"}


@pytest.fixture()
def state(tmp_path: Path) -> SupervisorState:
    nodes = tmp_path / "config" / "nodes"
    nodes.mkdir(parents=True)
    (nodes / f"{CHAT}.yaml").write_text("type: ai\nname: chat\nprompt: Chat.\n", encoding="utf-8")
    (nodes / f"{WORKER}.yaml").write_text("type: ai\nname: worker\nauto_continue: true\nprompt: Work.\n", encoding="utf-8")
    result = SupervisorState(
        workspace_root=tmp_path,
        eventlog=EventLog(tmp_path / "data" / "events.jsonl", run_id="preempt-notes"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    result._defer_post_work_enqueue = True
    return result


def session(state: SupervisorState) -> str:
    return state.get_or_create_session(channel="feishu_group", conversation_key=CONV)


def inbound(state: SupervisorState, session_id: str, *, node: str = CHAT, **extra: Any) -> Task:
    """用户的一条消息起的任务，已经被 worker 领走。"""
    payload = {
        "channel": "feishu_group", "conversation_key": CONV, "text": "查天气", "entry_node_id": node,
        "platform_auth": dict(AUTH), "route_hints": dict(HINTS), **extra,
    }
    event = state.eventlog.append(session_id=session_id, component="shell", type_="inbound_message", payload=payload)
    state.record_inbound_message_event(event)
    task = next(task for task in state.tasks.values() if task.source_inbound_seq == event["seq"])
    task.status = TaskStatus.running
    task.worker_id = "engine-0"
    task.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=2)
    return task


def report(state: SupervisorState, task: Task, result: dict[str, Any]) -> None:
    state.complete_task(task_id=task.task_id, worker_id="engine-0", result=result)


def finished(text: str = "二十度") -> dict[str, Any]:
    return {"action": "finish", "result": {"text": text}}


def others(state: SupervisorState, *known: Task) -> list[Task]:
    """除了认识的那几个，又起了哪些任务。"""
    seen = {task.task_id for task in known}
    return [task for task in state.tasks.values() if task.task_id not in seen]


class TestQueue:
    def test_two_in_a_row_are_both_handed_to_the_engine(self, state: SupervisorState) -> None:
        task = inbound(state, session(state))

        state.preempt_task(task.task_id, "要上海的", attachments=[PICTURE])
        state.preempt_task(task.task_id, "顺便看看明天")

        pending = state.is_task_preempted(task.task_id)
        assert pending["preempted"] and pending["message"] == "要上海的\n\n顺便看看明天"
        assert pending["attachments"] == [PICTURE]

    def test_one_that_arrives_after_the_engine_looked_waits_for_the_next_step(self, state: SupervisorState) -> None:
        task = inbound(state, session(state))
        state.preempt_task(task.task_id, "要上海的")
        seen = state.is_task_preempted(task.task_id)["revision"]
        state.preempt_task(task.task_id, "顺便看看明天")

        taken = state.consume_preempt_message(task.task_id, expected_revision=seen)

        assert (taken["consumed"], taken["message"], taken["revision"]) == (True, "要上海的", seen)
        left = state.is_task_preempted(task.task_id)
        assert left["preempted"] and left["message"] == "顺便看看明天"

    def test_confirming_the_same_ones_again_takes_nothing_more(self, state: SupervisorState) -> None:
        task = inbound(state, session(state))
        state.preempt_task(task.task_id, "要上海的")
        seen = state.is_task_preempted(task.task_id)["revision"]
        state.consume_preempt_message(task.task_id, expected_revision=seen)
        state.preempt_task(task.task_id, "顺便看看明天")

        assert not state.consume_preempt_message(task.task_id, expected_revision=seen)["consumed"]
        assert state.is_task_preempted(task.task_id)["message"] == "顺便看看明天"

    def test_a_soft_stop_does_not_wipe_what_was_said_before_it(self, state: SupervisorState) -> None:
        task = inbound(state, session(state))
        state.preempt_task(task.task_id, "要上海的")
        state.preempt_task(task.task_id)

        assert state.is_task_preempted(task.task_id)["message"] == "要上海的"

    def test_a_bare_soft_stop_still_counts_as_preempted(self, state: SupervisorState) -> None:
        task = inbound(state, session(state))
        state.preempt_task(task.task_id)

        pending = state.is_task_preempted(task.task_id)
        assert pending["preempted"] and pending["message"] == ""

    def test_the_people_involved_add_up(self, state: SupervisorState) -> None:
        for subject in ("UserA", "UserB"):
            record_interaction(state.workspace_root, subject)
        task = inbound(state, session(state))
        state.preempt_task(task.task_id, "一", memory_hints={"subjects": ["UserA"]})
        state.preempt_task(task.task_id, "二", memory_hints={"subjects": ["UserA", "UserB"]})

        assert state.is_task_preempted(task.task_id)["memory_hints"] == {"subjects": ["UserA", "UserB"]}


class TestLeftovers:
    @pytest.mark.parametrize("ending", [
        finished(),
        {"action": "fail", "error": "模型没有应答"},
        {"action": "preempted", "context_ref": ""},
    ])
    def test_what_the_task_never_took_starts_another_round(self, state: SupervisorState, ending: dict[str, Any]) -> None:
        sid = session(state)
        task = inbound(state, sid)
        state.preempt_task(task.task_id, "要上海的", attachments=[PICTURE], output_guide=GUIDE)
        state.preempt_task(task.task_id, "顺便看看明天")

        report(state, task, ending)

        [after] = others(state, task)
        assert after.status == TaskStatus.pending and after.node_id == CHAT
        assert after.input["instruction"] == "要上海的\n\n顺便看看明天"
        assert after.input["parent_session_id"] == sid
        assert after.input["attachments"] == [PICTURE]
        context = after.input["task_context"]
        assert context["platform_auth"] == AUTH and context[OUTPUT_GUIDE_KEY] == GUIDE
        # 引用的是上一轮那条消息，这一轮不是在回它。
        assert context["route_hints"] == {"purpose": "direct"}
        assert task.preempt_queue == []

    def test_what_the_task_already_took_does_not_come_back(self, state: SupervisorState) -> None:
        task = inbound(state, session(state))
        state.preempt_task(task.task_id, "要上海的")
        state.consume_preempt_message(task.task_id)

        report(state, task, finished())

        assert others(state, task) == []

    def test_a_soft_stop_has_nothing_to_go_on_with(self, state: SupervisorState) -> None:
        task = inbound(state, session(state))
        state.preempt_task(task.task_id)

        report(state, task, {"action": "preempted", "context_ref": ""})

        assert others(state, task) == []

    def test_a_cancelled_task_does_not_start_over(self, state: SupervisorState) -> None:
        task = inbound(state, session(state))
        state.preempt_task(task.task_id, "要上海的")

        state.cancel_single_task(task.task_id)
        report(state, task, finished())

        assert others(state, task) == []

    def test_a_cancelled_conversation_does_not_start_over(self, state: SupervisorState) -> None:
        sid = session(state)
        task = inbound(state, sid)
        state.preempt_task(task.task_id, "要上海的")

        state.cancel_active_tasks(sid)
        report(state, task, finished())

        assert others(state, task) == []

    def test_a_note_from_another_task_ends_with_the_one_it_went_to(self, state: SupervisorState) -> None:
        sid = session(state)
        caller, task = inbound(state, sid), inbound(state, sid)
        assert state.preempt_task(task.task_id, "先停一下", caller_task_id=caller.task_id)

        report(state, task, finished())

        assert others(state, caller, task) == []

    def test_the_same_leftovers_are_only_carried_on_once(self, state: SupervisorState) -> None:
        from supervisor import preempt_notes

        task = inbound(state, session(state), delivery_id="d-1")
        state.preempt_task(task.task_id, "要上海的")
        kept = list(task.preempt_queue)
        report(state, task, finished())

        # 进程在路由途中退出过：补充还记在旧任务上，新一轮其实已经起了。
        task.preempt_queue = kept
        with state._lock:
            preempt_notes.hand_over_locked(state, task)

        assert len(others(state, task)) == 1

    def test_a_task_that_goes_on_by_itself_takes_them_along(self, state: SupervisorState) -> None:
        task = inbound(state, session(state), node=WORKER)
        state.preempt_task(task.task_id, "记得补测试")

        report(state, task, {
            "action": "finish",
            "result": {
                "text": "改到一半", "step_limit_reached": True,
                "wrapup": {"reason": "steps", "steps_used": 150, "max_steps": 150, "todos": [], "unfinished": 0},
            },
            "_step_count": 150,
        })

        [after] = others(state, task)
        assert after.input["inbound_message_type"] == auto_continue.AUTO_CONTINUE_MESSAGE_TYPE
        assert state.is_task_preempted(after.task_id)["message"] == "记得补测试"
