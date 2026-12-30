"""任务卡的排版：一轮任务的看板加上答案，画成一张卡片。只管长什么样，不碰平台。"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Sequence

from adapters._shared.inbound_text import compact_text
from adapters._shared.task_board import (
    PHASE_DONE,
    PHASE_RUNNING,
    PHASE_STOPPED,
    PHASE_STOPPING,
    PHASE_UNATTENDED,
    Plan,
    TaskBoard,
    ToolRun,
    elapsed_text,
)
from clonoth_sdk.task_activity import STEP_DONE, STEP_RUNNING, TaskStep

from . import cardkit

STATUS_ELEMENT = "status"
UNTITLED = "任务"

_TITLE_CHARS = 30
_STEP_CHARS = 48
_LEAN_STEP_CHARS = 24
# 几份步骤加起来最多画这么多行：一行一个组件，卡片的组件数和字节数都有上限。
_STEP_LINES = 40
_NOTE = "notation"

_DONE_ICON = MappingProxyType(cardkit.icon("succeed_filled", "green"))
_RUNNING_ICON = MappingProxyType(cardkit.icon("loading_outlined", "blue"))
_PENDING_ICON = MappingProxyType(cardkit.icon("ellipse_outlined", "grey"))


@dataclass(frozen=True)
class _Look:
    """一个阶段在标题栏上的样子：状态标签、底色、标签色。"""

    label: str
    template: str
    tag: str


_LOOKS: Mapping[str, _Look] = MappingProxyType({
    PHASE_RUNNING: _Look("进行中", "blue", "blue"),
    PHASE_STOPPING: _Look("正在停止", "orange", "orange"),
    PHASE_DONE: _Look("已完成", "green", "green"),
    PHASE_STOPPED: _Look("已停止", "grey", "neutral"),
    PHASE_UNATTENDED: _Look("不再跟进", "grey", "neutral"),
})


@dataclass(frozen=True)
class TaskView:
    """画一张任务卡要的东西。

    turn 是这一轮的序号，停止按钮带着它回来；answer 是答案区的组件，空的是还没有答案；writing 是答案正在往上写。
    lean 是卡片装不下时的省地方画法：过程只留次数，步骤的字截得更短。
    """

    board: TaskBoard
    title: str
    turn: int
    answer: Sequence[Mapping[str, Any]] = ()
    writing: bool = False
    lean: bool = False


def _grey(text: str) -> str:
    return f"<font color='grey'>{text}</font>"


def _plain(text: str) -> dict[str, Any]:
    return {"tag": "plain_text", "content": text}


def _tag(text: str, color: str) -> dict[str, Any]:
    return {"tag": "text_tag", "text": _plain(text), "color": color}


def _progress(plan: Plan) -> str:
    return f"{plan.done}/{len(plan.steps)}"


def _header(view: TaskView) -> dict[str, Any]:
    board = view.board
    look = _LOOKS[board.phase]
    plan = board.main_plan
    tags = [_tag(_progress(plan), look.tag)] if plan is not None else []
    header: dict[str, Any] = {
        "title": _plain(compact_text(view.title, _TITLE_CHARS) or UNTITLED),
        "template": look.template,
        "text_tag_list": [*tags, _tag(look.label, look.tag)],
    }
    current = plan.current if plan is not None and not board.ended else None
    if current is not None:
        header["subtitle"] = _plain(compact_text(current.content, _STEP_CHARS))
    return header


def _step_line(step: TaskStep, *, live: bool, chars: int) -> dict[str, Any]:
    text = cardkit.escape_markdown(compact_text(step.content, chars))
    if step.status == STEP_DONE:
        return cardkit.markdown(_grey(f"~~{text}~~"), prefix=_DONE_ICON)
    # 收了尾还标着在做的那一步没人接着做了，不能还转着圈。
    if step.status == STEP_RUNNING and live:
        return cardkit.markdown(f"**{text}**", prefix=_RUNNING_ICON)
    return cardkit.markdown(text, prefix=_PENDING_ICON)


def _plan_panels(view: TaskView) -> list[dict[str, Any]]:
    board = view.board
    chars = _LEAN_STEP_CHARS if view.lean else _STEP_CHARS
    room = _STEP_LINES
    panels: list[dict[str, Any]] = []
    for plan in board.plans:
        shown = plan.steps[:room]
        if not shown:
            break
        room -= len(shown)
        lines = [_step_line(step, live=not board.ended, chars=chars) for step in shown]
        if len(shown) < len(plan.steps):
            lines.append(cardkit.markdown(_grey(f"后面还有 {len(plan.steps) - len(shown)} 步"), size=_NOTE))
        name = "步骤" if plan.entry else cardkit.escape_markdown(board.node_name(plan.node_id))
        panels.append(cardkit.panel(f"**{name}** {_progress(plan)}", lines, expanded=not board.ended))
    return panels


def status_seconds(board: TaskBoard) -> float:
    """状态行上在走的那个用时：有工具在跑是它跑了多久，没有是这一轮一共多久。"""
    running = board.running
    return board.running_for(running[0]) if running else board.elapsed_sec


def _status_text(board: TaskBoard, *, writing: bool) -> str:
    if board.phase == PHASE_STOPPING:
        return "正在停止"
    spent = elapsed_text(status_seconds(board))
    running = board.running
    if not running:
        return f"{'正在写回答' if writing else '正在思考'} · 已用时 {spent}"
    first = running[0]
    doing = f"正在{cardkit.escape_markdown(first.name)}"
    if first.detail:
        doing += f"：{cardkit.escape_markdown(first.detail)}"
    if len(running) > 1:
        doing += f" 等 {len(running)} 项"
    return f"{doing} · {spent}"


def status_element(board: TaskBoard, *, writing: bool) -> dict[str, Any]:
    """正在干什么的那一行，用时是会走的，隔一会儿单独换一次。"""
    return cardkit.markdown(_status_text(board, writing=writing), element_id=STATUS_ELEMENT, prefix=_RUNNING_ICON)


def _run_line(run: ToolRun) -> str:
    what = cardkit.escape_markdown(run.name)
    if run.detail:
        what += f"：{cardkit.escape_markdown(run.detail)}"
    if run.running:
        return f"<font color='blue'>…</font> {what}"
    if run.in_background:
        return f"{_grey('↗')} {what} · 转到后台"
    if run.cancelled:
        return f"{_grey('–')} {what} · 没做完"
    if run.ok:
        return f"<font color='green'>✓</font> {what} · {elapsed_text(run.elapsed_sec)}"
    return f"<font color='red'>✗</font> {what} · 没成"


def _process_panel(view: TaskView) -> dict[str, Any] | None:
    board = view.board
    running = board.running
    count = board.tool_count + len(running)
    if not count:
        return None
    title = f"**过程** {count} 次调用"
    if board.failed_count:
        title += f"，{board.failed_count} 次没成"
    if view.lean:
        lines = [_grey("明细太长，这里放不下")]
    else:
        earlier = [_grey(f"更早的 {board.unlisted_count} 次没有列出来")] if board.unlisted_count else []
        lines = [*earlier, *(_run_line(run) for run in (*board.finished, *running))]
    return cardkit.panel(title, [cardkit.markdown("\n".join(lines), size=_NOTE)], expanded=False)


def _footer(view: TaskView) -> dict[str, Any]:
    board = view.board
    model = cardkit.escape_markdown(board.model)
    if board.ended:
        facts = [f"用时 {elapsed_text(board.elapsed_sec)}"]
        if board.tool_count:
            facts.append(f"{board.tool_count} 次调用")
        return cardkit.markdown(_grey(" · ".join(filter(None, (*facts, model)))), size=_NOTE)
    stopping = board.phase == PHASE_STOPPING
    stop = cardkit.callback_button(
        "正在停止" if stopping else "停止", {"action": cardkit.ACTION_TASK_STOP, "turn": view.turn},
        size="small", disabled=stopping,
    )
    note = cardkit.markdown(_grey(model or "处理中"), size=_NOTE)
    return cardkit.columns(("weighted", [note]), ("auto", [stop]))


def _progress_summary(view: TaskView) -> str:
    """会话列表里的那行预览：到哪一步了。"""
    board = view.board
    plan = board.main_plan
    parts = [_LOOKS[board.phase].label]
    if plan is not None:
        parts[0] += f" {_progress(plan)}"
        if plan.current is not None and not board.ended:
            parts.append(compact_text(plan.current.content, _TITLE_CHARS))
    return " · ".join(parts)


def task_card(view: TaskView, *, summary: str = "") -> dict[str, Any]:
    """summary 是答案的开头，有了答案会话列表里就显示它；没有就显示进度。"""
    board = view.board
    body = _plan_panels(view)
    if not board.ended:
        body.append(status_element(board, writing=view.writing))
    process = _process_panel(view)
    if process is not None:
        body.append(process)
    if view.answer:
        body.extend([cardkit.divider(), *(dict(element) for element in view.answer)])
    body.append(_footer(view))
    return cardkit.card(
        body, streaming=view.writing and not board.ended, summary=summary or _progress_summary(view),
        header=_header(view),
    )
