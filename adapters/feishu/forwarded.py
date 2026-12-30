"""合并转发的聊天记录排成给模型读的一段文字。"""
from __future__ import annotations

from typing import Any, Callable, Iterable

from adapters._shared.inbound_text import compact_text, format_hhmm

from .events import IncomingMessage, fetched_message

MERGE_FORWARD = "merge_forward"
HEADING = "【合并转发的聊天记录】"
ENDING = "【合并转发结束】"
# 查不到名字的人：外部用户，或者不在应用的通讯录权限范围里。
SENDER_PLACEHOLDER = "转发用户"
BOT_SENDER = "机器人"
MAX_MESSAGES = 100
TEXT_LIMIT = 12000
_TRUNCATED = "…（合并转发内容过长，已截断）"


def direct_children(forward_id: str, items: Iterable[Any]) -> list[IncomingMessage]:
    """直接装在这条合并转发里的子消息。再往里一层的归它自己那条，这里只留那条的占位。"""
    children = filter(None, map(fetched_message, items))
    return [child for child in children if child.upper_message_id in ("", forward_id)]


def unfold(
    children: list[IncomingMessage],
    *,
    speaker: Callable[[IncomingMessage], str],
    text_of: Callable[[IncomingMessage], str],
    line_limit: int,
) -> str:
    """每条子消息一行：序号、时间、谁、说了什么。line_limit 是一行里正文最多留多少字。"""
    lines = [HEADING]
    for index, child in enumerate(children[:MAX_MESSAGES], start=1):
        lines.append(f"{index}. [{format_hhmm(child.sent_at)}] {speaker(child)}: {compact_text(text_of(child), line_limit)}")
    if len(children) > MAX_MESSAGES:
        lines.append(f"…（后面还有 {len(children) - MAX_MESSAGES} 条没有带上）")
    lines.append(ENDING)
    text = "\n".join(lines)
    return text if len(text) <= TEXT_LIMIT else f"{text[:TEXT_LIMIT]}\n{_TRUNCATED}"
