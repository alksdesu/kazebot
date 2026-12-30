"""一轮任务的看板：模型列的步骤、正在跑和跑完的工具、用了多久。只记账，画成什么样由各渠道自己定。"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from functools import singledispatchmethod
from types import MappingProxyType
from typing import Callable, Mapping

from clonoth_sdk.task_activity import (
    STEP_DONE,
    STEP_RUNNING,
    TOOL_BACKGROUND,
    TOOL_CANCELLED,
    TOOL_OK,
    NodeStarted,
    StepsChanged,
    TaskActivity,
    TaskStep,
    ToolFinished,
    ToolStarted,
)

from .inbound_text import compact_text

PHASE_RUNNING = "running"
PHASE_STOPPING = "stopping"
PHASE_DONE = "done"
PHASE_STOPPED = "stopped"
# 等到超时也没等来结果：任务也许还在跑，只是这边不再跟了。
PHASE_UNATTENDED = "unattended"

_ENDED = frozenset({PHASE_DONE, PHASE_STOPPED, PHASE_UNATTENDED})
_RUNS_KEPT = 40
_DETAIL_CHARS = 60


@dataclass(frozen=True)
class ToolLabel:
    """一个工具显示成什么名字。detail 是能跟在名字后面给人看的那个参数，空着就只显示名字。"""

    name: str
    detail: str = ""


# 参数里会有命令、路径和密钥：只有这张表里点了名的参数才显示，表外的工具连参数都不看。
TOOL_LABELS: Mapping[str, ToolLabel] = MappingProxyType({
    "web_search": ToolLabel("联网搜索", "query"),
    "native_search": ToolLabel("联网搜索", "query"),
    "exa_search": ToolLabel("联网搜索", "query"),
    "x_search": ToolLabel("搜 X 上的讨论", "query"),
    "read_web": ToolLabel("读网页", "url"),
    "stocktool_quote": ToolLabel("查行情", "symbol"),
    "stocktool_history": ToolLabel("查历史行情", "symbol"),
    "sci_calc": ToolLabel("计算"),
    "read_image": ToolLabel("看图"),
    "read_file": ToolLabel("读文件"),
    "write_file": ToolLabel("写文件"),
    "apply_diff": ToolLabel("改文件"),
    "edit_lines": ToolLabel("改文件"),
    "undo_edits": ToolLabel("撤销改动"),
    "list_dir": ToolLabel("看目录"),
    "glob": ToolLabel("找文件"),
    "search_in_files": ToolLabel("搜文件内容"),
    "execute_command": ToolLabel("执行命令"),
    "remote_exec": ToolLabel("远程执行命令"),
    "start_process": ToolLabel("启动后台进程"),
    "read_process_output": ToolLabel("看后台进程的输出"),
    "stop_process": ToolLabel("停后台进程"),
    "list_processes": ToolLabel("看后台进程"),
    "read_tool_output": ToolLabel("回看工具结果"),
    "save_memory": ToolLabel("记下来"),
    "list_memories": ToolLabel("翻记忆"),
    "delete_memory": ToolLabel("删记忆"),
    "search_context_archive": ToolLabel("翻旧对话"),
    "read_context_archive": ToolLabel("读旧对话"),
    "get_context_window": ToolLabel("看上下文用量"),
    "create_reminder": ToolLabel("设提醒"),
    "list_reminders": ToolLabel("看提醒"),
    "update_reminder": ToolLabel("改提醒"),
    "create_schedule": ToolLabel("设定时任务"),
    "list_schedules": ToolLabel("看定时任务"),
    "delete_schedule": ToolLabel("删定时任务"),
    "materials_document": ToolLabel("查资料库"),
    "materials_chat_search": ToolLabel("搜资料库里的聊天"),
    "materials_structure": ToolLabel("看资料库结构"),
    "materials_image_versions": ToolLabel("看资料库的图"),
    "materials_generate": ToolLabel("生成资料"),
    "gemini_image": ToolLabel("画图"),
    "gpt_image_2": ToolLabel("画图"),
    "list_skills": ToolLabel("看技能"),
    "reload_tools": ToolLabel("重载工具"),
    "clonoth_debug": ToolLabel("自检"),
})


def tool_label(tool_name: str) -> ToolLabel:
    """表里没有的工具照原名显示：插件和 MCP 的工具名本来就是写给人看的。"""
    return TOOL_LABELS.get(tool_name) or ToolLabel(tool_name)


def elapsed_text(seconds: float) -> str:
    """用时写成人话：23 秒、2 分 13 秒、1 小时 5 分。"""
    whole = max(0, int(seconds))
    if whole < 60:
        return f"{whole} 秒"
    minutes, rest = divmod(whole, 60)
    if minutes < 60:
        return f"{minutes} 分 {rest} 秒" if rest else f"{minutes} 分"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分" if minutes else f"{hours} 小时"


@dataclass(frozen=True)
class Plan:
    """一个任务自己列的步骤。entry 是入口节点的那份，其余是它委派出去的任务各自列的。"""

    task_id: str
    node_id: str
    entry: bool
    steps: tuple[TaskStep, ...]

    @property
    def done(self) -> int:
        return sum(1 for step in self.steps if step.status == STEP_DONE)

    @property
    def current(self) -> TaskStep | None:
        """正在做的那一步；模型没标就是没有。"""
        return next((step for step in self.steps if step.status == STEP_RUNNING), None)


@dataclass
class ToolRun:
    """一次工具调用。status 空着是还在跑。"""

    call_id: str
    node_id: str
    name: str
    detail: str
    started_at: float
    status: str = ""
    elapsed_sec: float = 0.0

    @property
    def running(self) -> bool:
        return not self.status

    @property
    def ok(self) -> bool:
        return self.status in (TOOL_OK, TOOL_BACKGROUND)

    @property
    def in_background(self) -> bool:
        return self.status == TOOL_BACKGROUND

    @property
    def cancelled(self) -> bool:
        """没跑完就被停下了：不算它自己没成。"""
        return self.status == TOOL_CANCELLED


class TaskBoard:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._plans: "OrderedDict[str, Plan]" = OrderedDict()
        self._running: "OrderedDict[str, ToolRun]" = OrderedDict()
        self._finished: list[ToolRun] = []
        self._node_names: dict[str, str] = {}
        self._models: dict[str, str] = {}
        self._entry_node = ""
        self._ended_at: float | None = None
        self.started_at = clock()
        self.phase = PHASE_RUNNING
        # 跑完的调用一共多少次、其中没成的多少次；只留最近的若干条明细。
        self.tool_count = 0
        self.failed_count = 0

    def apply(self, activity: TaskActivity) -> bool:
        """记下一个动静，返回显示的内容变没变。这一轮收了尾之后到的不再记。"""
        if self.ended:
            return False
        if activity.entry:
            self._entry_node = activity.node_id
        return bool(self._record(activity))

    @singledispatchmethod
    def _record(self, activity: TaskActivity) -> bool:
        return False

    @_record.register
    def _(self, activity: NodeStarted) -> bool:
        if activity.node_name:
            self._node_names[activity.node_id] = activity.node_name
        if activity.model:
            self._models[activity.node_id] = activity.model
        return False

    @_record.register
    def _(self, activity: StepsChanged) -> bool:
        before = self._plans.get(activity.task_id)
        if not activity.steps:
            return self._plans.pop(activity.task_id, None) is not None
        plan = Plan(activity.task_id, activity.node_id, activity.entry, activity.steps)
        self._plans[activity.task_id] = plan
        return plan != before

    @_record.register
    def _(self, activity: ToolStarted) -> bool:
        label = tool_label(activity.tool_name)
        detail = compact_text(str(activity.arguments.get(label.detail) or ""), _DETAIL_CHARS) if label.detail else ""
        self._running[activity.call_id] = ToolRun(
            activity.call_id, activity.node_id, label.name, detail, self._clock(),
        )
        return True

    @_record.register
    def _(self, activity: ToolFinished) -> bool:
        run = self._running.pop(activity.call_id, None)
        if run is None:
            # 开始的那条在看板建起来之前就过去了：没有起点，照结束事件自己报的用时记。
            run = ToolRun(activity.call_id, activity.node_id, tool_label(activity.tool_name).name, "", self._clock())
        elapsed = activity.elapsed_ms / 1000 if activity.elapsed_ms > 0 else self._clock() - run.started_at
        self._file(run, activity.status or TOOL_OK, elapsed)
        return True

    def _file(self, run: ToolRun, status: str, elapsed_sec: float) -> None:
        """一次调用有了结果，归进跑完的那一列。"""
        run.status, run.elapsed_sec = status, elapsed_sec
        self._finished.append(run)
        del self._finished[:-_RUNS_KEPT]
        self.tool_count += 1
        self.failed_count += 0 if run.ok or run.cancelled else 1

    def stopping(self) -> bool:
        """有人按了停。返回这一下算不算数：已经在停、已经收尾的不算。"""
        if self.phase != PHASE_RUNNING:
            return False
        self.phase = PHASE_STOPPING
        return True

    def resume(self) -> None:
        """停没停成，照旧接着跑。"""
        if self.phase == PHASE_STOPPING:
            self.phase = PHASE_RUNNING

    def end(self, phase: str) -> None:
        """这一轮到头了。没等到结束事件的调用不会再有下文，记成没跑完。"""
        if self.ended:
            return
        self.phase = phase
        self._ended_at = self._clock()
        for run in self._running.values():
            self._file(run, TOOL_CANCELLED, self._ended_at - run.started_at)
        self._running.clear()

    @property
    def ended(self) -> bool:
        return self.phase in _ENDED

    @property
    def elapsed_sec(self) -> float:
        return (self._clock() if self._ended_at is None else self._ended_at) - self.started_at

    @property
    def plans(self) -> list[Plan]:
        """入口节点的那份排最前。"""
        return sorted(self._plans.values(), key=lambda plan: not plan.entry)

    @property
    def main_plan(self) -> Plan | None:
        """标题和进度按它算：入口节点列了就用它的，没列就用最先列出来的那份。"""
        return next(iter(self.plans), None)

    @property
    def running(self) -> list[ToolRun]:
        return list(self._running.values())

    @property
    def finished(self) -> list[ToolRun]:
        return list(self._finished)

    @property
    def unlisted_count(self) -> int:
        """跑完了但明细没留下的调用数。"""
        return self.tool_count - len(self._finished)

    @property
    def model(self) -> str:
        """出答案的模型：入口节点的；这一轮没见到入口节点开工就没有。"""
        return self._models.get(self._entry_node, "")

    def node_name(self, node_id: str) -> str:
        return self._node_names.get(node_id) or node_id

    def running_for(self, run: ToolRun) -> float:
        return self._clock() - run.started_at
