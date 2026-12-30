"""飞书上的人和权限：运营者给人写的资料、管理能力放到哪一档、几条管理指令、进群通知。

指令动的是全局模型和长期记忆，认错人的代价是别的群的东西被清掉，所以每道门都从事件一路走到回话来验。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(_ROOT), str(_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from _feishu_harness import (  # noqa: E402
    ALICE,
    BOB,
    ROOM,
    Stage,
    alias,
    card_action,
    configure,
    family,
    isolate,
    message_event,
    play,
    window,
)
from adapters._shared import capability  # noqa: E402
from adapters.feishu import cardkit, events  # noqa: E402
from adapters.feishu.targets import TARGET_CHAT, real_key  # noqa: E402
from engine.memory_namespace import conversation_namespace  # noqa: E402

OFFICE = "oc_office"
CAROL = "ou_carol"
_NOTICES = "/v1/community/notices"
_PROFILES = Path("config") / "feishu_user_profiles.yaml"
_ALICE_PROFILE = (
    "users:\n"
    f"  {ALICE}:\n"
    "    display_name: 大王\n"
    "    address_as: 陛下\n"
    "    title: 群里管事的\n"
    "    note: 说话别太正式\n"
)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


def write_profiles(workspace: Path, text: str) -> None:
    path = workspace / _PROFILES
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def said(stage: Stage) -> str:
    """它最近说的一句。"""
    return stage.platform.posted[-1].markdown


def memory_dir(stage: Stage, chat_id: str) -> Path:
    namespace = conversation_namespace(stage.adapter.stable_key(real_key(TARGET_CHAT, chat_id)))
    return stage.adapter.settings.workspace / "data" / "memory" / namespace


def remember(stage: Stage, chat_id: str) -> Path:
    """让一个群有一本长期记忆。"""
    directory = memory_dir(stage, chat_id)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "群本.yaml").write_text("entries: []\n", encoding="utf-8")
    return directory


def office(stage: Stage) -> None:
    """另一个叫「公司」的群，它在里面说过话。"""
    stage.platform.chats[OFFICE] = {"name": "公司", "owner": BOB, "members": {BOB: "鲍勃"}}
    stage.adapter.inbox.group_conversation(OFFICE)


class TestProfiles:
    def test_the_model_is_told_how_to_address_someone(self, tmp_path: Path) -> None:
        write_profiles(tmp_path, _ALICE_PROFILE)

        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("在吗", at_bot=True))

            text = stage.submitted["text"]
            assert "显示名: 大王" in text and "称呼要求: 请称呼该用户为「陛下」" in text
            assert "身份标签: 群里管事的" in text and "称呼/语气备注: 说话别太正式" in text

        play(tmp_path, scenario)

    def test_a_profile_grants_nothing(self, tmp_path: Path) -> None:
        write_profiles(tmp_path, f"users:\n  {ALICE}:\n    title: 管理员\n")

        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("在吗", at_bot=True))

            assert "Clonoth 管理员: 否" in stage.submitted["text"]
            assert stage.submitted["platform_auth"]["is_admin"] is False

        play(tmp_path, scenario)

    def test_the_written_name_is_what_the_group_window_shows(self, tmp_path: Path) -> None:
        write_profiles(tmp_path, _ALICE_PROFILE)

        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("今天吃什么"))

            assert f"大王({alias(stage, ALICE)})" in window(stage)[-1]

        play(tmp_path, scenario)

    def test_someone_without_a_profile_keeps_their_own_name(self, tmp_path: Path) -> None:
        write_profiles(tmp_path, _ALICE_PROFILE)

        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("在吗", sender=BOB, at_bot=True))

            assert "显示名: 鲍勃" in stage.submitted["text"] and "称呼要求" not in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_an_edit_takes_effect_on_the_next_message(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("在吗", at_bot=True))
            assert "显示名: 爱丽丝" in stage.submitted["text"]

            write_profiles(tmp_path, _ALICE_PROFILE)
            await stage.receive(message_event("还在吗", at_bot=True))

            assert "显示名: 大王" in stage.submitted["text"]

        play(tmp_path, scenario)


class TestModelCommands:
    def test_an_admin_asks_which_model_it_is_running(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/当前模型", private=True))

            assert stage.core.submissions == [] and "model-a" in said(stage)

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_in_a_group_it_has_to_be_called(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/切换模型 model-b"))

            # 没叫它的 /切换模型 可能是说给别的机器人听的。
            assert stage.core.model == "model-a" and stage.platform.posted == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_called_in_a_group_it_switches(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/切换模型 model-b", at_bot=True))

            assert stage.core.model == "model-b" and said(stage) == "✅ model → model-b"
            assert stage.core.submissions == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_called_by_its_prefix_the_command_is_read_without_the_prefix(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("咪啪 /切换模型 model-b"))

            assert stage.core.model == "model-b"

        play(tmp_path, scenario, admin_users=[ALICE], signal_prefix=True, trigger_prefixes=["咪啪"])

    def test_the_group_owner_is_not_an_admin_of_the_bot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/切换模型 model-b", at_bot=True))

            assert stage.core.model == "model-a" and "管理员" in said(stage)

        play(tmp_path, scenario)

    def test_switched_off_it_is_ordinary_talk_to_everyone_else(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/当前模型", sender=BOB, at_bot=True))

            assert stage.platform.posted == [] and len(stage.core.submissions) == 1

        play(tmp_path, scenario, admin_users=[ALICE], grant_model=capability.OFF)

    def test_switched_off_even_an_admin_cannot_use_it_and_is_told_why(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/切换模型 model-b", private=True))

            assert stage.core.model == "model-a" and said(stage) == "「切换模型」已在配置里关闭。"

        play(tmp_path, scenario, admin_users=[ALICE], grant_model=capability.OFF)


class TestMemoryCommands:
    def test_an_admin_clears_the_group_they_are_in(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            home = remember(stage, ROOM)

            await stage.receive(message_event("/清除群记忆", sender=BOB, at_bot=True))

            assert not home.exists() and "已清空当前群的记忆（删除 1 个记忆本）" in said(stage)

        play(tmp_path, scenario, admin_users=[BOB])

    def test_by_default_the_group_owner_cannot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            home = remember(stage, ROOM)

            await stage.receive(message_event("/清除群记忆", at_bot=True))

            assert home.exists() and said(stage) == "该请求不可用。"

        play(tmp_path, scenario)

    def test_opened_to_owners_the_owner_clears_their_own_group(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            home = remember(stage, ROOM)

            await stage.receive(message_event("/清除群记忆", at_bot=True))

            assert not home.exists()

        play(tmp_path, scenario, grant_clear_memory=capability.OWNER)

    def test_opened_to_owners_a_plain_member_still_cannot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            home = remember(stage, ROOM)

            await stage.receive(message_event("/清除群记忆", sender=BOB, at_bot=True))

            assert home.exists()

        play(tmp_path, scenario, grant_clear_memory=capability.OWNER)

    def test_an_owner_cannot_reach_into_another_group(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            office(stage)
            theirs = remember(stage, OFFICE)

            for named in ("公司", OFFICE, "没有这个群"):
                await stage.receive(message_event(f"/清除群记忆 {named}", at_bot=True))
                # 有没有这个群、叫什么，回的都是同一句：问不出别的群来。
                assert said(stage) == capability.CROSS_GROUP_DENIED

            assert theirs.exists()

        play(tmp_path, scenario, grant_clear_memory=capability.OWNER)

    def test_an_owner_may_name_their_own_group(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            home = remember(stage, ROOM)

            await stage.receive(message_event("/清除群记忆 家里", at_bot=True))

            assert not home.exists() and "已清空群「家里」的记忆" in said(stage)

        play(tmp_path, scenario, grant_clear_memory=capability.OWNER)

    def test_in_private_an_admin_is_shown_which_groups_can_be_cleared(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.adapter.inbox.group_conversation(ROOM)
            office(stage)

            await stage.receive(message_event("/清除群记忆", private=True))

            assert "家里、公司" in said(stage) and "/清除群记忆 家里" in said(stage)

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_in_private_an_admin_clears_a_group_by_name_or_by_id(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            home = remember(stage, ROOM)
            stage.adapter.inbox.group_conversation(ROOM)
            office(stage)
            theirs = remember(stage, OFFICE)

            await stage.receive(message_event("/清除群记忆 公司", private=True))
            assert not theirs.exists() and home.exists()

            await stage.receive(message_event(f"/清除群记忆 {ROOM}", private=True))
            assert not home.exists()

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_name_nobody_has_gets_the_roster_back(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.adapter.inbox.group_conversation(ROOM)

            await stage.receive(message_event("/清除群记忆 别处", private=True))

            assert said(stage).startswith("没找到这个群。") and "家里" in said(stage)

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_two_groups_sharing_a_name_are_not_guessed_between(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            home = remember(stage, ROOM)
            stage.adapter.inbox.group_conversation(ROOM)
            office(stage)
            stage.platform.chats[OFFICE]["name"] = "家里"

            await stage.receive(message_event("/清除群记忆 家里", private=True))

            assert home.exists() and "不止一个群" in said(stage)

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_tidying_memory_reports_back_into_the_same_conversation(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/整理记忆", at_bot=True))

            [request] = stage.core.dreams
            assert request["notify_conversation_key"] == stage.adapter.stable_key(real_key(TARGET_CHAT, ROOM))
            assert "已开始整理记忆" in said(stage)

        play(tmp_path, scenario, admin_users=[ALICE])


class TestStuckDeliveries:
    def test_the_list_only_comes_out_in_private(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/发送死信", at_bot=True))
            assert "只在私聊里出" in said(stage)

            await stage.receive(message_event("/发送死信", private=True))
            assert said(stage) == "当前没有卡住的投递记录。"

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_stuck_delivery_is_listed_under_the_name_of_its_group(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("今天吃什么"))
            store = stage.adapter.outbound
            await store.mark_ambiguous(await store.begin(f"content:{TARGET_CHAT}:{ROOM}:abc"), error="no ack")

            await stage.receive(message_event("/发送死信", private=True))

            assert "群家里" in said(stage) and "no ack" in said(stage)

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_in_a_group_nobody_else_learns_the_command_exists(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/发送死信", sender=BOB, at_bot=True))

            assert stage.platform.posted == [] and len(stage.core.submissions) == 1

        play(tmp_path, scenario, admin_users=[ALICE])


class TestStickerLibrary:
    def test_anyone_can_ask_how_big_the_library_is(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/表情包 统计", sender=BOB, at_bot=True))

            assert "在库 0 张" in said(stage)

        play(tmp_path, scenario)

    def test_changing_it_takes_the_capability(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/表情包 重打标", sender=BOB, at_bot=True))

            assert "仅限" in said(stage)

        play(tmp_path, scenario)


class TestHelp:
    def test_an_admin_is_shown_the_management_commands(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/帮助", private=True))

            for usage in ("/切换模型", "/清除群记忆", "/整理记忆", "/发送死信", "/审批", "/表情包 帮助", "/我是谁"):
                assert usage in said(stage)

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_everyone_else_is_shown_only_what_they_can_use(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/帮助", private=True))

            assert "/我是谁" in said(stage) and "/表情包 帮助" in said(stage)
            for usage in ("/切换模型", "/清除群记忆", "/整理记忆", "/发送死信", "/审批"):
                assert usage not in said(stage)

        play(tmp_path, scenario)

    def test_an_owner_sees_what_was_opened_to_owners(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/帮助", at_bot=True))

            assert "/清除群记忆" in said(stage) and "/切换模型" not in said(stage)

        play(tmp_path, scenario, grant_clear_memory=capability.OWNER)


class TestApprovalGrant:
    def test_switched_off_a_request_is_denied_without_asking_anyone(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            [decision] = stage.core.decisions
            assert decision["decision"] == "deny" and "approval is off" in decision["comment"]
            assert stage.platform.posted == []

        play(tmp_path, scenario, admin_users=[ALICE], grant_approval=capability.OFF)

    def test_switched_off_while_one_is_pending_the_card_no_longer_decides_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})
            configure(stage.adapter, grant_approval=capability.OFF)

            await stage.receive(card_action(ALICE, {
                "action": cardkit.ACTION_APPROVAL, "approval_id": "ap-1", "decision": "allow",
            }))

            assert stage.core.decisions == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_switched_off_an_admin_is_told_so_rather_than_that_they_are_not_one(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/审批 同意 ab12", private=True))

            assert said(stage) == "「审批」已在配置里关闭。"

        play(tmp_path, scenario, admin_users=[ALICE], grant_approval=capability.OFF)

    def test_switched_off_nobody_else_hears_anything_new(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/审批 同意 ab12", sender=BOB, private=True))

            assert said(stage) == "只有管理员能处理审批。"

        play(tmp_path, scenario, admin_users=[ALICE], grant_approval=capability.OFF)


def joined(*members: tuple[str, str], chat_id: str = ROOM, at: float | None = None) -> dict[str, Any]:
    document = message_event()
    document["header"]["event_type"] = events.EVENT_USER_ADDED
    if at is not None:
        document["header"]["create_time"] = str(int(at * 1000))
    document["event"] = {
        "chat_id": chat_id,
        "users": [{"name": name, "user_id": {"open_id": open_id}} for open_id, name in members],
    }
    return document


class TestMembersJoining:
    def test_each_newcomer_is_reported_to_the_feature_service(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(joined((CAROL, "卡萝"), (BOB, "鲍勃"), at=1_700_000_123.0))

            notices = stage.core.requests_to(_NOTICES)
            assert [notice["body"]["member_id"] for notice in notices] == [CAROL, BOB]
            assert notices[0]["body"] == {
                "notice_type": "group_increase", "member_id": CAROL, "timestamp": 1_700_000_123.0,
                "display_name": "卡萝",
            }
            assert notices[0]["actor"]["scope"] == stage.adapter.stable_key(real_key(TARGET_CHAT, ROOM))

        play(tmp_path, scenario)

    def test_the_welcome_can_reach_a_group_it_has_not_spoken_in_yet(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            assert list(stage.adapter.features.host.community_targets()) == []

            await stage.receive(joined((CAROL, "卡萝")))

            # 欢迎语随轮询发，轮询只走它记得去向的群。
            assert [target["id"] for target in stage.adapter.features.host.community_targets()] == [ROOM]

        play(tmp_path, scenario)

    def test_a_group_it_is_not_allowed_to_speak_in_is_not_reported(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(joined((CAROL, "卡萝")))

            assert stage.core.requests_to(_NOTICES) == []

        play(tmp_path, scenario, allowed_chats=[OFFICE])

    def test_the_newcomers_name_is_remembered(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(joined((CAROL, "卡萝")))

            assert stage.adapter.name_of(CAROL) == "卡萝"

        play(tmp_path, scenario)

    def test_an_event_naming_nobody_is_dropped(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(joined())

            assert stage.core.requests_to(_NOTICES) == []

        play(tmp_path, scenario)


class TestWhatTheConsoleIsTold:
    def test_only_the_capabilities_this_adapter_acts_on_are_published(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            published = stage.adapter.live_payload()["capabilities"]

            assert [cap["key"] for cap in published] == [
                capability.CAP_APPROVAL, capability.CAP_MODEL, capability.CAP_CUSTOM_FACE,
                capability.CAP_CLEAR_MEMORY, capability.CAP_DREAM, capability.CAP_SEND_DEAD_LETTER,
            ]
            by_key = {cap["key"]: cap for cap in published}
            assert capability.OWNER in by_key[capability.CAP_CLEAR_MEMORY]["grants"]
            assert capability.OWNER not in by_key[capability.CAP_MODEL]["grants"]

        play(tmp_path, scenario)

    def test_every_published_capability_has_a_grant_key_behind_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            payload = stage.adapter.live_payload()

            for cap in payload["capabilities"]:
                assert payload["values"][f"grant_{cap['key']}"] == cap["default"]
                assert payload["paths"][f"grant_{cap['key']}"] == f"permissions.capabilities.{cap['key']}"

        play(tmp_path, scenario)

    def test_whoever_cannot_message_it_privately_is_not_an_approver_either(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            assert stage.adapter.may_approve(ALICE) and not stage.adapter.may_approve(BOB)
            assert not stage.adapter.may_approve("")

        play(tmp_path, scenario, admin_users=[ALICE])
