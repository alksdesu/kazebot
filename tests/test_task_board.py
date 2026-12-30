"""一轮任务的看板：步骤、工具调用和用时怎么记，SDK 怎么把核心的事件转成这些动静。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters._shared.task_board import (  # noqa: E402
    PHASE_DONE,
    PHASE_RUNNING,
    PHASE_STOPPED,
    PHASE_STOPPING,
    TaskBoard,
    elapsed_text,
    tool_label,
)
from clonoth_sdk.config import BotConfig  # noqa: E402
from clonoth_sdk.event_router import EventRouter  # noqa: E402
from clonoth_sdk.state import SessionState, TriggerInfo  # noqa: E402
from clonoth_sdk.task_activity import (  # noqa: E402
    STEP_DONE,
    STEP_PENDING,
    STEP_RUNNING,
    TOOL_BACKGROUND,
    TOOL_OK,
    NodeStarted,
    StepsChanged,
    TaskActivity,
    TaskStep,
    ToolFinished,
    ToolStarted,
    task_steps,
)
from clonoth_sdk.types import Event  # noqa: E402

ENTRY = "entry"
CODER = "coder"


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def steps(*statuses: str, node: str = ENTRY, task: str = "root") -> StepsChanged:
    listed = tuple(TaskStep(f"第 {index} 步", status) for index, status in enumerate(statuses, start=1))
    return StepsChanged(task, node, node == ENTRY, steps=listed)


def started(call: str, tool: str, *, node: str = ENTRY, **arguments: Any) -> ToolStarted:
    return ToolStarted("root", node, node == ENTRY, call_id=call, tool_name=tool, arguments=arguments)


def finished(call: str, tool: str, status: str = TOOL_OK, *, elapsed_ms: float = 0.0) -> ToolFinished:
    return ToolFinished("root", ENTRY, True, call_id=call, tool_name=tool, status=status, elapsed_ms=elapsed_ms)


class TestSteps:
    def test_the_list_is_replaced_whole_each_time(self) -> None:
        board = TaskBoard()

        assert board.apply(steps(STEP_RUNNING, STEP_PENDING))
        assert board.apply(steps(STEP_DONE, STEP_RUNNING, STEP_PENDING))

        plan = board.main_plan
        assert plan is not None and (plan.done, len(plan.steps)) == (1, 3)
        assert plan.current == TaskStep("第 2 步", STEP_RUNNING)

    def test_the_same_list_again_changes_nothing(self) -> None:
        board = TaskBoard()
        board.apply(steps(STEP_RUNNING))

        assert not board.apply(steps(STEP_RUNNING))

    def test_an_emptied_list_is_gone(self) -> None:
        board = TaskBoard()
        board.apply(steps(STEP_RUNNING))

        assert board.apply(steps())
        assert board.main_plan is None and not board.apply(steps())

    def test_the_entry_nodes_list_leads_whoever_listed_first(self) -> None:
        board = TaskBoard()
        board.apply(steps(STEP_RUNNING, node=CODER, task="child"))
        assert board.main_plan is not None and board.main_plan.node_id == CODER

        board.apply(steps(STEP_PENDING, STEP_PENDING))

        assert [plan.node_id for plan in board.plans] == [ENTRY, CODER]
        assert board.main_plan.entry

    def test_a_delegate_is_called_by_the_name_it_started_under(self) -> None:
        board = TaskBoard()

        assert not board.apply(NodeStarted("child", CODER, False, node_name="编程助手", model="model-b"))

        assert board.node_name(CODER) == "编程助手" and board.node_name("draw") == "draw"

    def test_the_model_shown_is_the_entry_nodes(self) -> None:
        board = TaskBoard()
        board.apply(NodeStarted("child", CODER, False, node_name="编程助手", model="model-b"))
        assert board.model == ""

        board.apply(NodeStarted("root", ENTRY, True, node_name="入口", model="model-a"))

        assert board.model == "model-a"

    @pytest.mark.parametrize("raw, kept", [
        ([{"content": "查资料", "status": "pending"}], (TaskStep("查资料", STEP_PENDING),)),
        ([{"content": "  ", "status": "pending"}, {"content": "整理", "status": "weird"}, "不是对象"], ()),
        (None, ()),
    ])
    def test_steps_the_event_garbled_are_left_out(self, raw: Any, kept: tuple[TaskStep, ...]) -> None:
        assert task_steps(raw) == kept


class TestTools:
    def test_a_running_tool_shows_how_long_it_has_been_at_it(self) -> None:
        clock = Clock()
        board = TaskBoard(clock=clock)
        board.apply(started("c1", "web_search", query="飞书 卡片"))
        clock.now += 23

        [run] = board.running
        assert (run.name, run.detail, run.running) == ("联网搜索", "飞书 卡片", True)
        assert board.running_for(run) == 23

    def test_a_finished_tool_keeps_the_time_the_engine_measured(self) -> None:
        board = TaskBoard()
        board.apply(started("c1", "read_web", url="https://example.com/a"))

        assert board.apply(finished("c1", "read_web", elapsed_ms=3200))

        [run] = board.finished
        assert board.running == [] and (run.ok, run.elapsed_sec, run.detail) == (True, 3.2, "https://example.com/a")
        assert (board.tool_count, board.failed_count) == (1, 0)

    def test_a_tool_that_failed_is_counted(self) -> None:
        board = TaskBoard()
        board.apply(started("c1", "execute_command", command="make"))
        board.apply(finished("c1", "execute_command", "error"))

        assert not board.finished[0].ok and board.failed_count == 1

    def test_a_tool_cut_short_is_not_a_failure_either(self) -> None:
        board = TaskBoard()
        board.apply(started("c1", "execute_command"))
        board.apply(finished("c1", "execute_command", "cancelled"))

        [run] = board.finished
        assert run.cancelled and not run.ok and board.failed_count == 0

    def test_a_tool_sent_to_the_background_is_not_a_failure(self) -> None:
        board = TaskBoard()
        board.apply(started("c1", "execute_command"))
        board.apply(finished("c1", "execute_command", TOOL_BACKGROUND))

        [run] = board.finished
        assert run.ok and run.in_background and board.failed_count == 0

    def test_an_end_without_its_start_is_still_listed(self) -> None:
        board = TaskBoard()

        assert board.apply(finished("c9", "sci_calc", elapsed_ms=500))

        assert [(run.name, run.elapsed_sec) for run in board.finished] == [("计算", 0.5)]

    @pytest.mark.parametrize("tool, arguments", [
        ("execute_command", {"command": "curl -H 'Authorization: Bearer sk-secret' https://example.com"}),
        ("manage_secret", {"name": "API_KEY", "value": "sk-secret"}),
        ("write_file", {"path": "data/keys.txt", "content": "sk-secret"}),
        ("mcp_whatever", {"query": "sk-secret"}),
    ])
    def test_arguments_nobody_vetted_never_reach_the_board(self, tool: str, arguments: dict[str, Any]) -> None:
        board = TaskBoard()
        board.apply(started("c1", tool, **arguments))

        assert board.running[0].detail == ""

    def test_a_tool_without_a_label_goes_by_its_own_name(self) -> None:
        assert tool_label("mcp_notion_search").name == "mcp_notion_search"

    def test_only_the_latest_calls_are_kept_in_detail(self) -> None:
        board = TaskBoard()
        for index in range(45):
            board.apply(finished(f"c{index}", "read_file"))

        assert (board.tool_count, len(board.finished), board.unlisted_count) == (45, 40, 5)
        assert board.finished[-1].call_id == "c44"


class TestPhases:
    def test_a_stop_counts_once(self) -> None:
        board = TaskBoard()

        assert board.stopping() and board.phase == PHASE_STOPPING
        assert not board.stopping()

    def test_a_stop_that_did_not_take_lets_the_task_go_on(self) -> None:
        board = TaskBoard()
        board.stopping()

        board.resume()

        assert board.phase == PHASE_RUNNING and board.stopping()

    def test_the_clock_stops_when_the_turn_ends(self) -> None:
        clock = Clock()
        board = TaskBoard(clock=clock)
        board.apply(started("c1", "web_search", query="x"))
        clock.now += 75

        board.end(PHASE_DONE)
        clock.now += 600

        assert board.ended and board.elapsed_sec == 75 and board.running == []
        # 还没跑完的那次不会再有下文：记成没做完，不算它自己没成。
        [cut] = board.finished
        assert cut.cancelled and cut.elapsed_sec == 75 and (board.tool_count, board.failed_count) == (1, 0)

    def test_nothing_is_recorded_after_the_end_and_the_first_ending_stands(self) -> None:
        board = TaskBoard()
        board.end(PHASE_STOPPED)

        board.end(PHASE_DONE)

        assert board.phase == PHASE_STOPPED
        assert not board.apply(steps(STEP_RUNNING)) and board.main_plan is None

    @pytest.mark.parametrize("seconds, text", [
        (0, "0 秒"), (23.9, "23 秒"), (60, "1 分"), (133, "2 分 13 秒"), (3600, "1 小时"), (3900, "1 小时 5 分"),
    ])
    def test_elapsed_time_reads_like_speech(self, seconds: float, text: str) -> None:
        assert elapsed_text(seconds) == text


class Recorder:
    """只实现了任务动静回调的适配器。"""

    def __init__(self) -> None:
        self.seen: list[tuple[int, TaskActivity]] = []

    async def show_task_activity(self, trigger: TriggerInfo, activity: TaskActivity) -> None:
        self.seen.append((trigger.inbound_seq, activity))

    async def update_progress(self, trigger: TriggerInfo, state: Any) -> None:
        return None


def route(tmp_path: Path, callbacks: Any, events: list[tuple[str, dict[str, Any]]]) -> None:
    state = SessionState()
    state.register_trigger(TriggerInfo(inbound_seq=7, conversation_key="tg_group:1", session_id="session", is_dm=False))
    router = EventRouter(SimpleNamespace(), state, callbacks, BotConfig(
        base_url="http://local", workspace_root=tmp_path, conversation_key_prefix="tg_group", entry_node_id=ENTRY,
    ))

    async def run() -> None:
        for seq, (kind, payload) in enumerate(events, start=1):
            await router._receive(Event.from_dict(Event(
                seq=seq, event_id=f"event-{seq}", ts="", run_id="run", session_id="session",
                component="shell", type=kind, payload=payload,
            ).to_dict()))

    try:
        asyncio.run(run())
    finally:
        router._outbound_store.close()


class TestRouting:
    def test_the_engines_events_reach_the_adapter_as_activity(self, tmp_path: Path) -> None:
        callbacks = Recorder()
        scope = {"source_inbound_seq": 7, "task_id": "root", "node_id": ENTRY}

        route(tmp_path, callbacks, [
            ("node_started", {**scope, "node_name": "入口", "model": "model-a"}),
            ("todo_updated", {**scope, "items": [{"content": "查资料", "status": "in_progress"}]}),
            ("tool_call_start", {**scope, "tool_call_id": "c1", "tool_name": "web_search", "arguments": {"query": "x"}}),
            ("tool_call_end", {**scope, "tool_call_id": "c1", "tool_name": "web_search", "status": "success", "elapsed_ms": 1500}),
        ])

        assert callbacks.seen == [
            (7, NodeStarted("root", ENTRY, True, node_name="入口", model="model-a")),
            (7, StepsChanged("root", ENTRY, True, steps=(TaskStep("查资料", STEP_RUNNING),))),
            (7, ToolStarted("root", ENTRY, True, call_id="c1", tool_name="web_search", arguments={"query": "x"})),
            (7, ToolFinished("root", ENTRY, True, call_id="c1", tool_name="web_search", status="success", elapsed_ms=1500.0)),
        ]

    def test_a_delegates_work_belongs_to_the_turn_that_started_it(self, tmp_path: Path) -> None:
        callbacks = Recorder()

        route(tmp_path, callbacks, [
            ("todo_updated", {"source_inbound_seq": 7, "task_id": "child", "node_id": CODER, "items": []}),
        ])

        assert callbacks.seen == [(7, StepsChanged("child", CODER, False))]

    @pytest.mark.parametrize("payload", [
        {"source_inbound_seq": 7, "task_id": "sys", "node_id": "system.memory_extractor"},
        {"source_inbound_seq": 99, "task_id": "root", "node_id": ENTRY},
        {"task_id": "root", "node_id": ENTRY},
    ])
    def test_work_that_is_not_this_turns_is_not_shown(self, tmp_path: Path, payload: dict[str, Any]) -> None:
        callbacks = Recorder()

        route(tmp_path, callbacks, [("tool_call_start", {**payload, "tool_call_id": "c1", "tool_name": "read_file"})])

        assert callbacks.seen == []

    def test_an_adapter_without_the_callback_is_left_alone(self, tmp_path: Path) -> None:
        route(tmp_path, SimpleNamespace(), [
            ("todo_updated", {"source_inbound_seq": 7, "task_id": "root", "node_id": ENTRY, "items": []}),
        ])
