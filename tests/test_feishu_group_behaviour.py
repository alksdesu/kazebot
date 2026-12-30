"""飞书群里和别的渠道一样该有的几样：群协作的回复策略、跟复读、刚发的图和文件找得回来、没回的消息带的附件照样登记。"""
from __future__ import annotations

import asyncio
import sys
import time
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
    family,
    isolate,
    mention,
    message_event,
    play,
    until,
)
from adapters._shared import response_policy  # noqa: E402
from adapters._shared.attachment_policy import IMAGE_UNBOUND_HINT  # noqa: E402
from adapters.feishu.api import HttpFailed  # noqa: E402
from adapters.feishu.api import Download  # noqa: E402
from clonoth_sdk.types import IntentVerdict  # noqa: E402

CAROL = "ou_carol"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
_DECISIONS = "/v1/community/decisions"
_JOURNAL = "/v1/materials/journal/messages"
_REGISTER = "/v1/materials/sources/register"
_RESOURCES_PATH = "/resources/"
# 没人叫它也接话，两条之间不设冷却，也不看它在不在场：剩下的只有回复策略自己的规矩。
_OPEN_FLOOR = {
    "llm_intent_enabled": True, "cooldown_group_sec": 0, "cooldown_user_sec": 0, "presence_enabled": False,
}
_POLICY = {"response_policy_enabled": True, "interject_presence": False}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


def decisions(stage: Stage) -> list[str]:
    return [request["body"]["action"] for request in stage.core.requests_to(_DECISIONS)]


def downloads(stage: Stage) -> list[dict[str, Any]]:
    return [call for call in stage.platform.calls if _RESOURCES_PATH in call["path"]]


