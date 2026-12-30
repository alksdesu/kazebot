"""飞书的连发合并：同一个人接着发的几条并成一条再交给核心，窗口里的落盘，重启不丢。"""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from typing import Any, Mapping

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(_ROOT), str(_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from _feishu_harness import (  # noqa: E402
    ALICE,
    APP_ID,
    BOB,
    ROOM,
    Stage,
    alias,
    family,
    isolate,
    message_event,
    play,
    staged,
    until,
)
from adapters._shared import inbound_text  # noqa: E402
from adapters.feishu.pending import Pending  # noqa: E402
from platforms.builtin import FEISHU  # noqa: E402
from platforms.descriptor import CHANNEL_GROUP  # noqa: E402
from platforms.inbound import InboundConversation, InboundFacts, InboundSender  # noqa: E402

WINDOW = {"merge_window_sec": 0.2, "merge_max_wait_sec": 1.0}
LONG_WINDOW = {"merge_window_sec": 30.0, "merge_max_wait_sec": 60.0}
APPENDED = "【排队期间追加消息】"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


def message_id(document: Mapping[str, Any]) -> str:
    return document["event"]["message"]["message_id"]


async def arrive(stage: Stage, *documents: Mapping[str, Any]) -> None:
    """几条消息挨着到，不等前一条处理完。"""
    for document in documents:
        stage.platform.hear(document)
        await stage.adapter.handle_event(document)


async def flurry(stage: Stage, *documents: Mapping[str, Any]) -> None:
    await arrive(stage, *documents)
    await stage.adapter.drained()


def staged_rows(stage: Stage) -> list[dict[str, Any]]:
    return stage.adapter.features.burst_store.recover(APP_ID, time.time() + 60)


def _pending(text: str, *, ref: str, ambient: bool = False, stamp: float | None = None) -> Pending:
    facts = InboundFacts(
        sender=InboundSender(platform_id=ALICE, alias="UserA"),
        conversation=InboundConversation(
            platform=FEISHU.id, channel="feishu_group", kind=CHANNEL_GROUP, raw_id=ROOM,
            conversation_key="feishu_group:" + "a" * 24, real_conversation_key=f"feishu_group:{ROOM}",
        ),
        self_id=APP_ID, message_id=ref, text=text,
    )
    request = inbound_text.request_line("爱丽丝", "UserA", text)
    return Pending(
        bot=None, facts=facts,
        text=inbound_text.compose(identity=["UserA"], request=request, ambient=ambient, now=0.0),
        merge_text=request, user_text=text, attachments=[], ambient=ambient, trigger_source="llm_intent" if ambient else "at",
        refs=[ref], history_watermark=7, stamp=stamp,
    )


class TestPrivateBursts:
    def test_what_one_person_sends_in_a_row_reaches_the_core_as_one(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.names[ALICE] = "爱丽丝"
            stage.core.settings.update(WINDOW)
            first, second = message_event("帮我查一下", private=True), message_event("明天的天气", private=True)

            await flurry(stage, first, second)

            [sent] = stage.core.submissions
            name = alias(stage, ALICE)
            assert sent["text"].endswith(f"{inbound_text.REPLY_REQUEST}\n\n{APPENDED}\n爱丽丝（{name}）: 明天的天气")
            assert "帮我查一下" in sent["request_text"] and "明天的天气" in sent["request_text"]
            assert sent["route_hints"]["source_message_refs"] == [message_id(first), message_id(second)]
            # 回的是最后那条：表态贴在它上面。
            assert sent["message_id"] == message_id(second)
            assert stage.trigger().platform_data["target"]["source"] == message_id(second)
            assert staged_rows(stage) == []

        play(tmp_path, scenario)

    def test_a_message_after_the_window_closed_is_a_turn_of_its_own(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.core.settings.update(WINDOW)

            await stage.receive(message_event("帮我查一下", private=True))
            await stage.receive(message_event("明天的天气", private=True))

            assert len(stage.core.submissions) == 2
            assert not any(APPENDED in sent["text"] for sent in stage.core.submissions)

        play(tmp_path, scenario)

    def test_a_correction_is_handed_over_as_one(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.core.settings.update(WINDOW)

            await flurry(stage, message_event("订明天的票", private=True), message_event("不对，订后天的", private=True))

            [sent] = stage.core.submissions
            assert "以这条更正为准" in sent["text"] and APPENDED not in sent["text"]

        play(tmp_path, scenario)

    def test_a_conversation_without_a_window_hands_each_message_over_at_once(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await flurry(stage, message_event("帮我查一下", private=True), message_event("明天的天气", private=True))

            assert len(stage.core.submissions) == 2
            assert not stage.adapter.features.burst_store.path.exists()

        play(tmp_path, scenario)


class TestGroupBursts:
    def test_the_caller_does_not_have_to_call_it_again_to_go_on(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings.update(WINDOW)
            first, second = message_event("帮我查一下", at_bot=True), message_event("明天的天气")

            await flurry(stage, first, second)

            [sent] = stage.core.submissions
            assert sent["text"].endswith(f"{APPENDED}\n爱丽丝（{alias(stage, ALICE)}）: 明天的天气")
            assert sent["route_hints"]["delivery_purpose"] == "direct"
            assert sent["route_hints"]["source_message_refs"] == [message_id(first), message_id(second)]

        play(tmp_path, scenario)

    def test_somebody_else_cutting_in_ends_the_window(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings.update(LONG_WINDOW)
            first, second = message_event("帮我查一下", at_bot=True), message_event("我也要问", sender=BOB, at_bot=True)

            await arrive(stage, first, second)
            await until(lambda: len(stage.core.submissions) == 1)

            # 别人一开口，前一个人等着的那条立刻交出去，不并。
            assert stage.core.submissions[0]["message_id"] == message_id(first)
            assert APPENDED not in stage.core.submissions[0]["text"]
            [waiting] = staged_rows(stage)
            assert waiting["user_text"] == "我也要问"

        play(tmp_path, scenario)

    def test_an_unrelated_line_from_the_caller_is_not_dragged_in_after_the_window(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.settings.update(WINDOW)

            await stage.receive(message_event("帮我查一下", at_bot=True))
            await stage.receive(message_event("今天真冷"))

            assert len(stage.core.submissions) == 1

        play(tmp_path, scenario)


class TestSurvivingARestart:
    def test_a_message_still_in_the_window_is_handed_over_after_a_restart(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("adapters.feishu.adapter._CLOSE_GRACE_SEC", 0.05)

        async def run() -> None:
            waiting = message_event("帮我记一下", private=True)
            async with staged(tmp_path) as before:
                before.core.settings.update(LONG_WINDOW)
                await arrive(before, waiting)
                await until(lambda: before.adapter.features.coordinator.bursts)
                assert before.core.submissions == []
            async with staged(tmp_path) as after:
                await after.adapter.features.recover_bursts(after.adapter.bot)

                [sent] = after.core.submissions
                assert sent["message_id"] == message_id(waiting) and "帮我记一下" in sent["text"]
                assert sent["route_hints"]["source_message_refs"] == [message_id(waiting)]
                assert after.trigger().platform_data["target"]["source"] == message_id(waiting)
                assert staged_rows(after) == []

        asyncio.run(run())

    def test_a_cleared_conversation_drops_what_was_waiting(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.core.settings.update(LONG_WINDOW)
            await arrive(stage, message_event("帮我记一下", private=True))
            await until(lambda: stage.adapter.features.coordinator.bursts)
            [conversation_key] = stage.adapter.features.coordinator.bursts

            await stage.adapter.callbacks.on_context_reset(conversation_key, "clear", [])
            await stage.adapter.drained()

            assert stage.core.submissions == []
            assert staged_rows(stage) == []

        play(tmp_path, scenario)


class TestAbsorbing:
    def test_a_request_absorbing_an_interjection_stays_a_request(self) -> None:
        waiting, later = _pending("帮我查一下", ref="m1"), _pending("好冷", ref="m2", ambient=True, stamp=5.0)

        refunded = waiting.absorb(later)

        assert (waiting.ambient, waiting.purpose, refunded) == (False, "direct", None)
        assert waiting.text.endswith(f"{inbound_text.REPLY_REQUEST}\n\n{APPENDED}\n{later.merge_text}")
        assert (waiting.refs, waiting.user_text) == (["m1", "m2"], "帮我查一下\n好冷")
        assert (waiting.facts.message_id, waiting.trigger_source, waiting.stamp) == ("m2", "llm_intent", 5.0)

    def test_an_interjection_absorbing_a_request_becomes_one(self) -> None:
        waiting, later = _pending("好冷", ref="m1", ambient=True, stamp=5.0), _pending("帮我查一下", ref="m2")

        refunded = waiting.absorb(later)

        # 两条并成一轮只回一次，插话那条记下的主动回复要退。
        assert (waiting.ambient, refunded, waiting.stamp) == (False, 5.0, None)
        assert inbound_text.INTERJECT_REQUEST not in waiting.text and inbound_text.REPLY_REQUEST in waiting.text

    def test_the_watermark_stays_where_the_first_message_left_it(self) -> None:
        waiting, later = _pending("一", ref="m1"), _pending("二", ref="m2")
        later.history_watermark = 12

        waiting.absorb(later)

        assert waiting.history_watermark == 7

    def test_nobody_is_merged_with_a_sender_it_cannot_tell(self) -> None:
        known, unknown = _pending("一", ref="m1"), _pending("二", ref="m2")
        unknown.facts = InboundFacts(
            sender=InboundSender(platform_id=""), conversation=known.facts.conversation,
            self_id=APP_ID, message_id="m2", text="二",
        )

        assert known.merge_identity() is not None and unknown.merge_identity() is None
