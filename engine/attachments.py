"""Attachment handling utilities for multimodal message support.

All image, audio and video data in the system is stored as files under data/attachments/.
Messages reference them via file:// URLs (e.g. file://data/attachments/xxx/yyy.png).
Before sending to the LLM provider, file:// refs are resolved to base64 data URLs.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import mimetypes
import os
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

import config_layout
from providers.base import MEDIA_KINDS, MEDIA_PART, media_kind, media_part, media_part_source
from real_paths import real_path


_logger = logging.getLogger(__name__)

_FILE_SCHEME = "file://"
# 放宽到整个 data/，而不只是 data/attachments/：工具产出的 data/news_raw_*.md、
# data/chat_messages_*.json 也要能当附件传递。
_ALLOWED_DIR = "data"

_MIME_MAP = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
}

# 单图最大 10 MB
_MAX_IMAGE_BYTES = 10 * 1024 * 1024

# Gemini 的内联请求总共 20 MB，base64 之后还要涨三分之一。
MEDIA_INLINE_MAX_BYTES = 14 * 1024 * 1024

# LLM 图片压缩参数
_MAX_LONG_EDGE = 1024
_JPEG_QUALITY = 85

# 没有哪家 provider 收矢量图，发出去整轮请求会 400。压缩层也转不了它——PIL 读不了 SVG。
_UNSENDABLE_IMAGE_MIMES = frozenset({"image/svg+xml"})
# 内部格式只有 image_url；另两种是各家 provider 转换后的写法
IMAGE_PART_TYPES = frozenset({"image_url", "input_image", "image"})
# 超过这个大小只给路径，让模型用 read_file 自己取，别把上下文窗口撑爆。
_TEXT_FILE_MAX_BYTES = 102400  # 100KB

# 平台 CDN 经常返回无意义的 MIME，需要清洗掉以便 fallback 到扩展名猜测
_USELESS_MIMES = frozenset({
    "application/octet-stream",
    "binary/octet-stream",
})


def _sanitize_mime(mime_type: str) -> str:
    """清洗无意义的 MIME 类型，返回空字符串以触发扩展名猜测。"""
    if not mime_type or mime_type.strip() in _USELESS_MIMES:
        return ""
    return mime_type.strip()


def _guess_mime(ext: str) -> str:
    """根据扩展名猜测 MIME。

    已知图片扩展名走 _MIME_MAP；其余走 stdlib mimetypes；
    都猜不出的兜底为 application/octet-stream。
    """
    lower = ext.lower()
    if lower in _MIME_MAP:
        return _MIME_MAP[lower]
    guessed = mimetypes.guess_type(f"file{lower}")[0]
    return guessed or "application/octet-stream"


def _guess_mime_from_path(path: str) -> str:
    """根据路径扩展名猜测 MIME。

    仅用于 LLM 图片 base64 编码场景，未知扩展名仍兜底为 image/png。
    """
    ext = Path(path).suffix.lower()
    return _MIME_MAP.get(ext, "image/png")


# 任何配置都解不开这些：转发出去就是在给恶意软件当中转站。
BLOCKED_FILE_EXTENSIONS: frozenset[str] = frozenset({
    "exe", "com", "scr", "bat", "cmd", "pif", "ps1", "psm1", "psd1", "vbs", "vbe",
    "js", "jse", "wsf", "wsh", "hta", "msi", "msp", "mst", "cpl", "reg", "lnk", "url",
    "dll", "sys", "ocx", "drv", "apk", "jar", "iso", "img", "vhd", "vhdx", "efi",
    "elf", "so", "dylib",
})

# 原生可执行文件的文件头。OLE2（d0cf11e0）故意不在里面：老式 .doc/.xls 也用它。
_EXECUTABLE_MAGIC: tuple[bytes, ...] = (
    b"MZ", b"\x7fELF", b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe",
    b"L\x00\x00\x00\x01\x14\x02\x00",
)


def normalize_extension(name: str) -> str:
    """Trailing extension of a file name, lowercase and without the dot."""
    return Path(str(name or "")).suffix.lower().lstrip(".")


def looks_like_executable(content: bytes) -> bool:
    """True when the header is a native executable or a Windows shortcut."""
    head = bytes(content[:8])
    return any(head.startswith(magic) for magic in _EXECUTABLE_MAGIC)


def blocked_file_reject_reason(name: str, content: bytes = b"") -> str:
    """The always-refused half of every upload gate: blocked extension or executable header.

    Any layer may apply it. The Supervisor's generic upload endpoint enforces only this half;
    platform inbound gates add their own allow-list on top.
    Codes: "unsupported_type", "executable_content".
    """
    if normalize_extension(name) in BLOCKED_FILE_EXTENSIONS:
        return "unsupported_type"
    if looks_like_executable(content):
        return "executable_content"
    return ""


def sniff_image_mime(content: bytes) -> str:
    """Return the image MIME implied by the file header, or "" when it is not a supported image."""
    # Magic numbers only: a mislabeled upload (PDF sent as an image segment) must not reach
    # the provider as base64 image data.
    head = bytes(content[:16])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        return "image/webp"
    if head.startswith(b"BM"):
        return "image/bmp"
    return ""


_MEDIA_MIME_BY_CONTAINER = {
    "audio": {
        "ogg": "audio/ogg", "mp4": "audio/mp4", "webm": "audio/webm", "wav": "audio/wav",
        "flac": "audio/flac", "mpeg": "audio/mpeg", "aac": "audio/aac",
    },
    "video": {"mp4": "video/mp4", "quicktime": "video/quicktime", "webm": "video/webm"},
}


def _media_container(head: bytes) -> str:
    if head.startswith(b"OggS"):
        return "ogg"
    if head[4:8] == b"ftyp":
        return "quicktime" if head[8:12] == b"qt  " else "mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        return "wav"
    if head.startswith(b"fLaC"):
        return "flac"
    if head.startswith(b"ID3"):
        return "mpeg"
    # 帧同步字：十一个 1 打头的是 MPEG 音频，其中 layer 两位全 0 的是 ADTS 封装的 AAC。
    if len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0:
        return "aac" if head[1] & 0xF6 == 0xF0 else "mpeg"
    return ""


def sniff_media_mime(content: bytes, kind: str) -> str:
    """文件头认出的容器配上它该是 audio 还是 video，给出 MIME；认不出、或者这个容器装不了这一类，给空串。

    同一个容器两类都装得下（ogg、mp4、webm），光看文件头分不出来，所以类别由调用方说。
    """
    return _MEDIA_MIME_BY_CONTAINER.get(kind, {}).get(_media_container(bytes(content[:16])), "")


def _looks_like_svg(data: bytes) -> bool:
    """SVG 是文本，sniff_image_mime 认不出它。

    那个函数不该认：它的调用方靠「认不出就拒收」把非图片挡在附件之外，
    SVG 一旦被认成图片就会当附件收下来，再一路走到 provider 那里 400。
    """
    return b"<svg" in data[:1024].lower()


def _decode_text_file(raw: bytes) -> str | None:
    """把附件字节解成文本；判定为二进制时返回 None。

    NUL 字节是最省事的二进制信号，剩下的交给严格 UTF-8 解码（不吞错）来判。
    """
    if 0 in raw:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _read_text_head(path: Path) -> tuple[bytes, int]:
    """文本附件开头至多 _TEXT_FILE_MAX_BYTES + 1 字节，和按它算的文件大小。

    stat 之后文件还可能被写大：多读的那一个字节用来认出超了上限，不把整份读进内存。
    """
    with path.open("rb") as stream:
        head = stream.read(_TEXT_FILE_MAX_BYTES + 1)
        if len(head) <= _TEXT_FILE_MAX_BYTES:
            return head, len(head)
        return head, max(len(head), os.fstat(stream.fileno()).st_size)


def is_allowed_attachment_path(rel_path: str) -> bool:
    """附件只能是工作区 data/ 下的相对路径。

    带 .. 段的一律拒绝：只看前缀的话 data/../ 能绕到工作区任何地方，多实例部署下连别的实例都够得着。
    """
    parts = PurePosixPath(rel_path.replace("\\", "/").lstrip("/")).parts
    return len(parts) > 1 and parts[0] == _ALLOWED_DIR and ".." not in parts


def resolve_attachment_file(workspace_root: Path, rel_path: str) -> Path | None:
    """附件读盘前的唯一一道门：路径写法在 data/ 下，解析到底也还在 data/ 下的现成文件。

    共享表情包库经受信链接认回 data/stickers；data/ 里随手建的软链指到别处一律不认。
    """
    if not is_allowed_attachment_path(rel_path):
        return None
    try:
        resolved = real_path(Path(workspace_root) / rel_path)
    except (OSError, RuntimeError):
        return None
    logical = config_layout.workspace_logical_path(workspace_root, resolved)
    if logical is None or not is_allowed_attachment_path(logical):
        return None
    return resolved if resolved.is_file() else None


def payload_attachments(payload: Any) -> list[Any]:
    """工具或子节点结果里的附件列表：新格式在 data.attachments，旧格式在顶层。"""
    if not isinstance(payload, dict):
        return []
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    nested = data.get("attachments") if isinstance(data.get("attachments"), list) else []
    legacy = payload.get("attachments") if isinstance(payload.get("attachments"), list) else []
    return list(nested or legacy)


def screen_attachments(workspace_root: Path, attachments: list[Any]) -> list[dict[str, Any]]:
    """工具产出的附件进上下文、外发之前过同一道门，过不去的丢掉。"""
    kept: list[dict[str, Any]] = []
    refused: list[str] = []
    for attachment in attachments:
        path = str(attachment.get("path") or "").strip() if isinstance(attachment, dict) else ""
        if path and resolve_attachment_file(workspace_root, path) is not None:
            kept.append(attachment)
        else:
            refused.append(path or repr(attachment)[:120])
    if refused:
        _logger.warning("dropped tool attachments outside data/ or missing: %s", refused)
    return kept


def save_attachment(
    workspace_root: Path,
    session_id: str,
    data_bytes: bytes,
    *,
    filename: str = "",
    mime_type: str = "",
) -> dict[str, Any]:
    """Save attachment bytes to data/attachments/{session_id}/. Returns attachment dict."""
    # 清洗无意义的 MIME（如平台 CDN 返回的 application/octet-stream）
    mime_type = _sanitize_mime(mime_type)

    sid = (session_id or "unknown").strip() or "unknown"
    d = workspace_root / "data" / "attachments" / sid
    d.mkdir(parents=True, exist_ok=True)

    ext = ""
    if filename:
        ext = Path(filename).suffix.lower()
    if not ext and mime_type:
        ext = mimetypes.guess_extension(mime_type) or ""
    if not ext:
        ext = ".bin"

    name = f"{uuid.uuid4().hex}{ext}"
    p = d / name
    p.write_bytes(data_bytes)

    rel = p.relative_to(workspace_root).as_posix()
    detected_mime = mime_type or _guess_mime(ext)
    return {
        "type": "image" if detected_mime.startswith("image/") else "file",
        "path": rel,
        "mime_type": detected_mime,
        "name": filename or name,
    }


def _media_attachment_part(att: dict[str, Any], path: str, kind: str) -> dict[str, Any]:
    """音视频附件的内容块。MIME 和声明的类别对不上的只留一行引用，不当本体发。"""
    mime = _sanitize_mime(str(att.get("mime_type") or "")) or _guess_mime(Path(path).suffix)
    if media_kind(mime) != kind:
        return {"type": "text", "text": f"[Attached {kind}: {att.get('name') or Path(path).name} | path: {path}]"}
    return media_part(f"{_FILE_SCHEME}{path}", mime)


def attachments_to_content_parts(
    attachments: list[dict[str, Any]],
    workspace_root: Path | None = None,  # [2026-04-22] 用于解析文本文件的完整路径并读取内容
) -> list[dict[str, Any]]:
    """Convert attachment dicts to OpenAI multimodal content parts.

    Images, audio and video use file:// references (resolved to base64 later by prepare_messages_for_llm).
    Text files (<=100KB) are read and injected inline; larger files get metadata-only reference.
    Only paths under data/ are accepted.
    """
    parts: list[dict[str, Any]] = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        path = str(att.get("path") or "").strip()
        if not path:
            continue
        if not is_allowed_attachment_path(path):
            continue

        att_type = str(att.get("type") or "").strip()

        if att_type in MEDIA_KINDS:
            parts.append(_media_attachment_part(att, path, att_type))
            continue

        # 小文件直接注入正文，省一轮 read_file；超过 100KB 只给路径，免得撑爆上下文。
        if att_type == "file":
            name = att.get("name") or Path(path).name
            mime = att.get("mime_type") or "text/plain"
            metadata = f"[Attached file: {name} | type: {mime} | path: {path}]"

            if workspace_root is not None:
                full_path = resolve_attachment_file(workspace_root, path)
                if full_path is None:
                    parts.append({
                        "type": "text",
                        "text": f"{metadata}\n(File not found or not readable.)",
                    })
                    continue
                try:
                    file_size = full_path.stat().st_size
                    head = b""
                    if file_size <= _TEXT_FILE_MAX_BYTES:
                        head, file_size = _read_text_head(full_path)
                    if file_size <= _TEXT_FILE_MAX_BYTES:
                        # 入站白名单放行 pdf/docx/zip 等二进制格式，errors="replace" 会把它们
                        # 解成满屏替换字符灌进 prompt。判不出文本就只给路径，与 read_file
                        # 的处理保持一致（它遇到二进制也是只报类型、不给内容）。
                        decoded = _decode_text_file(head)
                        if decoded is None:
                            parts.append({
                                "type": "text",
                                "text": (
                                    f"{metadata}\n"
                                    f"(Binary file, {file_size / 1024:.1f}KB. Not injected as "
                                    f"text — use read_file or a dedicated parser.)"
                                ),
                            })
                        else:
                            parts.append({
                                "type": "text",
                                "text": f"{metadata}\n---\n{decoded}\n---",
                            })
                    else:
                        # 大文件：metadata-only + 大小提示
                        size_kb = file_size / 1024
                        parts.append({
                            "type": "text",
                            "text": (
                                f"{metadata}\n"
                                f"(File too large to inject: {size_kb:.1f}KB > 100KB limit. "
                                f"Use read_file to inspect content.)"
                            ),
                        })
                except Exception as exc:
                    _logger.warning("failed to read attached file %s: %s", path, exc)
                    # 异常原文带着绝对路径，不给模型看
                    parts.append({
                        "type": "text",
                        "text": (
                            f"{metadata}\n"
                            f"(Failed to read file content: {type(exc).__name__})"
                        ),
                    })
            else:
                # 没有 workspace_root，退回 metadata-only 行为
                parts.append({
                    "type": "text",
                    "text": metadata,
                })
            continue

        # Images: create file:// reference for later resolution
        url = f"{_FILE_SCHEME}{path}"
        parts.append({
            "type": "image_url",
            "image_url": {"url": url},
        })
    return parts


def build_multimodal_content(
    text: str,
    attachments: list[dict[str, Any]],
    workspace_root: Path | None = None,
) -> list[dict[str, Any]] | str:
    """Build multimodal content for a message. Returns plain str if no attachment parts."""
    att_parts = attachments_to_content_parts(attachments, workspace_root=workspace_root)
    if not att_parts:
        return text
    # 路径跟在正文后面：模型之后要再打开这些文件，得知道它们在哪。
    paths: dict[str, list[str]] = {}
    for a in attachments:
        kind = str(a.get("type", "")).strip()
        if kind != "file" and a.get("path"):
            paths.setdefault(kind if kind in MEDIA_KINDS else "images", []).append(str(a["path"]))
    _annotated = text + "".join(f"\n[Attached {label}: {', '.join(found)}]" for label, found in paths.items())
    parts: list[dict[str, Any]] = [{"type": "text", "text": _annotated}]
    parts.extend(att_parts)
    return parts


async def abuild_multimodal_content(
    text: str,
    attachments: list[dict[str, Any]] | None,
    workspace_root: Path | None = None,
) -> list[dict[str, Any]] | str:
    """协程里用的 build_multimodal_content：读文本附件是阻塞 I/O，放到线程里；没有附件原样给回 text。"""
    if not attachments:
        return text
    return await asyncio.to_thread(build_multimodal_content, text, attachments, workspace_root=workspace_root)


def _is_image_part(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") in IMAGE_PART_TYPES


def _is_media_part(part: Any) -> bool:
    return isinstance(part, dict) and part.get("type") == MEDIA_PART


def _without_image_parts(content: list[Any], placeholder: str) -> list[Any] | str:
    """剥掉图片块；剥空了给占位文本，只剩一段文字就展平成字符串。"""
    kept = [part for part in content if not _is_image_part(part)]
    if not kept:
        return placeholder
    if len(kept) == 1 and isinstance(kept[0], dict) and kept[0].get("type") == "text":
        return kept[0].get("text", "")
    return kept


def contains_image_blocks(messages: list[dict[str, Any]]) -> bool:
    return any(
        isinstance(message.get("content"), list) and any(_is_image_part(part) for part in message["content"])
        for message in messages
    )


def strip_image_blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """发给收不了图的模型之前剥掉全部图片块，原列表不动。"""
    result: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list) and any(_is_image_part(part) for part in content):
            message = {**message, "content": _without_image_parts(content, "[image content removed]")}
        result.append(message)
    return result


def _media_note(part: Any) -> dict[str, Any]:
    url, mime = media_part_source(part)
    kind = media_kind(mime) or "media"
    where = f" | path: {url[len(_FILE_SCHEME):]}" if url.startswith(_FILE_SCHEME) else ""
    return {"type": "text", "text": f"[Attached {kind} not sent: this model's request format takes no {kind}{where}]"}


def describe_media_blocks(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """发给不收音视频的请求格式之前，把音视频块换成一行说明，原列表不动。"""
    result: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list) and any(_is_media_part(part) for part in content):
            message = {**message, "content": [_media_note(part) if _is_media_part(part) else part for part in content]}
        result.append(message)
    return result


def _strip_image_parts_for_assistant(content: list[dict[str, Any]]) -> list[dict[str, Any]] | str:
    """Claude API 不收带图片块的 assistant turn（'image' blocks are not permitted within assistant turns）。"""
    return _without_image_parts(content, "[image attachment]")


def prepare_messages_for_llm(
    messages: list[dict[str, Any]],
    workspace_root: Path,
) -> list[dict[str, Any]]:
    """Return a copy of messages with file:// image, audio and video refs resolved to base64 data URLs.

    Also strips image blocks from assistant messages (Claude API restriction).

    Uses a per-call cache keyed by relative path to avoid re-encoding the same
    image file multiple times within a single invocation.
    """
    cache: dict[str, str | None] = {}
    result: list[dict[str, Any]] = []
    for msg in messages:
        # [2026-05-01] Keep _meta until the provider layer runs. Native
        # providers, especially OpenAI Responses, need provider metadata to
        # round-trip raw output/reasoning items and rebuild native tool history.
        # Other transient internal flags are still removed here; providers are
        # responsible for never copying _meta into the final API payload.
        if any(k.startswith("_") and k != "_meta" for k in msg):
            msg = {k: v for k, v in msg.items() if not k.startswith("_") or k == "_meta"}

        content = msg.get("content")
        role = msg.get("role", "")

        if not isinstance(content, list):
            result.append(msg)
            continue

        # --- assistant 消息：剥掉所有 image_url 部分 ---
        if role == "assistant":
            has_image = any(_is_image_part(p) for p in content)
            if has_image:
                new_msg = dict(msg)
                new_msg["content"] = _strip_image_parts_for_assistant(content)
                result.append(new_msg)
                _logger.debug("stripped image blocks from assistant message")
                continue
            # assistant 消息没有 image_url，正常处理
            result.append(msg)
            continue

        if not any(_file_backed(part) for part in content):
            result.append(msg)
            continue

        new_msg = dict(msg)
        new_msg["content"] = [
            _resolved_part(part, _file_backed(part), workspace_root, cache) if _file_backed(part) else part
            for part in content
        ]
        result.append(new_msg)

    return result


def _file_backed(part: Any) -> str:
    """这个内容块引用的 file:// 地址；不是文件引用给空串。"""
    if isinstance(part, dict) and part.get("type") == "image_url" and isinstance(part.get("image_url"), dict):
        url = str(part["image_url"].get("url", ""))
    else:
        url = media_part_source(part)[0]
    return url if url.startswith(_FILE_SCHEME) else ""


