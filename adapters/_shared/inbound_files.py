"""入站附件的落盘规则：哪些文件收、放在工作区哪里、文件名怎么取。怎么下载各平台自己写。"""
from __future__ import annotations

import contextlib
import os
import re
from pathlib import Path
from types import MappingProxyType
from typing import Iterable, Mapping

from engine.attachments import blocked_file_reject_reason, normalize_extension

REJECT_UNSUPPORTED_TYPE = "unsupported_type"

# 收进来的文件会被转发出去、内容会进提示词，所以按白名单收：不认识的扩展名拒收而不是先存下来。
INBOUND_FILE_ALLOWED_EXTENSIONS: frozenset[str] = frozenset({
    "txt", "md", "markdown", "log", "csv", "tsv", "json", "jsonl", "yaml", "yml",
    "xml", "html", "htm", "css", "ini", "toml", "conf", "cfg", "sql", "srt", "vtt",
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "rtf", "odt", "ods", "odp", "epub",
    "png", "jpg", "jpeg", "gif", "webp", "bmp",
    "mp3", "wav", "flac", "m4a", "aac", "ogg", "opus", "amr",
    "mp4", "mkv", "mov", "webm", "avi",
    "zip", "7z", "rar", "tar", "gz", "tgz", "bz2", "xz", "zst",
    "py", "c", "h", "cpp", "hpp", "cs", "java", "go", "rs", "rb", "php", "lua", "kt",
    "swift", "patch", "diff",
})

IMAGE_EXT_BY_MIME: Mapping[str, str] = MappingProxyType({
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
})

MEDIA_EXT_BY_MIME: Mapping[str, str] = MappingProxyType({
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/webm": ".weba",
    "audio/wav": ".wav",
    "audio/flac": ".flac",
    "audio/mpeg": ".mp3",
    "audio/aac": ".aac",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
})

ATTACHMENTS_ROOT = "data/attachments"
_NAME_MAX_LENGTH = 120
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_NAME_CHARS = re.compile(r"[<>:\"/\\|?*]+")


def inbound_file_reject_reason(name: str, content: bytes = b"", *, extra_allowed: Iterable[str] = ()) -> str:
    """拒收一个入站文件的原因码，收下返回空串：unsupported_type 或 executable_content。

    extra_allowed 只能放宽白名单，解不开被禁的类型：改了扩展名的可执行文件照样被文件头认出来。
    """
    blocked = blocked_file_reject_reason(name, content)
    if blocked:
        return blocked
    ext = normalize_extension(name)
    if not ext:
        return REJECT_UNSUPPORTED_TYPE
    # extra_allowed 是裸扩展名（"ipynb" / ".ipynb"），不是文件名，不能走 normalize_extension。
    extra = {str(item).strip().lower().lstrip(".") for item in extra_allowed} - {""}
    if ext in INBOUND_FILE_ALLOWED_EXTENSIONS or ext in extra:
        return ""
    return REJECT_UNSUPPORTED_TYPE


def attachment_dir(workspace: Path, conversation_key: str) -> Path:
    """一个会话的附件目录。会话键里的冒号换掉：它不能出现在 Windows 的文件名里。"""
    return Path(workspace) / ATTACHMENTS_ROOT / conversation_key.replace(":", "_")


def safe_attachment_name(name: str, default: str = "attachment") -> str:
    """对端给的文件名收拾成能落盘的：去掉目录部分、控制字符和文件系统不认的符号。"""
    raw = Path(str(name or "").replace("\\", "/")).name.strip().strip(". ")
    raw = _CONTROL_CHARS.sub("", raw)
    raw = _UNSAFE_NAME_CHARS.sub("_", raw)
    return (raw or default)[:_NAME_MAX_LENGTH]


def unique_name(name: str = "", *, suffix: str = "") -> str:
    """附件目录里不会撞名的文件名：随机前缀加原名，没有原名时只有随机串和扩展名。"""
    return f"{os.urandom(8).hex()}_{name}" if name else f"{os.urandom(16).hex()}{suffix}"


def write_attachment(path: Path, content: bytes) -> None:
    """写一半失败就删掉，不留半截文件被当成附件。"""
    try:
        path.write_bytes(content)
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise
