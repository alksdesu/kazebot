"""识别一轮消息里涉及哪些人，供按人加载长期记忆使用。

@ 了谁由适配器从平台消息里取出来传进来；别名反查和名册判定也靠调用方注入。
"""
from __future__ import annotations

import re
import time
from collections import OrderedDict
from typing import Any, Callable, Iterable

from platforms.descriptor import CHANNEL_PRIVATE
from platforms.registry import conversation_channel

# 别名由匿名化计数器产生：User + 字母编码（UserA / UserZ / UserAA / UserAF…）。
# 不能用 \b 划边界 —— 中文也是 \w，「他说UserAF很好」里 \b 不成立会漏掉。
# 显式要求两侧不是字母数字，这样 CJK 紧邻也能命中，而 UserA 不会从 UserAF 里切出来。
_ALIAS_RE = re.compile(r"(?<![A-Za-z0-9])(User[A-Z]+)(?![A-Za-z0-9])")

# 显示名太短时在自由文本里搜索会大量误命中（有人叫「明」，「明天」就中了）。
_MIN_DISPLAY_NAME_LEN = 2

# 占位别名不对应任何一个人，进了 subjects 会让 engine 去建一份公共档案。
_PLACEHOLDER_ALIASES = frozenset({"UserUnknown", "AnonUnknown"})
_ANONYMOUS_PREFIX = "Anon"
STICKY_TTL_SEC = 300.0
_STICKY_MAX_CONVERSATIONS = 512


def enrollable_alias(alias: Any) -> bool:
    """这个别名能不能建档。匿名身份核验不了又按天轮换，建档等于把不同人的记忆混进同一份档案。"""
    text = str(alias or "").strip()
    return bool(text) and text not in _PLACEHOLDER_ALIASES and not text.startswith(_ANONYMOUS_PREFIX)


def private_conversation_key(conversation_key: Any) -> str:
    """私聊的会话键原样给回，群聊和认不出的给空串。建档时只有私聊才登记「这个人和 bot 私聊的记忆在哪」。"""
    key = str(conversation_key or "").strip()
    found = conversation_channel(key)
    return key if found is not None and found[1].kind == CHANNEL_PRIVATE else ""


def aliases_in_text(text: str) -> list[str]:
    """Return anonymized user aliases appearing in *text*, in first-seen order."""
    seen: set[str] = set()
    result: list[str] = []
    for match in _ALIAS_RE.finditer(str(text or "")):
        alias = match.group(1)
        if alias not in seen:
            seen.add(alias)
            result.append(alias)
    return result


def display_name_mentions(
    text: str, *, display_names: dict[str, str], exclude: Iterable[str] = (),
) -> list[str]:
    """Return enrolled aliases whose display name literally appears in *text*.

    只对已建档的人做这一步：候选集小，且这些人本来就该被记住。名字越长越可信，
    故按长度降序匹配，短名字让位给包含它的长名字。
    """
    body = str(text or "")
    skip = set(exclude)
    names: dict[str, list[str]] = {}
    for alias, raw_name in display_names.items():
        name = str(raw_name or "").strip()
        if len(name) >= _MIN_DISPLAY_NAME_LEN:
            names.setdefault(name, []).append(alias)
    occupied: list[tuple[int, int]] = []
    result: list[str] = []
    for name in sorted(names, key=len, reverse=True):
        pattern = re.escape(name)
        if name[0].isascii() and (name[0].isalnum() or name[0] == "_"):
            pattern = r"(?<![A-Za-z0-9_])" + pattern
        if name[-1].isascii() and (name[-1].isalnum() or name[-1] == "_"):
            pattern += r"(?![A-Za-z0-9_])"
        matched = False
        for match in re.finditer(pattern, body):
            start, end = match.span()
            if any(start < right and left < end for left, right in occupied):
                continue
            occupied.append((start, end))
            matched = True
        aliases = names[name]
        if matched and len(aliases) == 1 and aliases[0] not in skip:
            result.append(aliases[0])
    return result


def collect_subjects(
    *,
    sender_alias: str,
    anonymized_text: str,
    at_user_ids: Iterable[str] = (),
    alias_of_user_id: Callable[[str], str] | None = None,
    display_names: dict[str, str] | None = None,
) -> list[str]:
    """Return every alias this turn involves, sender first.

    发起人排在最前：预算裁剪时他的档案最该留下。其余按 @ 段、文本里的别名、
    已建档者的显示名依次补充，全程去重并保持顺序稳定。
    """
    subjects: list[str] = []

    def _add(alias: Any) -> None:
        text = str(alias or "").strip()
        if text and text not in _PLACEHOLDER_ALIASES and text not in subjects:
            subjects.append(text)

    _add(sender_alias)
    if alias_of_user_id is not None:
        for user_id in at_user_ids:
            _add(alias_of_user_id(user_id))
    for alias in aliases_in_text(anonymized_text):
        _add(alias)
    if display_names:
        for alias in display_name_mentions(
            anonymized_text, display_names=display_names, exclude=subjects,
        ):
            _add(alias)
    return subjects


class StickySubjects:
    """上一轮涉及的人顺延到下一轮。

    「@张三」的下一轮通常是「他电话多少」，那句里没有任何别名，只看当前这句会整轮召回不到。
    存回去的始终是本轮实际出现的人，不含顺延来的：否则谁进来一次就永久驻留。
    """

    def __init__(self) -> None:
        self._seen: OrderedDict[str, tuple[float, list[str]]] = OrderedDict()

    def carry(self, conversation_key: str, subjects: list[str]) -> list[str]:
        """记下本轮的人，返回本轮连同上一轮顺延下来的。"""
        now = time.monotonic()
        previous_at, previous = self._seen.get(conversation_key, (0.0, []))
        self._seen[conversation_key] = (now, list(subjects))
        self._seen.move_to_end(conversation_key)
        while len(self._seen) > _STICKY_MAX_CONVERSATIONS:
            self._seen.popitem(last=False)
        if now - previous_at > STICKY_TTL_SEC:
            return list(subjects)
        return [*subjects, *(alias for alias in previous if alias not in subjects)]

    def forget(self, conversation_key: str) -> None:
        self._seen.pop(conversation_key, None)
