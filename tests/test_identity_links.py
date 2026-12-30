"""跨渠道认人的关联记录：谁和谁是同一个人，记上、并组、摘掉，以及坏文件不把两个人并成一个。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from engine import identity_links  # noqa: E402
from engine.identity_links import BY_ADMIN, BY_CODE, LinkError, Member  # noqa: E402

QQ_A = Member("UserA", "qq")
FS_K = Member("UserK", "feishu")
TG_Z = Member("UserZ", "telegram")
FS_M = Member("UserM", "feishu")


def _link(root: Path, first: Member, second: Member, by: str = BY_ADMIN) -> identity_links.Person:
    return identity_links.link(root, first, second, by=by, now="2026-11-29T00:00:00+00:00")


def _stored(root: Path) -> list[dict]:
    return json.loads(identity_links.links_path(root).read_text(encoding="utf-8"))["persons"]


def test_nobody_is_linked_before_the_file_exists(tmp_path: Path) -> None:
    assert identity_links.load_persons(tmp_path) == []
    assert identity_links.person_of(tmp_path, "UserA") is None
    assert identity_links.expand_aliases(tmp_path, ["UserA", "UserB"]) == ["UserA", "UserB"]


def test_two_identities_become_one_person(tmp_path: Path) -> None:
    person = _link(tmp_path, QQ_A, FS_K, by=BY_CODE)

    assert person.aliases == ("UserA", "UserK")
    assert (person.platform_of("UserA"), person.platform_of("UserK")) == ("qq", "feishu")
    assert person.by == BY_CODE and person.linked_at == "2026-11-29T00:00:00+00:00"
    assert identity_links.person_of(tmp_path, "UserK") == person
    assert _stored(tmp_path) == [{
        "members": [{"alias": "UserA", "platform": "qq"}, {"alias": "UserK", "platform": "feishu"}],
        "linked_at": "2026-11-29T00:00:00+00:00", "by": "code",
    }]


def test_linking_the_same_pair_again_leaves_the_file_alone(tmp_path: Path) -> None:
    first = _link(tmp_path, QQ_A, FS_K)
    before = identity_links.links_path(tmp_path).read_bytes()

    assert _link(tmp_path, FS_K, QQ_A, by=BY_CODE) == first
    assert identity_links.links_path(tmp_path).read_bytes() == before


def test_a_third_identity_joins_the_same_person(tmp_path: Path) -> None:
    _link(tmp_path, QQ_A, FS_K)

    person = _link(tmp_path, FS_K, TG_Z)

    assert person.aliases == ("UserA", "UserK", "UserZ")
    assert len(identity_links.load_persons(tmp_path)) == 1


def test_linking_across_two_people_merges_them(tmp_path: Path) -> None:
    _link(tmp_path, QQ_A, FS_K)
    _link(tmp_path, TG_Z, FS_M)

    person = _link(tmp_path, FS_K, TG_Z)

    assert set(person.aliases) == {"UserA", "UserK", "UserZ", "UserM"}
    assert identity_links.load_persons(tmp_path) == [person]


def test_other_people_are_untouched_by_a_new_link(tmp_path: Path) -> None:
    kept = _link(tmp_path, QQ_A, FS_K)

    _link(tmp_path, TG_Z, FS_M)

    assert identity_links.person_of(tmp_path, "UserA") == kept
    assert len(identity_links.load_persons(tmp_path)) == 2


@pytest.mark.parametrize("first,second,reason", [
    (QQ_A, QQ_A, "同一个身份"),
    (QQ_A, Member("UserA", "feishu"), "同一个身份"),
    (Member("../escape", "qq"), FS_K, "不是一个人的别名"),
    (Member("", "qq"), FS_K, "不是一个人的别名"),
    (QQ_A, Member("UserK", ""), "哪个平台"),
])
def test_what_cannot_be_linked_is_refused_and_nothing_is_written(
    tmp_path: Path, first: Member, second: Member, reason: str,
) -> None:
    with pytest.raises(LinkError, match=reason):
        identity_links.link(tmp_path, first, second, by=BY_ADMIN)

    assert not identity_links.links_path(tmp_path).exists()


def test_an_unknown_link_source_is_refused(tmp_path: Path) -> None:
    with pytest.raises(LinkError, match="关联来源"):
        identity_links.link(tmp_path, QQ_A, FS_K, by="guess")


def test_expanding_puts_the_other_identities_right_after_each_alias(tmp_path: Path) -> None:
    _link(tmp_path, QQ_A, FS_K)

    assert identity_links.expand_aliases(tmp_path, ["UserB", "UserK", "UserC"]) == ["UserB", "UserK", "UserA", "UserC"]
    # 两个别名都点到了也只各出现一次，先点到的排前面。
    assert identity_links.expand_aliases(tmp_path, ["UserA", "UserK"]) == ["UserA", "UserK"]


def test_unlinking_a_pair_makes_them_two_people_again(tmp_path: Path) -> None:
    _link(tmp_path, QQ_A, FS_K)

    assert identity_links.unlink(tmp_path, "UserK") is True

    assert identity_links.load_persons(tmp_path) == []
    assert identity_links.expand_aliases(tmp_path, ["UserA"]) == ["UserA"]


def test_unlinking_one_of_three_keeps_the_other_two_together(tmp_path: Path) -> None:
    _link(tmp_path, QQ_A, FS_K)
    _link(tmp_path, FS_K, TG_Z)

    assert identity_links.unlink(tmp_path, "UserA") is True

    assert [person.aliases for person in identity_links.load_persons(tmp_path)] == [("UserK", "UserZ")]


def test_unlinking_someone_who_is_not_linked_changes_nothing(tmp_path: Path) -> None:
    _link(tmp_path, QQ_A, FS_K)
    before = identity_links.links_path(tmp_path).read_bytes()

    assert identity_links.unlink(tmp_path, "UserZ") is False
    assert identity_links.links_path(tmp_path).read_bytes() == before


@pytest.mark.parametrize("body", ["{broken", "[]", '{"persons": "nope"}', '{"persons": [{"members": "x"}]}'])
def test_an_unreadable_file_links_nobody(tmp_path: Path, body: str) -> None:
    # 宁可少认一个人，也不凭坏数据把两个人的记忆并到一起。
    path = identity_links.links_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(body, encoding="utf-8")

    assert identity_links.load_persons(tmp_path) == []


def test_hand_edited_rows_are_cleaned_on_read(tmp_path: Path) -> None:
    path = identity_links.links_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"persons": [
        {"members": [{"alias": "UserA", "platform": " QQ "}, {"alias": "UserK", "platform": "feishu"}], "by": "whoever"},
        # 一个别名只能是一个人：后面那条里重复的 UserA 不算，剩一个身份的整条不成立。
        {"members": [{"alias": "UserA", "platform": "qq"}, {"alias": "UserZ", "platform": "telegram"}]},
        {"members": [{"alias": "bad/name", "platform": "qq"}, {"alias": "UserM", "platform": "feishu"}]},
    ]}), encoding="utf-8")

    persons = identity_links.load_persons(tmp_path)

    assert [person.aliases for person in persons] == [("UserA", "UserK")]
    assert persons[0].platform_of("UserA") == "qq" and persons[0].by == BY_ADMIN
