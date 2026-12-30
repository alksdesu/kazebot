"""Pure attachment-selection policy shared by the platform adapters.

Which follow-up points at an attachment sent a moment ago, and which recent one it may pick up.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

RECENT_IMAGE_MAX_ITEMS = 20
RECENT_IMAGE_MAX_AGE_SEC = 60.0
RECENT_FILE_MAX_ITEMS = 6
RECENT_FILE_MAX_AGE_SEC = 180.0
IMAGE_UNBOUND_HINT = (
    "当前消息或引用链未能绑定到可确认的图片；不得从聊天历史猜测图片内容，请让用户重新发送或直接引用原图。"
)


@dataclass
class RecentAttachmentEntry:
    """One attachment seen in a conversation, kept so a later text-only follow-up can find it."""

    attachment: dict[str, Any]
    created_at: float
    sender_id: str
    message_id: str


def looks_like_file_query(text: str) -> bool:
    """Detect a follow-up that points at a file just sent to the group.

    有的平台上群文件是独立一条消息、带不了 @，所以「读一下上面那个」永远是下一条才来。
    只认明确提到文件的说法，别把「看看这个」这种含糊指代也算进来。
    """
    value = str(text or "").strip().lower()
    if not value:
        return False
    keywords = (
        "这个文件", "那个文件", "上面的文件", "刚发的文件", "刚才的文件", "发的文件",
        "这份文件", "那份文件", "文件里", "文件内容", "读一下文件", "看一下文件",
        "这个表格", "这份表格", "这个文档", "这份文档", "附件",
        "json", "csv", "yaml", "yml", "excel", "pdf", "docx", "xlsx", "zip",
        "read the file", "this file", "that file", "attachment",
    )
    return any(keyword in value for keyword in keywords)


def looks_like_image_query(text: str) -> bool:
    """Detect explicit image references without matching generic text requests."""
    value = str(text or "").strip().lower()
    if not value:
        return False
    keywords = (
        "这张图", "那张图", "上图", "原图", "图里", "图中", "看图", "看看图",
        "看一下图", "识图", "读图", "图片", "截图", "照片", "ocr", "表情包",
        "image", "photo", "screenshot",
    )
    return any(keyword in value for keyword in keywords)


def should_fallback_to_recent_attachments(
    *,
    has_attachments: bool,
    input_enabled: bool,
    looks_like_query: bool,
    reply_message_id: Any,
) -> bool:
    """Allow implicit recent-attachment lookup only for non-reply queries.

    引用有自己的消息链，绝不能在这里回退：「再仔细看看图」曾因此拿到无关的旧图。
    """
    return bool(
        not has_attachments
        and input_enabled
        and looks_like_query
        and reply_message_id is None
    )


def source_attachments_from_merged(attachments: Iterable[Any]) -> list[dict[str, Any]]:
    """Copy and de-duplicate attachments used by a merged queued task."""
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for attachment in attachments:
        if not isinstance(attachment, dict):
            continue
        key = (str(attachment.get("type") or ""), str(attachment.get("path") or ""))
        if not key[1] or key in seen:
            continue
        seen.add(key)
        result.append(dict(attachment))
    return result


def select_recent_attachment_entries(
    entries: Iterable[Any],
    *,
    sender_id: str,
    now: float,
    max_age_seconds: float,
    max_items: int,
) -> list[dict[str, Any]]:
    """Select the latest single-message attachment batch from the current sender.

    Never falls back across senders and never combines separate messages. This
    prevents a follow-up such as “再仔细看看图” from silently receiving an older,
    unrelated image. An empty sender key matches nobody: senders without a usable
    identity would otherwise share one bucket.
    """
    if not str(sender_id or ""):
        return []
    eligible = [
        item
        for item in entries
        if str(getattr(item, "sender_id", "") or "") == str(sender_id or "")
        and now - float(getattr(item, "created_at", 0.0) or 0.0) <= max_age_seconds
    ]
    if not eligible or max_items <= 0:
        return []

    latest_message_id = str(getattr(eligible[-1], "message_id", "") or "")
    if latest_message_id:
        eligible = [
            item
            for item in eligible
            if str(getattr(item, "message_id", "") or "") == latest_message_id
        ]
    else:
        eligible = eligible[-1:]

    selected = eligible[-max_items:]
    return [
        dict(getattr(item, "attachment", {}) or {})
        for item in selected
        if isinstance(getattr(item, "attachment", None), dict)
    ]
