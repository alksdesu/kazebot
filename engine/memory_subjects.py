"""按人记忆的建档名册：只有主动找过 bot 的人才拥有记忆档案。

适配层（bot.py 进程）在有人主动 @ / 回复 / 私聊时登记，engine worker 读它来判断
某个 subject 能不能落到 data/memory/user_<alias>/。名册与匿名别名同层，不含真实
QQ 号，因此可以安全地被 engine 读到。
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from engine.memory_namespace import conversation_namespace, is_memory_namespace, is_valid_subject
from file_lock import exclusive_lock

log = logging.getLogger(__name__)

_ROSTER_FILENAME = "memory_subjects.json"


def roster_path(workspace_root: Path) -> Path:
    return Path(workspace_root) / "data" / _ROSTER_FILENAME


def _roster_lock_path(workspace_root: Path) -> Path:
    path = roster_path(workspace_root)
    return path.with_name(f"{path.name}.lock")


def load_roster(workspace_root: Path) -> dict[str, dict[str, Any]]:
    """Return the enrolled subjects, or an empty mapping when nobody qualifies yet."""
    path = roster_path(workspace_root)
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as read_error:
        # 名册损坏时按「没人建档」处理：宁可不加载记忆，也不要凭一份坏数据乱写档案。
        log.warning("memory subject roster unreadable: %s", read_error)
        return {}
    subjects = data.get("subjects") if isinstance(data, dict) else None
    if not isinstance(subjects, dict):
        return {}
    return {
        str(key): value for key, value in subjects.items()
        if is_valid_subject(key) and isinstance(value, dict)
    }


def enrolled_subjects(workspace_root: Path) -> set[str]:
    return set(load_roster(workspace_root))


def is_enrolled(workspace_root: Path, subject: Any) -> bool:
    text = str(subject or "").strip()
    return is_valid_subject(text) and text in enrolled_subjects(workspace_root)


_DISPLAY_NAME_MAX_LEN = 64


def _clean_display_name(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    # 名片能塞换行和控制字符，落进名册后会污染后续的字面匹配。
    text = "".join(ch for ch in text if ch.isprintable())
    return text.strip()[:_DISPLAY_NAME_MAX_LEN]


def subject_display_names(workspace_root: Path) -> dict[str, str]:
    """已建档者最近一次露面时用的显示名。同名者一并剔除。

    重名时无法判断文本里说的是谁，认错人会把别人的档案念出来，比认不出更糟。
    """
    names: dict[str, str] = {}
    for alias, entry in load_roster(workspace_root).items():
        display = _clean_display_name(entry.get("display_name"))
        if display:
            names[alias] = display
    duplicated = {
        name for name in names.values()
        if sum(1 for other in names.values() if other == name) > 1
    }
    return {alias: name for alias, name in names.items() if name not in duplicated}


_PRIVATE_NAMESPACE = "private_namespace"


def private_namespace_of(entry: Any) -> str:
    """名册里记着的这个人和 bot 私聊的记忆目录，没记过是空串。"""
    text = str(entry.get(_PRIVATE_NAMESPACE) or "").strip() if isinstance(entry, dict) else ""
    return text if is_memory_namespace(text) else ""


def private_partner(roster: dict[str, dict[str, Any]], namespace: Any) -> str:
    """这个记忆目录是谁和 bot 的私聊，不是谁的私聊就给空串。"""
    text = str(namespace or "").strip()
    if not text:
        return ""
    return next((alias for alias, entry in roster.items() if private_namespace_of(entry) == text), "")


def record_interaction(
    workspace_root: Path, subject: str, *, now: str = "", display_name: Any = "", private_conversation: Any = "",
) -> bool:
    """Enroll *subject* on a direct interaction and return whether the file changed.

    只在本人主动找 bot 时调用 —— bot 因关键词或随机回复插话不算，否则群一活跃
    所有人迟早都会被建档，「只有交互过的人才有档案」这条门槛就废了。
    private_conversation 是这次私聊的会话键，群里的互动不给：跨渠道认人之后，靠它找到这个人在别的渠道上的私聊记忆。
    """
    text = str(subject or "").strip()
    if not is_valid_subject(text):
        return False
    stamp = now or datetime.now(timezone.utc).isoformat()
    display = _clean_display_name(display_name)
    private = conversation_namespace(private_conversation)
    try:
        # 各平台各一个进程往这一份名册里登记，进程内的锁管不到别的进程，会冲掉别人刚登记的人。
        with exclusive_lock(_roster_lock_path(workspace_root)):
            roster = load_roster(workspace_root)
            entry = roster.get(text)
            if entry is None:
                roster[text] = {"first_seen": stamp, "last_seen": stamp, "interactions": 1}
                entry = roster[text]
            else:
                entry["last_seen"] = stamp
                entry["interactions"] = int(entry.get("interactions") or 0) + 1
            # 改了名就跟着改：认人靠的是他现在用的名字，不是第一次见到的那个。
            if display:
                entry["display_name"] = display
            if private:
                entry[_PRIVATE_NAMESPACE] = private
            _write_roster(roster_path(workspace_root), roster)
    except Exception as write_error:
        log.warning("memory subject roster write failed: %s", write_error)
        return False
    return True


def record_private_namespace(workspace_root: Path, subject: str, namespace: str) -> bool:
    """给一个已经建档的人补记他和 bot 私聊的记忆目录，返回名册变了没有。

    升级时离线补用：加这个字段之前就私聊过、之后没再来的人，光靠 record_interaction 等不到。
    """
    if not is_memory_namespace(namespace):
        return False
    with exclusive_lock(_roster_lock_path(workspace_root)):
        roster = load_roster(workspace_root)
        entry = roster.get(str(subject or "").strip())
        if entry is None or private_namespace_of(entry) == namespace:
            return False
        entry[_PRIVATE_NAMESPACE] = namespace
        _write_roster(roster_path(workspace_root), roster)
    return True


def merge_subject(workspace_root: Path, retired: str, into: str) -> bool:
    """把 retired 的建档并进 into，再删掉 retired，返回名册变了没有。

    绑定身份时用：一个人在新平台上先被发了新别名，改接回原来的别名以后，新别名不再指向任何人。
    次数相加，第一次见面取早的，最近一次和显示名取晚的那份。
    """
    retired, into = str(retired or "").strip(), str(into or "").strip()
    if not is_valid_subject(retired) or not is_valid_subject(into) or retired == into:
        raise ValueError(f"cannot merge subject {retired!r} into {into!r}")
    with exclusive_lock(_roster_lock_path(workspace_root)):
        roster = load_roster(workspace_root)
        entry = roster.pop(retired, None)
        if entry is None:
            return False
        kept = roster.get(into)
        roster[into] = entry if kept is None else _merged_entry(kept, entry)
        _write_roster(roster_path(workspace_root), roster)
    return True


def _merged_entry(kept: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    merged = {**kept, "interactions": _count(kept.get("interactions")) + _count(other.get("interactions"))}
    firsts = [str(stamp) for stamp in (kept.get("first_seen"), other.get("first_seen")) if stamp]
    if firsts:
        merged["first_seen"] = min(firsts)
    # 时间戳都是 UTC 的 isoformat，按字符串比就是按时间比。
    latest = other if str(other.get("last_seen") or "") > str(kept.get("last_seen") or "") else kept
    if latest.get("last_seen"):
        merged["last_seen"] = latest["last_seen"]
    display = next((
        name for name in (_clean_display_name(entry.get("display_name")) for entry in (latest, kept, other)) if name
    ), "")
    if display:
        merged["display_name"] = display
    private = private_namespace_of(kept) or private_namespace_of(other)
    if private:
        merged[_PRIVATE_NAMESPACE] = private
    return merged


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _write_roster(path: Path, roster: dict[str, dict[str, Any]]) -> None:
    # 读的一方不拿锁，写到一半被读到会当成没人建档，这一轮谁的记忆都不加载。
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"subjects": roster}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def resolve_load_subjects(workspace_root: Path, requested: Any) -> list[str]:
    """Filter requested subjects down to the ones that actually have a档案.

    被提到但从未主动找过 bot 的人不建档，所以也没有档案可加载 —— 这一步就是那条
    门槛在读取侧的体现。顺序去重，保持适配层给出的优先次序。
    """
    if not isinstance(requested, (list, tuple, set)):
        return []
    enrolled = enrolled_subjects(workspace_root)
    seen: set[str] = set()
    result: list[str] = []
    for item in requested:
        text = str(item or "").strip()
        if not is_valid_subject(text) or text in seen or text not in enrolled:
            continue
        seen.add(text)
        result.append(text)
    return result