class TestResponsePolicy:
    def test_someone_calling_it_is_put_to_the_judge_too(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = dict(_POLICY)
            stage.core.verdict = IntentVerdict(agreed=True, decided=True, action="short_reply", reason="一句话的事")

            await stage.receive(message_event("几点开会", at_bot=True))

            assert len(stage.core.judged) == 1
            assert stage.submitted["route_hints"]["response_action"] == "short_reply"
            assert decisions(stage) == ["short_reply"]

        play(tmp_path, scenario)

    def test_without_the_policy_the_reply_is_an_ordinary_one(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("几点开会", at_bot=True))

            assert stage.core.judged == [] and decisions(stage) == []
            assert stage.submitted["route_hints"]["response_action"] == "reply"

        play(tmp_path, scenario)

    def test_whoever_called_it_is_never_left_hanging(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = dict(_POLICY)
            stage.core.verdict = IntentVerdict(agreed=False, decided=True, reason="看着不像在问它")

            await stage.receive(message_event("几点开会", at_bot=True))

            assert stage.submitted["route_hints"]["response_action"] == "task"

        play(tmp_path, scenario)

    def test_a_command_is_not_judged(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = dict(_POLICY)

            await stage.receive(message_event("/不认识的指令", at_bot=True))

            assert stage.core.judged == [] and len(stage.core.submissions) == 1

        play(tmp_path, scenario)

    def test_a_reaction_can_be_the_whole_answer(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = dict(_POLICY)
            stage.core.verdict = IntentVerdict(agreed=True, decided=True, action="react", reaction_id="HEART")

            await stage.receive(message_event("今天真顺", sender=BOB, message_id="om_good_day"))

            assert stage.core.submissions == []
            assert stage.platform.reactions == [("om_good_day", "HEART")]
            assert decisions(stage) == ["react"]

        play(tmp_path, scenario, **_OPEN_FLOOR)

    def test_a_reaction_that_did_not_land_becomes_a_short_reply(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = dict(_POLICY)
            stage.core.verdict = IntentVerdict(agreed=True, decided=True, action="react", reaction_id="HEART")
            stage.platform.reaction_faults.append(HttpFailed("timed out", sent=False))

            await stage.receive(message_event("今天真顺", sender=BOB))

            assert stage.submitted["route_hints"]["response_action"] == "short_reply"
            assert decisions(stage) == ["react", "short_reply"]

        play(tmp_path, scenario, **_OPEN_FLOOR)

    def test_with_reactions_switched_off_it_says_a_few_words_instead(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = dict(_POLICY)
            stage.core.verdict = IntentVerdict(agreed=True, decided=True, action="react", reaction_id="HEART")

            await stage.receive(message_event("今天真顺", sender=BOB))

            assert stage.platform.reactions == []
            assert stage.submitted["route_hints"]["response_action"] == "short_reply"

        play(tmp_path, scenario, enable_reactions=False, **_OPEN_FLOOR)

    def test_the_judge_is_told_which_reactions_it_may_choose(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = dict(_POLICY)

            await stage.receive(message_event("今天真顺", sender=BOB))

            assert "[REACT:ID]" in stage.core.judged[-1]["context_lines"][-1]

        play(tmp_path, scenario, **_OPEN_FLOOR)

    def test_the_reactions_are_not_listed_when_the_policy_is_off(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("今天真顺", sender=BOB))

            assert not any("[REACT:ID]" in line for line in stage.core.judged[-1]["context_lines"])

        play(tmp_path, scenario, **_OPEN_FLOOR)

    def test_uninvited_replies_stop_at_the_per_minute_budget(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = {**_POLICY, "reply_budget_per_minute": 1}

            await stage.receive(message_event("今天真顺", sender=BOB))
            await stage.receive(message_event("明天也会顺的", sender=ALICE))

            assert len(stage.core.submissions) == 1
            assert decisions(stage) == ["reply", "ignore"]

        play(tmp_path, scenario, **_OPEN_FLOOR)

    def test_the_budget_does_not_hold_back_someone_calling_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = {**_POLICY, "reply_budget_per_minute": 1}

            await stage.receive(message_event("今天真顺", sender=BOB))
            await stage.receive(message_event("几点开会", sender=ALICE, at_bot=True))

            assert len(stage.core.submissions) == 2

        play(tmp_path, scenario, **_OPEN_FLOOR)

    def test_a_follow_up_goes_the_way_of_the_message_it_adds_to(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = {**_POLICY, "merge_window_sec": 0.2, "merge_max_wait_sec": 1}
            stage.core.verdict = IntentVerdict(agreed=True, decided=True, action="task", reason="要查东西")

            first = asyncio.ensure_future(stage.receive(message_event("帮我查下明天的天气", at_bot=True)))
            await until(lambda: stage.adapter.features.coordinator.bursts)
            await stage.receive(message_event("要北京的"))
            await first

            assert len(stage.core.submissions) == 1 and len(stage.core.judged) == 1
            assert stage.submitted["route_hints"]["response_action"] == "task"
            assert decisions(stage) == ["task", "task"]

        play(tmp_path, scenario)


class TestMergedActions:
    @pytest.mark.parametrize(("first", "second", "merged"), [
        ("task", "short_reply", "task"),
        ("short_reply", "reply", "reply"),
        ("short_reply", "short_reply", "short_reply"),
        ("", "short_reply", "reply"),
    ])
    def test_the_weightier_of_the_two_wins(self, first: str, second: str, merged: str) -> None:
        assert response_policy.merged_action(first, second) == merged


class TestEcho:
    def test_three_people_saying_the_same_thing_get_a_fourth(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            for sender in (ALICE, BOB, CAROL):
                await stage.receive(message_event("哈哈哈", sender=sender))

            [posted] = stage.platform.posted
            assert (posted.msg_type, posted.content, posted.receive_id) == ("text", {"text": "哈哈哈"}, ROOM)
            assert stage.core.submissions == []

        play(tmp_path, scenario, enable_echo=True)

    def test_one_person_repeating_themselves_is_not_a_chorus(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            for _ in range(4):
                await stage.receive(message_event("哈哈哈", sender=ALICE))

            assert stage.platform.posted == []

        play(tmp_path, scenario, enable_echo=True)

    def test_it_joins_in_once_and_then_lets_it_go(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            for sender in (ALICE, BOB, CAROL, ALICE, BOB, CAROL):
                await stage.receive(message_event("哈哈哈", sender=sender))

            assert len(stage.platform.posted) == 1

        play(tmp_path, scenario, enable_echo=True, echo_cooldown_sec=0)

    def test_something_aimed_at_a_person_is_not_repeated(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            for sender in (ALICE, BOB, CAROL):
                await stage.receive(message_event("@_user_1 快来", sender=sender, mentions=[mention(1, "ou_dave", "戴夫")]))
            for sender in (ALICE, BOB, CAROL):
                await stage.receive(message_event("同意", sender=sender, parent_id="om_proposal"))

            assert stage.platform.posted == []

        play(tmp_path, scenario, enable_echo=True)

    def test_it_is_off_unless_switched_on(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            for sender in (ALICE, BOB, CAROL):
                await stage.receive(message_event("哈哈哈", sender=sender))

            assert stage.platform.posted == []

        play(tmp_path, scenario)

    def test_a_group_under_the_response_policy_is_not_echoed(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings = dict(_POLICY)
            stage.core.verdict = IntentVerdict(agreed=False, decided=True)

            for sender in (ALICE, BOB, CAROL):
                await stage.receive(message_event("哈哈哈", sender=sender))

            assert stage.platform.posted == []

        play(tmp_path, scenario, enable_echo=True)

    def test_a_silenced_group_is_not_echoed(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.quiet = {"mode": "silent", "expires_at": time.time() + 600}

            for sender in (ALICE, BOB, CAROL):
                await stage.receive(message_event("哈哈哈", sender=sender))

            assert stage.platform.posted == []

        play(tmp_path, scenario, enable_echo=True)


class TestPicturesSentAMomentAgo:
    def test_a_question_about_a_picture_finds_the_one_just_sent(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.resources["img_in"] = Download(PNG, "image/png")
            await stage.receive(message_event(message_type="image", content={"image_key": "img_in"}))
            assert stage.core.submissions == [] and downloads(stage) == []

            await stage.receive(message_event("看看这张图里写了什么", at_bot=True))

            [attachment] = stage.submitted["attachments"]
            assert attachment["type"] == "image"
            assert IMAGE_UNBOUND_HINT not in stage.submitted["text"]

        play(tmp_path, scenario, image_wait_after_text_sec=0)

    def test_someone_elses_picture_is_not_picked_up(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.resources["img_in"] = Download(PNG, "image/png")
            await stage.receive(message_event(sender=BOB, message_type="image", content={"image_key": "img_in"}))

            await stage.receive(message_event("看看这张图里写了什么", sender=ALICE, at_bot=True))

            assert stage.submitted["attachments"] is None
            # 没图可看就说没图，不让模型照着聊天记录猜。
            assert IMAGE_UNBOUND_HINT in stage.submitted["text"]

        play(tmp_path, scenario, image_wait_after_text_sec=0)

    def test_a_reply_to_another_message_keeps_to_what_it_quotes(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.resources["img_in"] = Download(PNG, "image/png")
            await stage.receive(message_event(message_type="image", content={"image_key": "img_in"}))

            await stage.receive(message_event("这张图呢", at_bot=True, parent_id="om_something_else"))

            assert stage.submitted["attachments"] is None

        play(tmp_path, scenario, image_wait_after_text_sec=0)

    def test_the_picture_may_arrive_just_after_the_words(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["img_in"] = Download(PNG, "image/png")

            asked = asyncio.ensure_future(stage.receive(message_event("帮我看看这张截图", private=True)))
            await asyncio.sleep(0.05)
            stage.platform.hear(picture := message_event(private=True, message_type="image", content={"image_key": "img_in"}))
            await stage.adapter.handle_event(picture)
            await asked

            asking = next(sent for sent in stage.core.submissions if "截图" in sent["request_text"])
            assert [attachment["type"] for attachment in asking["attachments"]] == ["image"]

        play(tmp_path, scenario, image_wait_after_text_sec=0.3)

    def test_a_file_just_sent_is_found_by_naming_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.resources["file_in"] = Download(b"a,b\n1,2\n", "text/csv")
            await stage.receive(message_event(message_type="file", content={"file_key": "file_in", "file_name": "q3.csv"}))

            await stage.receive(message_event("读一下文件里第二行", at_bot=True))

            [attachment] = stage.submitted["attachments"]
            assert (attachment["type"], attachment["name"]) == ("file", "q3.csv")

        play(tmp_path, scenario)

    def test_clearing_the_context_forgets_what_was_sent_before(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["img_in"] = Download(PNG, "image/png")
            await stage.receive(message_event(private=True, message_type="image", content={"image_key": "img_in"}))
            conversation_key = stage.submitted["conversation_key"]

            await stage.adapter.callbacks.on_context_reset(conversation_key, "clear", [])
            await stage.receive(message_event("刚才那张图片呢", private=True))

            assert stage.submitted["attachments"] is None

        play(tmp_path, scenario, image_wait_after_text_sec=0)


class TestAttachmentsNobodyAnswered:
    def test_a_journalled_group_keeps_what_was_posted_in_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.feature_replies[_JOURNAL] = {"recorded": True}
            stage.platform.resources["file_in"] = Download(b"a,b\n1,2\n", "text/csv")

            await stage.receive(message_event(message_type="file", content={"file_key": "file_in", "file_name": "q3.csv"}))

            assert stage.core.submissions == []
            [registered] = stage.core.requests_to(_REGISTER)
            assert registered["body"]["name"] == "q3.csv"
            assert (tmp_path / registered["body"]["path"]).read_bytes() == b"a,b\n1,2\n"

        play(tmp_path, scenario)

    def test_a_group_without_a_journal_downloads_nothing(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.resources["file_in"] = Download(b"a,b\n1,2\n", "text/csv")

            await stage.receive(message_event(message_type="file", content={"file_key": "file_in", "file_name": "q3.csv"}))

            assert downloads(stage) == [] and stage.core.requests_to(_REGISTER) == []

        play(tmp_path, scenario)
