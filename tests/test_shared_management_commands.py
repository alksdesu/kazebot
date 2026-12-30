"""各平台共用的管理指令：认不认得出、谁过得了能力的门、办完回什么。

这几条指令动的是全局模型、长期记忆和卡住的投递，认错了人或认错了指令都没有第二道保险。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(_ROOT), str(_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from _fake_clonoth import FakeClonoth  # noqa: E402
from adapters._shared import capability, management_commands  # noqa: E402
from adapters._shared.capability import Gate, Requester  # noqa: E402
from adapters._shared.command_syntax import looks_like_command, strip_prefix  # noqa: E402
from adapters._shared.send_guard import TwoPhaseIdempotencyStore, target_key_of  # noqa: E402
from platforms.descriptor import CHANNEL_GROUP, CHANNEL_PRIVATE  # noqa: E402
from platforms.inbound import InboundConversation, InboundFacts, InboundSender  # noqa: E402
from stickers.store import STATE_LIBRARY, StickerStore  # noqa: E402

HOME = "g-home"
ELSEWHERE = "g-elsewhere"


def gate(*, listed: bool = False, group: str = "", role: str = "", **grants: str) -> Gate:
    """一个请求者面前的门。没另外给档位的能力都在默认档。"""
    levels = {cap.key: cap.default for cap in capability.CAPABILITIES} | grants
    requester = Requester(user_id="u-1", listed_admin=listed, group_id=group, group_role=role)
    return Gate(requester, levels.__getitem__)


ADMIN = gate(listed=True)
MEMBER = gate(group=HOME, role=capability.ROLE_MEMBER)


def run(work: Any) -> Any:
    return asyncio.run(work)


class TestTheGate:
    def test_a_listed_admin_passes_a_door_left_at_its_default(self) -> None:
        assert ADMIN.allows(capability.CAP_MODEL) and not MEMBER.allows(capability.CAP_MODEL)

    def test_an_owner_passes_once_the_door_is_opened_to_owners(self) -> None:
        owner = gate(group=HOME, role=capability.ROLE_OWNER, clear_memory=capability.OWNER)

        assert owner.allows(capability.CAP_CLEAR_MEMORY)

    def test_whoever_is_refused_hears_the_refusal_while_the_capability_is_on(self) -> None:
        assert MEMBER.denial(capability.CAP_MODEL, "不行") == "不行"

    def test_a_capability_switched_off_is_not_admitted_to_exist(self) -> None:
        off = gate(group=HOME, model=capability.OFF)

        assert off.denial(capability.CAP_MODEL, "不行") is None

    def test_a_listed_admin_is_told_it_was_switched_off(self) -> None:
        off = gate(listed=True, model=capability.OFF)

        assert not off.allows(capability.CAP_MODEL)
        assert off.denial(capability.CAP_MODEL, "不行") == "「切换模型」已在配置里关闭。"

    def test_an_owner_reaches_no_further_than_their_own_group(self) -> None:
        owner = gate(group=HOME, role=capability.ROLE_OWNER, clear_memory=capability.OWNER)

        assert owner.scope_denied(capability.CAP_CLEAR_MEMORY, HOME) == ""
        assert owner.scope_denied(capability.CAP_CLEAR_MEMORY, ELSEWHERE) == capability.CROSS_GROUP_DENIED
        assert not owner.sees_target_roster and ADMIN.sees_target_roster


def facts(*, group: bool, role: str = "", anonymous: bool = False, listed: bool = False) -> InboundFacts:
    kind = CHANNEL_GROUP if group else CHANNEL_PRIVATE
    return InboundFacts(
        sender=InboundSender(
            platform_id="" if anonymous else "u-1", group_role=role, anonymous=anonymous, listed_admin=listed,
        ),
        conversation=InboundConversation(
            platform="fakechat", channel=f"fakechat_{kind}", kind=kind, raw_id=HOME, conversation_key="k",
        ),
    )


class TestWhoIsAsking:
    def test_a_group_role_counts_in_the_group_it_was_reported_from(self) -> None:
        requester = Requester.from_facts(facts(group=True, role=capability.ROLE_OWNER))

        assert (requester.group_id, requester.rank) == (HOME, capability.RANK_OWNER)

    def test_a_private_chat_has_no_group_to_be_the_owner_of(self) -> None:
        requester = Requester.from_facts(facts(group=False, role=capability.ROLE_OWNER))

        assert (requester.group_id, requester.rank) == ("", capability.RANK_MEMBER)

    def test_an_anonymous_sender_is_nobody_in_particular(self) -> None:
        requester = Requester.from_facts(facts(group=True, role=capability.ROLE_OWNER, anonymous=True, listed=True))

        assert (requester.listed_admin, requester.rank) == (False, capability.RANK_MEMBER)


class TestCommandSyntax:
    @pytest.mark.parametrize("text", ["/当前模型", "／当前模型", "  /model"])
    def test_a_leading_slash_of_either_width_makes_a_command(self, text: str) -> None:
        assert looks_like_command(text)

    def test_a_path_pasted_into_the_chat_is_not_a_command(self) -> None:
        assert strip_prefix("/var/log/x 看看这个") == "" and strip_prefix("/同意 ab12") == "同意 ab12"


class TestHelp:
    def test_only_what_the_caller_can_use_is_listed(self) -> None:
        entries = (*management_commands.HELP_MODEL, management_commands.HELP_STICKER)

        assert len(management_commands.help_lines(entries, ADMIN)) == 3
        assert management_commands.help_lines(entries, MEMBER) == ["/表情包 帮助 —— 表情包库的全部命令"]


class TestModel:
    def test_ordinary_talk_is_left_alone(self) -> None:
        assert run(management_commands.model("模型是什么意思", gate=ADMIN, client=FakeClonoth())) is None

    def test_an_admin_is_shown_the_model_in_use(self) -> None:
        answer = run(management_commands.model("/当前模型", gate=ADMIN, client=FakeClonoth()))

        assert "model-a" in answer

    def test_nobody_else_learns_which_model_it_is(self) -> None:
        answer = run(management_commands.model("/当前模型", gate=MEMBER, client=FakeClonoth()))

        assert "model-a" not in answer and "管理员" in answer

    def test_switching_takes_the_name_out_of_its_quotes(self) -> None:
        core = FakeClonoth()

        answer = run(management_commands.model("/切换模型 `model-b`", gate=ADMIN, client=core))

        assert core.model == "model-b" and answer == "✅ model → model-b"

    def test_a_member_cannot_switch_it(self) -> None:
        core = FakeClonoth()

        run(management_commands.model("/切换模型 model-b", gate=MEMBER, client=core))

        assert core.model == "model-a"

    def test_before_the_core_is_up_it_says_so_instead_of_staying_silent(self) -> None:
        assert run(management_commands.model("/当前模型", gate=ADMIN, client=None)) == management_commands.NOT_READY

    def test_a_refused_switch_is_reported_with_its_reason(self) -> None:
        class Refusing(FakeClonoth):
            async def update_openai_config(self, **changes: Any) -> dict[str, Any]:
                raise RuntimeError("渠道里没有这个模型")

        answer = run(management_commands.model("/切换模型 nope", gate=ADMIN, client=Refusing()))

        assert "切换失败" in answer and "渠道里没有这个模型" in answer


class TestDream:
    def test_the_summary_is_asked_back_into_the_conversation_it_was_triggered_from(self) -> None:
        core = FakeClonoth()

        answer = run(management_commands.dream("/整理记忆", gate=ADMIN, client=core, conversation_key="chat:abc"))

        assert core.dreams == [{"notify_conversation_key": "chat:abc"}] and "已开始整理" in answer

    def test_a_round_still_running_is_not_started_twice(self) -> None:
        core = FakeClonoth()
        core.dream_status = "busy"

        answer = run(management_commands.dream("/dream", gate=ADMIN, client=core, conversation_key="chat:abc"))

        assert "还在跑" in answer

    def test_a_member_does_not_get_to_trigger_it(self) -> None:
        core = FakeClonoth()

        answer = run(management_commands.dream("/整理记忆", gate=MEMBER, client=core, conversation_key="chat:abc"))

        assert core.dreams == [] and answer == management_commands.UNAVAILABLE


def _book(workspace: Path, namespace: str, name: str) -> Path:
    directory = workspace / "data" / "memory" / namespace
    directory.mkdir(parents=True, exist_ok=True)
    book = directory / f"{name}.yaml"
    book.write_text("entries: []\n", encoding="utf-8")
    return book


class TestClearingGroupMemory:
    @pytest.mark.parametrize(
        "text,target", [("/清除群记忆", ""), ("/清空群聊记忆 家里", "家里"), ("清除群记忆", None), ("/整理记忆", None)],
    )
    def test_the_command_and_whom_it_names(self, text: str, target: str | None) -> None:
        assert management_commands.clear_group_memory_target(text) == target

    def test_the_directory_goes_and_its_books_are_counted(self, tmp_path: Path) -> None:
        _book(tmp_path, "conv-aaa", "群本")
        _book(tmp_path, "conv-aaa", "另一本")

        assert management_commands.clear_memory_namespace(tmp_path, "conv-aaa") == (True, 2)
        assert not (tmp_path / "data" / "memory" / "conv-aaa").exists()

    def test_other_conversations_keep_their_memory_and_their_hit_stamps(self, tmp_path: Path) -> None:
        _book(tmp_path, "conv-aaa", "本群")
        kept = _book(tmp_path, "conv-bbb", "别的群")
        cache = tmp_path / "data" / "memory" / ".hit_cache.json"
        cache.write_text(json.dumps({"conv-aaa/m1": "2026-01-01T00:00:00", "conv-bbb/m1": "2026-01-01T00:00:00"}))

        management_commands.clear_memory_namespace(tmp_path, "conv-aaa")

        assert kept.exists()
        assert json.loads(cache.read_text(encoding="utf-8")) == {"conv-bbb/m1": "2026-01-01T00:00:00"}

    def test_a_namespace_that_could_not_be_worked_out_deletes_nothing(self, tmp_path: Path) -> None:
        # 空串拼出来就是 data/memory 本身，删下去是所有会话的记忆。
        kept = _book(tmp_path, "conv-bbb", "别的群")

        assert management_commands.clear_memory_namespace(tmp_path, "") == (False, 0)
        assert kept.exists()

    def test_a_group_that_never_had_memory_is_reported_as_such(self, tmp_path: Path) -> None:
        cleared = management_commands.clear_memory_namespace(tmp_path, "conv-none")

        assert cleared == (False, 0) and "没有可清理的记忆" in management_commands.named_group_cleared("家里", *cleared)

    def test_the_roster_shows_how_to_name_one(self) -> None:
        text = management_commands.clearable_groups_text(["家里", "公司"], empty="（无）", tip="也可以用群号")

        assert "家里、公司" in text and "/清除群记忆 家里" in text and "也可以用群号" in text


def _store(tmp_path: Path) -> TwoPhaseIdempotencyStore:
    return TwoPhaseIdempotencyStore(
        tmp_path / "outbound.sqlite3", target_identity=lambda target: str(target["id"]), log_namespace="fakechat",
    )


async def _stuck(store: TwoPhaseIdempotencyStore, key: str) -> None:
    await store.mark_ambiguous(await store.begin(key), error="timeout waiting for ack")


def _label(key: str) -> str:
    return f"去向 {target_key_of(key)}"


class TestDeadLetters:
    def test_with_nothing_stuck_it_says_so(self, tmp_path: Path) -> None:
        answer = run(management_commands.dead_letter("/发送死信", gate=ADMIN, store=_store(tmp_path), label_of=_label))

        assert answer == "当前没有卡住的投递记录。"

    def test_the_list_names_where_each_one_was_going(self, tmp_path: Path) -> None:
        async def scenario() -> str:
            store = _store(tmp_path)
            await _stuck(store, "content:chat:10:aaa")
            return await management_commands.dead_letter("/发送死信", gate=ADMIN, store=store, label_of=_label)

        listing = run(scenario())

        assert "去向 chat:10" in listing and "共 1 条" in listing and "可能已经收到过" in listing

    def test_one_is_released_by_its_handle_and_the_rest_stay(self, tmp_path: Path) -> None:
        async def scenario() -> tuple[str, Any, Any]:
            store = _store(tmp_path)
            for key in ("content:chat:10:aaa", "content:chat:20:bbb"):
                await _stuck(store, key)
            handles = {claim.key: claim.handle for claim in await store.ambiguous_claims(limit=0)}
            answer = await management_commands.dead_letter(
                f"/发送死信 清理 {handles['content:chat:10:aaa']}", gate=ADMIN, store=store, label_of=_label,
            )
            return answer, await store.state("content:chat:10:aaa"), await store.state("content:chat:20:bbb")

        answer, released, kept = run(scenario())

        assert "已放行" in answer and released is None and kept == "ambiguous"

    def test_all_of_them_can_be_released_at_once(self, tmp_path: Path) -> None:
        async def scenario() -> tuple[str, int]:
            store = _store(tmp_path)
            for key in ("content:chat:10:aaa", "content:chat:20:bbb"):
                await _stuck(store, key)
            answer = await management_commands.dead_letter("/发送死信 清理 全部", gate=ADMIN, store=store, label_of=_label)
            return answer, await store.ambiguous_count()

        assert run(scenario()) == ("已放行 2 条。其中任意一条都可能已经送到过，重发会重复。", 0)

    def test_a_trailing_word_gets_the_usage_not_a_lookup(self, tmp_path: Path) -> None:
        answer = run(management_commands.dead_letter("/发送死信吧", gate=ADMIN, store=_store(tmp_path), label_of=_label))

        assert answer.startswith("用法")

    def test_a_member_is_turned_away_before_anything_is_read(self, tmp_path: Path) -> None:
        answer = run(management_commands.dead_letter("/发送死信", gate=MEMBER, store=None, label_of=_label))

        assert answer == management_commands.UNAVAILABLE

    def test_in_a_group_whoever_may_use_it_is_sent_to_a_private_chat(self) -> None:
        said = management_commands.dead_letter_private_only("/发送死信", gate=ADMIN, exposes="真实的去向")

        assert "真实的去向" in said and "私聊" in said

    def test_in_a_group_nobody_else_is_told_the_command_exists(self) -> None:
        assert management_commands.dead_letter_private_only("/发送死信", gate=MEMBER, exposes="真实的去向") is None


def _library(tmp_path: Path, *names: str) -> StickerStore:
    store = StickerStore(tmp_path / "stickers.sqlite3")
    for index, name in enumerate(names):
        store.add(
            sha256=f"{index:02d}" + "a" * 62, rel_path=f"library/{name}.png", source="test",
            state=STATE_LIBRARY, name=name,
        )
    return store


def _sticker(tmp_path: Path, text: str, who: Gate, store: StickerStore | None) -> str | None:
    return run(management_commands.sticker(text, gate=who, open_store=lambda: store, workspace=tmp_path))


class TestStickerLibrary:
    def test_the_bare_command_explains_itself(self, tmp_path: Path) -> None:
        assert _sticker(tmp_path, "/表情包", MEMBER, None) == management_commands.STICKER_HELP

    def test_anyone_may_look(self, tmp_path: Path) -> None:
        store = _library(tmp_path, "开心猫")

        assert "在库 1 张" in _sticker(tmp_path, "/表情包 统计", MEMBER, store)
        assert "开心猫" in _sticker(tmp_path, "/表情包 列表", MEMBER, store)

    def test_changing_the_library_takes_the_capability(self, tmp_path: Path) -> None:
        store = _library(tmp_path, "开心猫")

        answer = _sticker(tmp_path, "/表情包 改名 开心猫 生气猫", MEMBER, store)

        assert "仅限" in answer and store.by_name("开心猫") is not None

    def test_an_admin_renames_one(self, tmp_path: Path) -> None:
        store = _library(tmp_path, "开心猫")

        assert _sticker(tmp_path, "/表情包 改名 开心猫 生气猫", ADMIN, store) == "已改名为：生气猫"
        assert store.by_name("生气猫") is not None

    def test_tags_given_by_hand_replace_the_automatic_ones(self, tmp_path: Path) -> None:
        store = _library(tmp_path, "开心猫")

        answer = _sticker(tmp_path, "/表情包 标签 开心猫 开心，猫", ADMIN, store)

        assert "开心、猫" in answer

    def test_one_it_cannot_find_is_named_back(self, tmp_path: Path) -> None:
        assert _sticker(tmp_path, "/表情包 删除 没有这张", ADMIN, _library(tmp_path)) == "没找到：没有这张"

    def test_a_library_that_will_not_open_is_reported(self, tmp_path: Path) -> None:
        assert "打不开" in _sticker(tmp_path, "/表情包 统计", ADMIN, None)

    def test_a_long_enough_hash_prefix_finds_one_too(self, tmp_path: Path) -> None:
        store = _library(tmp_path, "开心猫")

        assert management_commands.find_sticker(store, "00aaaa").name == "开心猫"
        assert management_commands.find_sticker(SimpleNamespace(by_name=lambda _: None), "00a") is None
