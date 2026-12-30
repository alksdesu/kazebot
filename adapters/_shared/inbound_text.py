"""交给入口节点的入站文本：群聊记录块、引用块、身份块、指令行和尾句的写法。内容各平台自己取，块名和行格式共用。"""
from __future__ import annotations

import datetime as dt
import re
import time
from typing import Iterable, Mapping

from .history_window import PendingHistory

# 提示词里的「当前时间」按东八区写，定时任务的说明也按这个时区解释。
CST = dt.timezone(dt.timedelta(hours=8))

HISTORY_HEADING = "【群聊上下文记录】"
QUOTE_HEADING = "【当前消息引用】"
IDENTITY_HEADING = "【当前用户身份】"
REQUEST_HEADING = "【当前用户指令】"
REPLY_REQUEST = "请根据以上上下文，执行当前用户的指令并给出回复。"
# 只说「没人叫你」：字数和交付方式由 engine 在同一条消息末尾补上，这里再写会和它打架。
INTERJECT_REQUEST = "没人叫你，这是你在群里看到的一句。想搭话就自然接一句短的。"
UNKNOWN_NAME = "未知成员"
BOT_NAME = "Bot"

_NAME_MAX_LENGTH = 32
_WHITESPACE = re.compile(r"\s+")
_CORRECTION = re.compile(r"^(?:更正|纠正|刚才(?:说|写)错|不对[,，]|不是.+[，,])")
_APPENDED_HEADING = "排队期间追加消息"
_CORRECTION_HEADING = "同一用户更正此前输入，以这条更正为准；已完成的外部操作不能据此假定已撤销"


def format_hhmm(timestamp: float | None = None) -> str:
    """秒级时间戳写成 HH:MM；给不出时间就用现在。"""
    try:
        return dt.datetime.fromtimestamp(float(timestamp or time.time()), CST).strftime("%H:%M")
    except (OverflowError, OSError, TypeError, ValueError):
        return dt.datetime.now(CST).strftime("%H:%M")


def now_line(now: float | None = None) -> str:
    stamp = dt.datetime.fromtimestamp(time.time() if now is None else now, CST)
    return f"当前时间: {stamp.strftime('%Y-%m-%d %H:%M')} CST"


def compact_text(text: str, limit: int) -> str:
    """压成一行并截到 limit 个字：历史里每条都带全文，几轮下来上下文就被旧消息占满。"""
    flat = _WHITESPACE.sub(" ", text or "").strip()
    return f"{flat[:limit]}…" if len(flat) > limit else flat


def sanitize_name(name: str, max_len: int = _NAME_MAX_LENGTH) -> str:
    """显示名里的换行和方括号换掉：它们会被读成另一行、另一个标记。"""
    flat = (name or "").replace("\n", " ").replace("\r", " ").replace("[", "(").replace("]", ")").strip()
    return f"{flat[:max_len]}…" if len(flat) > max_len else (flat or UNKNOWN_NAME)


def history_line(*, timestamp: float | None, name: str, alias: str, text: str) -> str:
    """群聊记录里别人说的一行。name、alias、text 都得是匿名化之后的。"""
    return f"[{format_hhmm(timestamp)}] {name}({alias}): {text}"


def bot_history_line(text: str, *, timestamp: float | None = None) -> str:
    return f"[{format_hhmm(timestamp)}] {BOT_NAME}: {text}"


def request_line(name: str, alias: str, text: str) -> str:
    """指令块里的那一行：显示名（别名）: 原话，三样都已匿名。"""
    return f"{name}（{alias}）: {text}"


def quote_block(quoted: str) -> list[str]:
    return [QUOTE_HEADING, quoted] if quoted else []


_PROFILE_NOTE_MAX_CHARS = 80


