"""一轮任务里可以拿来显示的动静：哪个节点开工了、待办清单改了、工具开始和结束。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

# 和引擎发出来的取值一致。
STEP_PENDING = "pending"
STEP_RUNNING = "in_progress"
STEP_DONE = "completed"
TOOL_OK = "success"
TOOL_BACKGROUND = "async_started"
TOOL_CANCELLED = "cancelled"

_STEP_STATUSES = frozenset({STEP_PENDING, STEP_RUNNING, STEP_DONE})


@dataclass(frozen=True)
class TaskStep:
    content: str
    status: str


def task_steps(raw: Any) -> tuple[TaskStep, ...]:
    """事件里的待办清单。认不出的项跳过：显示端宁可少一行，不能因为一项坏了整份不显示。"""
    steps: list[TaskStep] = []
    for entry in raw if isinstance(raw, list) else ():
        if not isinstance(entry, Mapping):
            continue
        content = str(entry.get("content") or "").strip()
        status = str(entry.get("status") or "")
        if content and status in _STEP_STATUSES:
            steps.append(TaskStep(content, status))
    return tuple(steps)


@dataclass(frozen=True)
class TaskActivity:
    """task_id 是出动静的那个任务；entry 说它是不是这一轮的入口节点自己，不是就是它委派出去的。"""

    task_id: str
    node_id: str
    entry: bool


@dataclass(frozen=True)
class NodeStarted(TaskActivity):
    node_name: str = ""
    model: str = ""


@dataclass(frozen=True)
class StepsChanged(TaskActivity):
    steps: tuple[TaskStep, ...] = ()


@dataclass(frozen=True)
class ToolStarted(TaskActivity):
    call_id: str = ""
    tool_name: str = ""
    # 引擎给的参数摘录，可能带密钥：显示哪几项由显示端按工具挑。
    arguments: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolFinished(TaskActivity):
    call_id: str = ""
    tool_name: str = ""
    status: str = ""
    elapsed_ms: float = 0.0
