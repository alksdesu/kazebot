"""记忆的来源渠道：记下时标上、之后不换，别的平台记下的在提示词里注明；认成同一个人的几个身份记忆互通，私聊攒下的只进私聊。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from engine import identity_links, memory_admin, memory_subjects  # noqa: E402
from engine.builtin.knowledge_inject import (  # noqa: E402
    build_knowledge_context,
    namespace_origin,
    save_memory,
)
from engine.identity_links import BY_ADMIN, Member  # noqa: E402
from engine.inference.loop_state import attach_node_scope  # noqa: E402
from engine.memory_namespace import conversation_namespace  # noqa: E402
from engine.memory_origin import (  # noqa: E402
    TASK_ORIGIN_KEY,
    clean_origin,
    conversation_origin,
    origin_label,
    origin_platform,
    private_origin,
    task_origin,
)
from engine.node import Node  # noqa: E402
from platforms.descriptor import (  # noqa: E402
    CHANNEL_GROUP,
    CHANNEL_PRIVATE,
    ChannelDescriptor,
    PlatformDescriptor,
)
from platforms.registry import register_platform, unregister_platform  # noqa: E402
from toolbox.context import ToolContext  # noqa: E402

_QQ_PRIVATE = "qq_private:" + "a" * 24
_QQ_GROUP = "qq_group:" + "b" * 24
_OTHER_PRIVATE = "otherchat_private:" + "c" * 24
_OTHER_GROUP = "otherchat_group:" + "d" * 24
_CONSOLE = "console:operator"

_QQ_A = Member("UserA", "qq")
_OTHER_K = Member("UserK", "otherchat")


@pytest.fixture(autouse=True)
def otherchat():
    platform = PlatformDescriptor(
        id="otherchat", display_name="别的平台", short_name="别的平台",
        channels=(
            ChannelDescriptor("otherchat_private", CHANNEL_PRIVATE),
            ChannelDescriptor("otherchat_group", CHANNEL_GROUP),
        ),
    )
    register_platform(platform)
    try:
        yield platform
    finally:
        unregister_platform(platform.id)


@pytest.fixture
def announcements():
    platform = PlatformDescriptor(
        id="announcements", display_name="公告板", short_name="公告板",
        channels=(ChannelDescriptor("announcements_group", CHANNEL_GROUP),),
    )
    register_platform(platform)
    try:
        yield platform
    finally:
        unregister_platform(platform.id)


def _node() -> Node:
    return Node(id="qq.orchestrator", type="ai")


def _task_context(conversation_key: str, subjects: list[str] | None = None, **extra: Any) -> dict[str, Any]:
    return {"conversation_key": conversation_key, "memory_hints": {"subjects": subjects or []}, **extra}


def _ctx(root: Path, task_context: dict[str, Any]) -> ToolContext:
    ctx = ToolContext(
        supervisor_url="http://localhost:0",
        session_id="sess-1",
        run_id="run-1",
        worker_id="worker-1",
        workspace_root=root,
        http=None,  # type: ignore[arg-type]
        registry=None,
        conversation_key=str(task_context.get("conversation_key") or ""),
        node_id="qq.orchestrator",
    )
    attach_node_scope(ctx, _node(), task_context)
    return ctx


def _save(root: Path, task_context: dict[str, Any], **args: Any) -> dict[str, Any]:
    payload = {"id": "m1", "book": "profile", "content": "内容", "keywords": ["k"], **args}
    result = asyncio.run(save_memory(payload, _ctx(root, task_context)))
    assert result["ok"], result
    return result


def _book(root: Path, namespace: str, book: str = "profile") -> Path:
    return root / "data" / "memory" / namespace / f"{book}.yaml"


def _write(root: Path, namespace: str, entries: list[dict[str, Any]], book: str = "profile") -> None:
    path = _book(root, namespace, book)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"book": book, "entries": entries}, allow_unicode=True), encoding="utf-8")


def _stored(root: Path, namespace: str, book: str = "profile") -> list[dict[str, Any]]:
    return yaml.safe_load(_book(root, namespace, book).read_text(encoding="utf-8"))["entries"]


def _prompt(root: Path, task_context: dict[str, Any], instruction: str = "随便聊聊") -> str:
    _skill_static, _skill_dynamic, static, dynamic = build_knowledge_context(
        root, _node(), instruction, [], {}, task_context=task_context,
    )
    return "\n".join(str(message.get("content") or "") for message in [*static, *dynamic])


def _enrol(root: Path, alias: str, private_conversation: str = "") -> None:
    assert memory_subjects.record_interaction(root, alias, private_conversation=private_conversation)


def _link(root: Path) -> None:
    identity_links.link(root, _QQ_A, _OTHER_K, by=BY_ADMIN)


class TestWhereAConversationRecords:
    @pytest.mark.parametrize("conversation_key,origin", [
        (_QQ_PRIVATE, "qq_private"),
        (_QQ_GROUP, "qq_group"),
        (_OTHER_GROUP, "otherchat_group"),
        (_CONSOLE, ""),
        (conversation_namespace(_QQ_GROUP), ""),
        ("", ""),
    ])
    def test_the_origin_is_the_channel_of_the_conversation(self, conversation_key: str, origin: str) -> None:
        assert conversation_origin(conversation_key) == origin

    def test_a_dispatched_child_records_for_the_conversation_that_started_it(self) -> None:
        assert conversation_origin(f"agent:coder:{_QQ_GROUP}", _QQ_GROUP) == "qq_group"

    def test_a_task_that_names_its_origin_is_believed_over_its_conversation(self) -> None:
        # 提取任务跑在拿目录名当会话键的会话里，渠道只能靠点名带过来。
        context = {"conversation_key": conversation_namespace(_QQ_GROUP), TASK_ORIGIN_KEY: "qq_group"}

        assert task_origin(context) == "qq_group"

    def test_a_named_origin_nobody_recognises_falls_back_to_the_conversation(self) -> None:
        assert task_origin({"conversation_key": _OTHER_PRIVATE, TASK_ORIGIN_KEY: "somewhere"}) == "otherchat_private"

    @pytest.mark.parametrize("context", [None, "qq_group", {}, {"conversation_key": _CONSOLE}])
    def test_a_task_outside_every_platform_has_no_origin(self, context: Any) -> None:
        assert task_origin(context) == ""

    @pytest.mark.parametrize("raw,cleaned", [
        (" QQ_Private ", "qq_private"), ("qq", "qq"), ("somewhere", ""), ("", ""), (None, ""), (7, ""),
    ])
    def test_only_origins_some_platform_owns_are_kept(self, raw: Any, cleaned: str) -> None:
        assert clean_origin(raw) == cleaned

    @pytest.mark.parametrize("origin,platform", [
        ("qq_private", "qq"), ("qq", "qq"), ("otherchat_group", "otherchat"), ("somewhere", ""), ("", ""),
    ])
    def test_an_origin_knows_its_platform(self, origin: str, platform: str) -> None:
        assert origin_platform(origin) == platform

    @pytest.mark.parametrize("origin,label", [
        ("qq_private", "QQ 私聊"),
        ("qq_group", "QQ 群聊"),
        ("qq", "QQ"),
        # 转发桥不是私聊也不是群聊，只说得出平台。
        ("qq_forward", "QQ"),
        ("otherchat_private", "别的平台私聊"),
        ("somewhere", ""),
        ("", ""),
    ])
    def test_the_label_shown_to_the_model(self, origin: str, label: str) -> None:
        assert origin_label(origin) == label

    def test_the_private_channel_of_a_platform(self, announcements: PlatformDescriptor) -> None:
        assert private_origin("qq") == "qq_private"
        assert private_origin("otherchat") == "otherchat_private"
        # 没有私聊通道的平台只说得出平台。
        assert private_origin(announcements.id) == announcements.id
        assert private_origin("somewhere") == ""


class TestSavingRecordsTheOrigin:
    def test_a_new_memory_is_stamped_with_the_channel_it_was_said_in(self, tmp_path: Path) -> None:
        _save(tmp_path, _task_context(_QQ_GROUP))

        assert _stored(tmp_path, conversation_namespace(_QQ_GROUP))[0]["origin"] == "qq_group"

    def test_a_dispatched_child_stamps_the_root_conversations_channel(self, tmp_path: Path) -> None:
        context = _task_context(f"agent:coder:{_OTHER_PRIVATE}", route_conversation_key=_OTHER_PRIVATE)

        _save(tmp_path, context)

        assert _stored(tmp_path, conversation_namespace(_OTHER_PRIVATE))[0]["origin"] == "otherchat_private"

    def test_a_memory_saved_outside_every_platform_carries_no_origin(self, tmp_path: Path) -> None:
        _save(tmp_path, _task_context(_CONSOLE))

        assert "origin" not in _stored(tmp_path, conversation_namespace(_CONSOLE))[0]

    def test_the_model_cannot_name_the_origin_itself(self, tmp_path: Path) -> None:
        _save(tmp_path, _task_context(_QQ_GROUP), origin="otherchat_private")
        _save(tmp_path, _task_context(_CONSOLE), origin="otherchat_private")

        assert _stored(tmp_path, conversation_namespace(_QQ_GROUP))[0]["origin"] == "qq_group"
        assert "origin" not in _stored(tmp_path, conversation_namespace(_CONSOLE))[0]

    def test_updating_from_another_channel_keeps_where_it_was_first_recorded(self, tmp_path: Path) -> None:
        _enrol(tmp_path, "UserA")
        _save(tmp_path, _task_context(_QQ_GROUP), subject="UserA")

        _save(tmp_path, _task_context(_OTHER_PRIVATE), subject="UserA", content="改过的")

        [entry] = _stored(tmp_path, "user_UserA")
        assert (entry["content"], entry["origin"]) == ("改过的", "qq_group")

    def test_updating_an_entry_recorded_before_origins_does_not_guess_one(self, tmp_path: Path) -> None:
        # 旧条目是哪个渠道记下的，只有加渠道前的离线补记说得清；运行时替它猜会猜成后来改它的那个渠道。
        namespace = conversation_namespace(_QQ_GROUP)
        _write(tmp_path, namespace, [{"id": "m1", "content": "旧的", "keywords": ["k"], "source": "auto"}])

        _save(tmp_path, _task_context(_QQ_GROUP), content="改过的")

        [entry] = _stored(tmp_path, namespace)
        assert entry["content"] == "改过的" and "origin" not in entry

    def test_editing_in_the_console_keeps_the_origin(self, tmp_path: Path) -> None:
        _save(tmp_path, _task_context(_QQ_GROUP))
        namespace = conversation_namespace(_QQ_GROUP)

        memory_admin.upsert_entry(
            tmp_path, namespace, {"id": "m1", "book": "profile", "content": "人改的", "keywords": ["k"]},
        )

        [entry] = _stored(tmp_path, namespace)
        assert (entry["content"], entry["origin"], entry["source"]) == ("人改的", "qq_group", "manual")

    def test_an_entry_written_in_the_console_has_no_origin(self, tmp_path: Path) -> None:
        memory_admin.upsert_entry(tmp_path, "user_UserA", {"id": "m1", "content": "人写的", "keywords": ["k"]})

        assert "origin" not in _stored(tmp_path, "user_UserA", "default")[0]


class TestSourceLabelsInThePrompt:
    def _archive(self, root: Path) -> None:
        _enrol(root, "UserA")
        _write(root, "user_UserA", [
            {"id": "here", "content": "在 QQ 群里说过的", "origin": "qq_group"},
            {"id": "elsewhere", "content": "在别处私聊说过的", "origin": "otherchat_private"},
            {"id": "undated", "content": "不知道在哪说的"},
        ])

    def test_only_what_another_platform_recorded_is_labelled(self, tmp_path: Path) -> None:
        self._archive(tmp_path)

        prompt = _prompt(tmp_path, _task_context(_QQ_PRIVATE, ["UserA"]))

        assert "\n## elsewhere\n〔来源：别的平台私聊〕\n\n在别处私聊说过的" in prompt
        assert "\n## here\n\n在 QQ 群里说过的" in prompt
        assert "\n## undated\n\n不知道在哪说的" in prompt
        assert prompt.count("〔来源：") == 1

    def test_the_same_archive_read_from_the_other_platform_labels_the_other_half(self, tmp_path: Path) -> None:
        self._archive(tmp_path)

        prompt = _prompt(tmp_path, _task_context(_OTHER_GROUP, ["UserA"]))

        assert "\n## here\n〔来源：QQ 群聊〕\n" in prompt
        assert "\n## elsewhere\n\n" in prompt
        assert prompt.count("〔来源：") == 1

    def test_an_instance_with_one_channel_sees_no_labels_at_all(self, tmp_path: Path) -> None:
        namespace = conversation_namespace(_QQ_GROUP)
        _enrol(tmp_path, "UserA")
        _write(tmp_path, "user_UserA", [{"id": "a", "content": "档案里的", "origin": "qq_private"}])
        _write(tmp_path, namespace, [
            {"id": "c", "content": "常驻的", "constant": True, "origin": "qq_group"},
            {"id": "k", "content": "按词召回的", "keywords": ["聊聊"], "origin": "qq"},
        ])

        prompt = _prompt(tmp_path, _task_context(_QQ_GROUP, ["UserA"]))

        assert all(text in prompt for text in ("档案里的", "常驻的", "按词召回的"))
        assert "来源" not in prompt

    def test_constant_entries_are_labelled_too(self, tmp_path: Path) -> None:
        _write(tmp_path, conversation_namespace(_QQ_GROUP), [
            {"id": "c", "content": "常驻的", "constant": True, "origin": "otherchat_group"},
        ])

        assert "\n## c\n〔来源：别的平台群聊〕\n\n常驻的" in _prompt(tmp_path, _task_context(_QQ_GROUP))

    def test_a_session_outside_every_platform_labels_whatever_has_an_origin(self, tmp_path: Path) -> None:
        self._archive(tmp_path)

        prompt = _prompt(tmp_path, _task_context(_CONSOLE, ["UserA"]))

        assert "\n## here\n〔来源：QQ 群聊〕\n" in prompt
        assert "\n## elsewhere\n〔来源：别的平台私聊〕\n" in prompt
        assert "\n## undated\n\n" in prompt

    def test_an_origin_nobody_recognises_is_not_shown(self, tmp_path: Path) -> None:
        _enrol(tmp_path, "UserA")
        _write(tmp_path, "user_UserA", [{"id": "odd", "content": "手改坏的", "origin": "somewhere"}])

        prompt = _prompt(tmp_path, _task_context(_QQ_GROUP, ["UserA"]))

        assert "手改坏的" in prompt and "来源" not in prompt


class TestOnePersonOnTwoPlatforms:
    _NOTE = "UserA（QQ）和UserK（别的平台）是同一个人在不同渠道上的身份。"

    @pytest.fixture
    def archives(self, tmp_path: Path) -> Path:
        _enrol(tmp_path, "UserA")
        _enrol(tmp_path, "UserK")
        _write(tmp_path, "user_UserA", [{"id": "qq_side", "content": "在 QQ 上认识的他"}])
        _write(tmp_path, "user_UserK", [{"id": "other_side", "content": "在别处认识的他"}])
        return tmp_path

    def test_unlinked_identities_are_two_people(self, archives: Path) -> None:
        prompt = _prompt(archives, _task_context(_OTHER_GROUP, ["UserK"]))

        assert "在别处认识的他" in prompt
        assert "在 QQ 上认识的他" not in prompt
        assert "同一个人" not in prompt

    def test_linking_brings_the_other_identitys_archive_along(self, archives: Path) -> None:
        _link(archives)

        prompt = _prompt(archives, _task_context(_OTHER_GROUP, ["UserK"]))

        assert "在别处认识的他" in prompt
        # 没记来源的旧条目，出处就是那个别名所在的平台。
        assert "\n## qq_side\n〔来源：QQ〕\n\n在 QQ 上认识的他" in prompt
        assert "\n## other_side\n\n" in prompt

    def test_the_model_is_told_the_two_names_are_one_person(self, archives: Path) -> None:
        _link(archives)

        prompt = _prompt(archives, _task_context(_QQ_GROUP, ["UserA"]))

        assert f"[MEMORY:ACTIVE]\n{self._NOTE}\n" in prompt

    def test_the_note_is_given_even_when_neither_identity_has_anything_on_file(self, tmp_path: Path) -> None:
        _link(tmp_path)

        assert self._NOTE in _prompt(tmp_path, _task_context(_OTHER_GROUP, ["UserK"]))

    def test_a_turn_that_involves_neither_identity_is_told_nothing(self, archives: Path) -> None:
        _enrol(archives, "UserB")
        _link(archives)

        prompt = _prompt(archives, _task_context(_QQ_GROUP, ["UserB"]))

        assert "同一个人" not in prompt and "认识的他" not in prompt

    def test_naming_both_identities_loads_each_archive_once(self, archives: Path) -> None:
        _link(archives)

        prompt = _prompt(archives, _task_context(_QQ_GROUP, ["UserA", "UserK"]))

        assert prompt.count("在 QQ 上认识的他") == 1 and prompt.count("在别处认识的他") == 1
        assert prompt.count(self._NOTE) == 1

    def test_unlinking_makes_them_two_people_again(self, archives: Path) -> None:
        _link(archives)
        identity_links.unlink(archives, "UserA")

        prompt = _prompt(archives, _task_context(_OTHER_GROUP, ["UserK"]))

        assert "在 QQ 上认识的他" not in prompt and "同一个人" not in prompt

    def test_a_linked_identity_nobody_enrolled_brings_no_archive(self, tmp_path: Path) -> None:
        # 名册才是「谁有档案」的准绳：关联记录不替没建档的人开档案。
        _enrol(tmp_path, "UserK")
        _write(tmp_path, "user_UserA", [{"id": "stray", "content": "不该出现"}])
        _link(tmp_path)

        assert "不该出现" not in _prompt(tmp_path, _task_context(_OTHER_GROUP, ["UserK"]))

    def test_an_update_reaches_the_entry_in_the_other_identitys_archive(self, archives: Path) -> None:
        # 模型看得见那条，就得改得到那条：改不到的话会在会话目录里另长一条，读的时候又被档案那份盖掉。
        _write(archives, "user_UserA", [
            {"id": "qq_side", "content": "在 QQ 上认识的他", "keywords": ["k"], "source": "auto", "origin": "qq_group"},
        ])
        _link(archives)

        _save(archives, _task_context(_OTHER_GROUP, ["UserK"]), id="qq_side", content="改过的")

        [entry] = _stored(archives, "user_UserA")
        assert (entry["content"], entry["origin"]) == ("改过的", "qq_group")
        assert not _book(archives, conversation_namespace(_OTHER_GROUP)).exists()


class TestPrivateMemoryFollowsThePerson:
    @pytest.fixture
    def chats(self, tmp_path: Path) -> Path:
        _enrol(tmp_path, "UserA", _QQ_PRIVATE)
        _enrol(tmp_path, "UserK", _OTHER_PRIVATE)
        _write(tmp_path, conversation_namespace(_QQ_PRIVATE), [
            {"id": "coffee", "content": "他喝手冲咖啡", "keywords": ["咖啡"], "source": "auto", "origin": "qq_private"},
        ])
        return tmp_path

    def test_a_private_chat_on_the_other_platform_recalls_it_with_its_source(self, chats: Path) -> None:
        _link(chats)

        prompt = _prompt(chats, _task_context(_OTHER_PRIVATE, ["UserK"]), "来杯咖啡")

        assert "\n## coffee\n〔来源：QQ 私聊〕\n\n他喝手冲咖啡" in prompt

    def test_it_still_waits_for_its_keyword(self, chats: Path) -> None:
        _link(chats)

        assert "他喝手冲咖啡" not in _prompt(chats, _task_context(_OTHER_PRIVATE, ["UserK"]), "今天天气不错")

    def test_it_never_follows_the_person_into_a_group(self, chats: Path) -> None:
        # 私聊里说的话不该因为认了人就带进群。
        _link(chats)

        assert "他喝手冲咖啡" not in _prompt(chats, _task_context(_OTHER_GROUP, ["UserK"]), "来杯咖啡")
        assert "他喝手冲咖啡" not in _prompt(chats, _task_context(_QQ_GROUP, ["UserA"]), "来杯咖啡")

    def test_without_a_link_the_other_private_chat_stays_closed(self, chats: Path) -> None:
        assert "他喝手冲咖啡" not in _prompt(chats, _task_context(_OTHER_PRIVATE, ["UserK"]), "来杯咖啡")

    def test_it_works_in_both_directions(self, chats: Path) -> None:
        _write(chats, conversation_namespace(_OTHER_PRIVATE), [
            {"id": "tea", "content": "他也喝茶", "keywords": ["茶"], "origin": "otherchat_private"},
        ])
        _link(chats)

        prompt = _prompt(chats, _task_context(_QQ_PRIVATE, ["UserA"]), "喝茶还是咖啡")

        assert "\n## tea\n〔来源：别的平台私聊〕\n\n他也喝茶" in prompt
        assert "\n## coffee\n\n他喝手冲咖啡" in prompt

    def test_an_entry_recorded_before_origins_is_labelled_as_that_private_chat(self, chats: Path) -> None:
        _write(chats, conversation_namespace(_QQ_PRIVATE), [{"id": "old", "content": "旧的私聊记忆", "keywords": ["咖啡"]}])
        _link(chats)

        prompt = _prompt(chats, _task_context(_OTHER_PRIVATE, ["UserK"]), "来杯咖啡")

        assert "\n## old\n〔来源：QQ 私聊〕\n\n旧的私聊记忆" in prompt

    def test_the_entry_of_this_conversation_wins_a_clash(self, chats: Path) -> None:
        _write(chats, conversation_namespace(_OTHER_PRIVATE), [
            {"id": "coffee", "content": "这边记的是美式", "keywords": ["咖啡"], "origin": "otherchat_private"},
        ])
        _link(chats)

        prompt = _prompt(chats, _task_context(_OTHER_PRIVATE, ["UserK"]), "来杯咖啡")

        assert "这边记的是美式" in prompt and "他喝手冲咖啡" not in prompt

    def test_somebody_elses_private_chat_is_never_opened(self, chats: Path) -> None:
        _enrol(chats, "UserB", "qq_private:" + "e" * 24)
        _write(chats, conversation_namespace("qq_private:" + "e" * 24), [
            {"id": "secret", "content": "别人的私事", "keywords": ["咖啡"]},
        ])
        _link(chats)

        assert "别人的私事" not in _prompt(chats, _task_context(_OTHER_PRIVATE, ["UserK", "UserB"]), "来杯咖啡")

    def test_a_group_the_person_talks_in_is_not_their_private_chat(self, chats: Path) -> None:
        # 群记忆只属于那个群：认了人也不带到别的渠道的私聊里。
        _enrol(chats, "UserA")
        _write(chats, conversation_namespace(_QQ_GROUP), [{"id": "group", "content": "群里的事", "keywords": ["咖啡"]}])
        _link(chats)

        assert "群里的事" not in _prompt(chats, _task_context(_OTHER_PRIVATE, ["UserK"]), "来杯咖啡")

    def test_the_other_private_chat_is_read_only(self, chats: Path) -> None:
        # 记忆工具够不着别的渠道的目录：同名的条目落在本会话，那边的原样不动。
        _link(chats)
        before = _book(chats, conversation_namespace(_QQ_PRIVATE)).read_bytes()

        _save(chats, _task_context(_OTHER_PRIVATE, ["UserK"]), id="coffee", content="改喝茶了")

        assert _book(chats, conversation_namespace(_QQ_PRIVATE)).read_bytes() == before
        [entry] = _stored(chats, conversation_namespace(_OTHER_PRIVATE))
        assert (entry["content"], entry["origin"]) == ("改喝茶了", "otherchat_private")

    def test_a_node_with_its_own_memory_book_reads_no_private_chat(self, chats: Path) -> None:
        _link(chats)
        node = Node(id="qq.orchestrator", type="ai", extra={"memory_book": "shared_notes"})

        _skill_static, _skill_dynamic, static, dynamic = build_knowledge_context(
            chats, node, "来杯咖啡", [], {}, task_context=_task_context(_OTHER_PRIVATE, ["UserK"]),
        )

        assert "他喝手冲咖啡" not in "\n".join(str(message.get("content") or "") for message in [*static, *dynamic])


class TestThePrivateChatOnTheRoster:
    def _entry(self, root: Path, alias: str) -> dict[str, Any]:
        return memory_subjects.load_roster(root)[alias]

    def test_a_private_interaction_records_where_that_chats_memory_lives(self, tmp_path: Path) -> None:
        _enrol(tmp_path, "UserA", _QQ_PRIVATE)

        namespace = conversation_namespace(_QQ_PRIVATE)
        assert memory_subjects.private_namespace_of(self._entry(tmp_path, "UserA")) == namespace
        assert memory_subjects.private_partner(memory_subjects.load_roster(tmp_path), namespace) == "UserA"

    def test_a_group_interaction_records_none_and_keeps_the_one_on_file(self, tmp_path: Path) -> None:
        _enrol(tmp_path, "UserB")
        _enrol(tmp_path, "UserA", _QQ_PRIVATE)
        _enrol(tmp_path, "UserA")

        assert memory_subjects.private_namespace_of(self._entry(tmp_path, "UserB")) == ""
        assert memory_subjects.private_namespace_of(self._entry(tmp_path, "UserA")) == conversation_namespace(_QQ_PRIVATE)

    def test_a_namespace_nobody_chats_in_privately_has_no_partner(self, tmp_path: Path) -> None:
        _enrol(tmp_path, "UserA", _QQ_PRIVATE)
        roster = memory_subjects.load_roster(tmp_path)

        assert memory_subjects.private_partner(roster, conversation_namespace(_QQ_GROUP)) == ""
        assert memory_subjects.private_partner(roster, "") == ""

    def test_a_hand_edited_value_that_is_not_a_memory_directory_is_ignored(self, tmp_path: Path) -> None:
        assert memory_subjects.private_namespace_of({"private_namespace": "../../etc"}) == ""
        assert memory_subjects.private_namespace_of({"private_namespace": 7}) == ""
        assert memory_subjects.private_namespace_of(None) == ""

    def test_backfilling_records_it_once(self, tmp_path: Path) -> None:
        _enrol(tmp_path, "UserA")
        namespace = conversation_namespace(_QQ_PRIVATE)

        assert memory_subjects.record_private_namespace(tmp_path, "UserA", namespace) is True
        assert memory_subjects.record_private_namespace(tmp_path, "UserA", namespace) is False
        assert memory_subjects.private_namespace_of(self._entry(tmp_path, "UserA")) == namespace

    def test_backfilling_refuses_strangers_and_bad_directories(self, tmp_path: Path) -> None:
        _enrol(tmp_path, "UserA")

        assert memory_subjects.record_private_namespace(tmp_path, "UserZ", conversation_namespace(_QQ_PRIVATE)) is False
        assert memory_subjects.record_private_namespace(tmp_path, "UserA", "../../etc") is False
        assert "UserZ" not in memory_subjects.load_roster(tmp_path)

    def test_merging_two_enrolments_keeps_the_private_chat(self, tmp_path: Path) -> None:
        _enrol(tmp_path, "UserA")
        _enrol(tmp_path, "UserK", _QQ_PRIVATE)

        memory_subjects.merge_subject(tmp_path, "UserK", "UserA")

        assert memory_subjects.private_namespace_of(self._entry(tmp_path, "UserA")) == conversation_namespace(_QQ_PRIVATE)


class TestTheOriginADirectoryShares:
    def test_one_shared_origin_is_the_directorys(self, tmp_path: Path) -> None:
        _write(tmp_path, "conv_" + "1" * 24, [
            {"id": "a", "content": "x", "keywords": ["k"], "origin": "qq_group"},
            {"id": "b", "content": "y", "keywords": ["k"], "origin": "qq_group"},
            # 没记来源的不拖后腿：记了的都出自同一处就算数。
            {"id": "c", "content": "z", "keywords": ["k"]},
        ])

        assert namespace_origin(tmp_path, "conv_" + "1" * 24) == "qq_group"

    def test_mixed_origins_give_none(self, tmp_path: Path) -> None:
        _write(tmp_path, "user_UserA", [
            {"id": "a", "content": "x", "origin": "qq_group"},
            {"id": "b", "content": "y", "origin": "otherchat_private"},
        ])

        assert namespace_origin(tmp_path, "user_UserA") == ""

    def test_nothing_recorded_gives_none(self, tmp_path: Path) -> None:
        _write(tmp_path, "user_UserA", [{"id": "a", "content": "x"}])

        assert namespace_origin(tmp_path, "user_UserA") == ""
        assert namespace_origin(tmp_path, "user_UserB") == ""