def identity_lines(
    *,
    alias: str,
    display_name: str,
    is_admin: bool,
    profile: Mapping[str, str] | None = None,
    anonymous: bool = False,
) -> list[str]:
    """模型看到的发话人身份。权限由 platform_auth 判，这里只是让它知道在跟谁说话。

    profile 是运营者给这个人写的资料（称呼、头衔、备注），只管怎么称呼他。
    """
    profile = profile or {}
    lines = [
        f"稳定用户标识: {alias}",
        f"显示名: {sanitize_name(display_name)}",
        # 标识排在显示名前面、历史里又每行都跟着，模型很容易拿它当称呼；而 @ 标记确实要用它，不能一概禁。
        f"称呼规则: 说到这个人时用显示名，{alias} 只在 [at:{alias}] 里用，不要写进正文",
    ]
    address_as = str(profile.get("address_as") or "").strip()
    if address_as:
        lines.append(f"称呼要求: 请称呼该用户为「{sanitize_name(address_as)}」")
    title = str(profile.get("title") or "").strip()
    if title:
        lines.append(f"身份标签: {sanitize_name(title)}")
    note = str(profile.get("note") or "").strip()
    if note:
        lines.append(f"称呼/语气备注: {sanitize_name(note, max_len=_PROFILE_NOTE_MAX_CHARS)}")
    lines.append(f"Clonoth 管理员: {'是' if is_admin and not anonymous else '否'}")
    lines.append("权限说明: 管理员权限仅由系统配置判定，以上称呼配置不授予任何权限。")
    if anonymous:
        lines.append("身份说明: 群匿名消息，发送者身份无法核验")
    return lines


def history_block(pending: PendingHistory, *, exclude_seq: int = 0) -> list[str]:
    """这一轮要补给模型的群聊记录。exclude_seq 是触发的那条，它由指令块带出，不再进这里。"""
    lines = [HISTORY_HEADING]
    if pending.lost > 0:
        # 不说这一句，模型会把中间断掉的一段群聊当成连续的。
        lines.append(f"（此前 {pending.lost} 条群消息超出缓存上限，未包含在内）")
    fresh = [line.text for line in pending.lines if line.seq != exclude_seq]
    if fresh:
        lines.extend(fresh)
    elif pending.lost <= 0:
        # 带过历史却没有新行，和这个群从没说过话是两回事。
        lines.append("（无新消息）" if pending.watermark >= 0 else "（暂无）")
    return lines


def compose(
    *,
    history: Iterable[str] = (),
    quote: Iterable[str] = (),
    identity: Iterable[str],
    request: str,
    ambient: bool = False,
    now: float | None = None,
) -> str:
    """把各块拼成一条入站文本。私聊没有群聊记录块；ambient 是没人叫 bot、由它自己决定接不接的那种。"""
    parts: list[str] = []
    for block in (list(history), list(quote)):
        if block:
            parts.extend([*block, ""])
    parts.extend([
        now_line(now),
        IDENTITY_HEADING,
        *identity,
        "",
        REQUEST_HEADING,
        request,
        "",
        INTERJECT_REQUEST if ambient else REPLY_REQUEST,
    ])
    return "\n".join(parts)


def merge_segment(quote: Iterable[str], request: str) -> str:
    """并进前一条时接在后面的那段：这条自己的引用块和指令行。群历史和身份块前一条已经带过。"""
    quote = list(quote)
    return "\n".join([*quote, *([""] if quote else []), request])


def appended(user_text: str, segment: str) -> str:
    """同一个人接着发的一条接到前一条正文后面的样子。开头像在改口的，告诉模型以这条为准。"""
    heading = _CORRECTION_HEADING if _CORRECTION.match(user_text.strip()) else _APPENDED_HEADING
    return f"【{heading}】\n{segment}"


def as_direct_request(text: str) -> str:
    """插话那条并进了正式请求：最后那句换回执行指令。"""
    head, found, tail = text.rpartition(INTERJECT_REQUEST)
    return f"{head}{REPLY_REQUEST}{tail}" if found else text
