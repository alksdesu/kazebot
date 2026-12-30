"""不经过模型的指令怎么写：引导斜杠加别名，后面跟哪种尾参。"""
from __future__ import annotations

import re

# 指令一律 / 开头：裸词会把「画图软件推荐哪个」这类日常句子当指令截胡。
# 全角 ／ 一并收：中文输入法下打出来的是另一个码位，用户看不出区别。
PREFIX = r"[/／]"
_SLASHES = "/／"

# 尾参形态。指令只在这里分叉，别名表各自维护。
NO_ARG = r"\s*$"
OPT_COUNT = r"(?:\s+(\d+))?\s*$"
ONE_ARG = r"\s+(.+?)\s*$"
TWO_ARGS = r"\s+(\S+)\s+(.+?)\s*$"
# 吞掉剩余全部内容。中文别名后面常常不带空格（/生图画只猫），所以不能要求词边界；
# 代价是同一个词打头的短别名会吃掉长别名，要靠分派顺序里长的先判。
REST = r"\s*(.*)$"


def command_re(aliases: tuple[str, ...], tail: str = NO_ARG) -> "re.Pattern[str]":
    """把别名表编成「/别名 + 尾参」的指令正则。"""
    body = "|".join(re.escape(alias) for alias in aliases)
    return re.compile(rf"^{PREFIX}(?:{body}){tail}", re.IGNORECASE)


def looks_like_command(text: str) -> bool:
    return str(text or "").lstrip().startswith(tuple(_SLASHES))


def strip_prefix(text: str) -> str:
    """剥掉引导斜杠交给集合式指令解析；不是指令返回空串。

    首段里再出现斜杠的一律不认：群里贴 /var/log/x 这类路径很常见，
    而开了前缀触发信号之后它们照样会走到指令链上来。
    """
    raw = str(text or "").strip()
    if not raw or raw[0] not in _SLASHES:
        return ""
    body = raw[1:].lstrip()
    head = body.split(None, 1)[0] if body else ""
    if not head or any(slash in head for slash in _SLASHES):
        return ""
    return body