def _resolved_part(
    part: dict[str, Any], url: str, workspace_root: Path, cache: dict[str, str | None],
) -> dict[str, Any]:
    """file:// 引用换成带本体的块。读不出来换成一句占位：原样留着 file:// 接口会报错，悄悄丢掉模型又不知道这里有过东西。"""
    rel_path = url[len(_FILE_SCHEME):]
    mime = media_part_source(part)[1]
    if rel_path not in cache:
        cache[rel_path] = (
            _resolve_media_url(url, mime, workspace_root) if _is_media_part(part)
            else _resolve_file_url(url, workspace_root)
        )
    resolved = cache[rel_path]
    if not resolved:
        _logger.warning("attachment resolve failed, injecting placeholder: %s", rel_path)
        label = (media_kind(mime) or "media").capitalize() if _is_media_part(part) else "Image"
        return {"type": "text", "text": f"[{label} unavailable]"}
    if _is_media_part(part):
        return media_part(resolved, mime)
    return {"type": "image_url", "image_url": {"url": resolved}}


def _compress_image_for_llm(data: bytes, mime: str) -> tuple[bytes, str]:
    """Compress / resize an image for LLM consumption.

    - GIF: extract first frame
    - Long edge > _MAX_LONG_EDGE: resize proportionally
    - Convert to JPEG
    Returns (compressed_bytes, mime_type).
    """
    try:
        from PIL import Image as _PILImage

        img = _PILImage.open(io.BytesIO(data))

        # GIF / animated: take first frame only
        if getattr(img, "is_animated", False) or img.format == "GIF":
            img.seek(0)

        # Convert to RGB (handle RGBA / palette transparency / etc.)
        if img.mode != "RGB":
            if "A" in img.mode or (img.mode == "P" and "transparency" in img.info):
                img = img.convert("RGBA")
                bg = _PILImage.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[3])
                img = bg
            else:
                img = img.convert("RGB")

        # Resize if long edge exceeds limit
        w, h = img.size
        long_edge = max(w, h)
        if long_edge > _MAX_LONG_EDGE:
            scale = _MAX_LONG_EDGE / long_edge
            img = img.resize((int(w * scale), int(h * scale)), _PILImage.LANCZOS)

        # Encode as JPEG
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=_JPEG_QUALITY, optimize=True)
        result = buf.getvalue()

        # If still huge, progressively lower quality
        if len(result) > _MAX_IMAGE_BYTES:
            for q in (70, 50, 30):
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=q, optimize=True)
                result = buf.getvalue()
                if len(result) <= _MAX_IMAGE_BYTES:
                    break

        _logger.debug(
            "image compressed: %d -> %d bytes, %dx%d",
            len(data), len(result), img.size[0], img.size[1],
        )
        return result, "image/jpeg"
    except Exception as e:
        _logger.warning("image compression failed, skipping image: %s", e)
        return b"", mime


