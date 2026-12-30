"""跨渠道认人：哪几个别名是同一个人。

别名各归各的平台发、各留各的档案，这里只记它们之间的关联：记上就按一个人加载记忆，删掉就恢复成几个人，
不搬档案、不改别名表。supervisor 负责写，engine 每轮读。
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from engine.memory_namespace import is_valid_subject
from file_lock import exclusive_lock
from platforms.descriptor import normalize_name

log = logging.getLogger(__name__)

_LINKS_FILENAME = "identity_links.json"
FORMAT_VERSION = 1

BY_ADMIN = "admin"
BY_CODE = "code"
LINK_SOURCES = (BY_ADMIN, BY_CODE)


class LinkError(ValueError):
    """这两个身份关联不了，str 是能直接给人看的原因。"""


@dataclass(frozen=True)
class Member:
    alias: str
    # 这个别名是哪个平台发的。关联时记下：engine 读不到适配器的别名表。
    platform: str


@dataclass(frozen=True)
class Person:
    members: tuple[Member, ...]
    linked_at: str = ""
    by: str = BY_ADMIN

    @property
    def aliases(self) -> tuple[str, ...]:
        return tuple(member.alias for member in self.members)

    def platform_of(self, alias: str) -> str:
        return next((member.platform for member in self.members if member.alias == alias), "")

    def others(self, alias: str) -> tuple[Member, ...]:
        return tuple(member for member in self.members if member.alias != alias)

    def payload(self) -> dict[str, Any]:
        return {
            "members": [{"alias": member.alias, "platform": member.platform} for member in self.members],
            "linked_at": self.linked_at,
            "by": self.by,
        }


def links_path(workspace_root: Path | str) -> Path:
    return Path(workspace_root) / "data" / _LINKS_FILENAME


def _lock_path(workspace_root: Path | str) -> Path:
    path = links_path(workspace_root)
    return path.with_name(f"{path.name}.lock")


def _member(raw: Any) -> Member | None:
    if not isinstance(raw, dict):
        return None
    alias = str(raw.get("alias") or "").strip()
    return Member(alias, normalize_name(raw.get("platform"))) if is_valid_subject(alias) else None


def _person(raw: Any, taken: set[str]) -> Person | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("members"), list):
        return None
    members: list[Member] = []
    for item in raw["members"]:
        member = _member(item)
        # 一个别名只能是一个人：手改出来的重复项认先写的那条。
        if member is not None and member.alias not in taken:
            taken.add(member.alias)
            members.append(member)
    if len(members) < 2:
        return None
    by = str(raw.get("by") or "").strip()
    return Person(tuple(members), str(raw.get("linked_at") or "").strip(), by if by in LINK_SOURCES else BY_ADMIN)


def load_persons(workspace_root: Path | str) -> list[Person]:
    """记着的全部关联。文件没有、读不懂都按没人关联算：宁可少认一个人，也不凭坏数据把两个人的记忆并到一起。"""
    path = links_path(workspace_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as error:
        log.warning("identity links unreadable: %s", error)
        return []
    rows = data.get("persons") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return []
    taken: set[str] = set()
    return [person for person in (_person(row, taken) for row in rows) if person is not None]


def person_of(workspace_root: Path | str, alias: Any) -> Person | None:
    text = str(alias or "").strip()
    return next((person for person in load_persons(workspace_root) if text in person.aliases), None)


def expand_aliases(workspace_root: Path | str, aliases: Iterable[str]) -> list[str]:
    """每个别名后面接上同一个人的其余别名，顺序去重。没有关联的原样留着。"""
    persons = load_persons(workspace_root)
    expanded: list[str] = []
    for alias in aliases:
        person = next((item for item in persons if alias in item.aliases), None)
        for name in (alias, *(person.aliases if person is not None else ())):
            if name not in expanded:
                expanded.append(name)
    return expanded


def _write(path: Path, persons: list[Person]) -> None:
    # 读的一方不拿锁，写到一半被读到会当成没人关联。
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    document = {"version": FORMAT_VERSION, "persons": [person.payload() for person in persons]}
    tmp.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _checked_member(member: Member) -> Member:
    alias, platform = str(member.alias or "").strip(), normalize_name(member.platform)
    if not is_valid_subject(alias):
        raise LinkError(f"{member.alias!r} 不是一个人的别名")
    if not platform:
        raise LinkError(f"没说 {alias} 是哪个平台上的身份")
    return Member(alias, platform)


def link(workspace_root: Path | str, first: Member, second: Member, *, by: str, now: str = "") -> Person:
    """把两个身份认成同一个人，返回关联之后的这个人。两边各自已经关联着别的身份时，几组并成一组。

    已经是同一个人就原样返回，不动文件。
    """
    if by not in LINK_SOURCES:
        raise LinkError(f"不认识的关联来源：{by!r}")
    first, second = _checked_member(first), _checked_member(second)
    if first.alias == second.alias:
        raise LinkError("这是同一个身份，用不着关联")
    with exclusive_lock(_lock_path(workspace_root)):
        persons = load_persons(workspace_root)
        involved = [person for person in persons if first.alias in person.aliases or second.alias in person.aliases]
        if len(involved) == 1 and {first.alias, second.alias} <= set(involved[0].aliases):
            return involved[0]
        members = {member.alias: member for person in involved for member in person.members}
        for member in (first, second):
            members.setdefault(member.alias, member)
        merged = Person(tuple(members.values()), now or datetime.now(timezone.utc).isoformat(), by)
        kept = [person for person in persons if person not in involved]
        _write(links_path(workspace_root), [*kept, merged])
        return merged


def unlink(workspace_root: Path | str, alias: Any) -> bool:
    """把这个身份从它那个人里摘出来，返回摘没摘掉。剩下不到两个身份的那一组跟着散掉。"""
    text = str(alias or "").strip()
    with exclusive_lock(_lock_path(workspace_root)):
        persons = load_persons(workspace_root)
        person = next((item for item in persons if text in item.aliases), None)
        if person is None:
            return False
        rest = person.others(text)
        kept = [item for item in persons if item is not person]
        if len(rest) >= 2:
            kept.append(Person(rest, person.linked_at, person.by))
        _write(links_path(workspace_root), kept)
        return True