def _resolve_file_url(url: str, workspace_root: Path) -> str | None:
    """Resolve a file:// URL to a data: base64 URL.

    Images are automatically compressed / resized for LLM consumption.
    """
    rel_path = url[len(_FILE_SCHEME):]
    p = resolve_attachment_file(workspace_root, rel_path)
    if p is None:
        return None

    try:
        data = p.read_bytes()
    except Exception:
        return None

    # 文件头优先：附件名是用户给的，.png 里装着别的东西是常事。认不出才退回扩展名。
    sniffed = sniff_image_mime(data) or ("image/svg+xml" if _looks_like_svg(data) else "")
    mime = sniffed or _guess_mime_from_path(rel_path)

    if mime in _UNSENDABLE_IMAGE_MIMES:
        _logger.warning("image format no provider accepts, skipping: %s (%s)", rel_path, mime)
        return None

    if mime.startswith("image/"):
        data, mime = _compress_image_for_llm(data, mime)

    if not data:
        _logger.warning("image compression returned empty data, skipping: %s", rel_path)
        return None

    if len(data) > _MAX_IMAGE_BYTES:
        _logger.warning(
            "image too large after compression (%d bytes), skipping: %s",
            len(data), rel_path,
        )
        return None

    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _resolve_media_url(url: str, mime: str, workspace_root: Path) -> str | None:
    """音视频的 file:// 地址读成 data URL。不在 data/ 下、读不了、空的或者超过内联上限都给 None。"""
    rel_path = url[len(_FILE_SCHEME):]
    path = resolve_attachment_file(workspace_root, rel_path)
    if path is None or not media_kind(mime):
        return None
    try:
        # 先看大小再读：上限之外的文件不值得整份进内存。
        oversized = path.stat().st_size > MEDIA_INLINE_MAX_BYTES
        data = b"" if oversized else path.read_bytes()
    except OSError:
        return None
    if oversized or len(data) > MEDIA_INLINE_MAX_BYTES:
        _logger.warning("media too large to send inline, skipping: %s", rel_path)
        return None
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}" if data else None
