"""飞书的边写边显示：回答先出现在一张流式卡片里，写完卡片就是回复；这一轮没成的卡片撤掉。平台和核心都是替身。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from _feishu_harness import (  # noqa: E402
    BOB,
    Posted,
    Stage,
    alias,
    family,
    isolate,
    message_event,
    play,
    staged,
    until,
    window,
)
from adapters._shared import inbound_text  # noqa: E402
from adapters._shared.send_guard import SendError  # noqa: E402
from adapters.feishu import cardkit  # noqa: E402
from adapters.feishu.api import ApiError, HttpFailed  # noqa: E402
from adapters.feishu.outbound import RenderedPart, card_markdown  # noqa: E402
from adapters.feishu.streaming import card_text  # noqa: E402
from clonoth_sdk.types import OUTBOUND_NO_REPLY  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
ON: dict[str, Any] = {"enable_reply_streaming": True, "enable_working_mark": False}
_JOURNAL = "/v1/materials/journal/messages"
_STREAMING_CLOSED = 300309
_CARD_REJECTED = 300240
_RECALL_NOT_ALLOWED = 230026
_UNFINISHED = "（没写完）"


@pytest.fixture(autouse=True)
def _own_files_only(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


def cards(stage: Stage) -> list[Posted]:
    return [posted for posted in stage.platform.posted if posted.msg_type == "interactive"]


def messages(stage: Stage) -> list[str]:
    """还留在聊天里的普通消息的正文。"""
    return [posted.markdown for posted in stage.platform.standing if posted.msg_type == "post"]


def card(stage: Stage) -> dict[str, Any]:
    """最近发出去的那张回答卡片现在的样子。"""
    return stage.platform.cards[cards(stage)[-1].card_id]


def shown(stage: Stage) -> str:
    return card(stage)["body"]["elements"][0]["content"] if cards(stage) else ""


def streaming(stage: Stage) -> bool:
    return card(stage)["config"]["streaming_mode"]


def pictures(stage: Stage) -> list[str]:
    """卡片上接在正文后面的内容。"""
    return [item["content"] for item in card(stage)["body"]["elements"][1:]]


def attachment(workspace: Path, name: str, content: bytes) -> dict[str, Any]:
    path = workspace / "data" / "out" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return {"path": f"data/out/{name}"}


def drawing(workspace: Path) -> dict[str, Any]:
    return attachment(workspace, "chart.png", PNG)


def report(workspace: Path) -> dict[str, Any]:
    return attachment(workspace, "report.txt", "报告".encode())


async def write(stage: Stage, text: str, *, shows: str | None = None) -> None:
    """模型写到 text 了，等卡片跟上。shows 是卡片上该出现的字，不给就是 text 本身。"""
    await stage.writes(text)
    await until(lambda: shown(stage) == (text if shows is None else shows))


class TestCardText:
    def test_only_the_mention_is_written_differently_in_a_card(self) -> None:
        post = '**你好** <at user_id="ou_alice"></at> 和 <at user_id="all"></at>\n```py\nprint(1)\n```'

        assert card_markdown(post) == "**你好** <at id=ou_alice></at> 和 <at id=all></at>\n```py\nprint(1)\n```"

    def test_the_parts_of_one_reply_become_paragraphs(self) -> None:
        parts = [RenderedPart("第一条"), RenderedPart("", ("开心",)), RenderedPart("第二条", ("比心",))]

        assert card_text(parts) == (3, "第一条\n\n第二条")

    def test_parts_past_what_a_card_can_hold_are_left_out(self) -> None:
        long = "字" * 4000
        parts = [RenderedPart(f"甲{long}"), RenderedPart(f"乙{long}"), RenderedPart(f"丙{long}")]

        count, text = card_text(parts)

        assert count == 2 and text == f"甲{long}\n\n乙{long}"
        assert cardkit.card_size(cardkit.answer_card(content=text, streaming=True)) <= cardkit.CARD_LIMIT_BYTES

    def test_a_reply_of_stickers_only_has_no_card_text(self) -> None:
        assert card_text([RenderedPart("", ("开心",))]) == (1, "")


class TestFollowing:
    def test_nothing_changes_while_the_switch_is_off(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True))

            await stage.writes("在")
            await stage.answer("在的")

            assert cards(stage) == [] and messages(stage) == ["在的"]

        play(tmp_path, scenario, enable_working_mark=False)

    def test_the_reply_shows_up_while_it_is_being_written(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            await write(stage, "你")
            assert streaming(stage)
            await write(stage, "你好")

            await stage.answer("你好呀")

            assert shown(stage) == "你好呀" and not streaming(stage)
            assert card(stage)["config"]["summary"] == {"content": "你好呀"}
            assert len(stage.platform.posted) == 1 and stage.platform.recalled == []

        play(tmp_path, scenario, **ON)

    def test_versions_the_platform_was_too_slow_for_are_skipped(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.card_gate = asyncio.Event()
            await stage.receive(message_event("数数", private=True))
            await write(stage, "一")

            await stage.writes("一二")
            await until(lambda: any(call["path"].endswith("/content") for call in stage.platform.calls))
            await stage.writes("一二三")
            await stage.writes("一二三四")
            stage.platform.card_gate.set()
            await until(lambda: shown(stage) == "一二三四")

            assert stage.platform.card_writes[cards(stage)[0].card_id] == ["一二", "一二三四"]

        play(tmp_path, scenario, **ON)

    @pytest.mark.parametrize("written", [
        "好的 [SPL",
        "好的 [at:Us",
        "好的 [REACT:O",
        "好的 [表情:开",
        '好的 <at user_id="ou_',
        '好的 <at user_id="ou_alice">爱丽',
        '好的 <at user_id="ou_alice">爱丽丝</a',
    ])
    def test_a_marker_still_being_typed_is_held_back(self, tmp_path: Path, written: str) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            await write(stage, written, shows="好的")

        play(tmp_path, scenario, **ON)

    def test_text_that_only_looks_like_a_marker_comes_out_once_the_line_moves_on(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("比一下", private=True))

            await write(stage, "当 a < b 时", shows="当 a")
            await write(stage, "当 a < b 时\n取 arr[i", shows="当 a < b 时\n取 arr")
            await write(stage, "当 a < b 时\n取 arr[i] 的值")

        play(tmp_path, scenario, **ON)

    def test_markers_never_show_as_text(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True, message_id="om_hello"))

            await write(stage, "[REACT:OK]第一条[SPLIT]第二条[表情:开心]", shows="第一条\n\n第二条")

            # 表态要等回答定了才贴：写到一半的那一版可能被模型改掉。
            assert stage.platform.reactions == []

        play(tmp_path, scenario, **ON)

    def test_a_mention_is_written_the_way_cards_take_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("叫一下鲍勃", at_bot=True))

            await write(stage, f"[at:{alias(stage, BOB)}] 你看", shows=f"<at id={BOB}></at> 你看")

        play(tmp_path, scenario, **ON)

    def test_in_a_group_the_card_quotes_the_message_that_called_the_bot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("你觉得呢", at_bot=True, message_id="om_call"))

            await write(stage, "吃")

            [sent] = cards(stage)
            assert sent.reply_to == "om_call"

        play(tmp_path, scenario, **ON)

    def test_talk_the_bot_joins_uninvited_gets_no_card(self, tmp_path: Path) -> None:
        # 插不插话由模型定：先发了卡片又决定不开口，卡片就白发了。
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("有人知道几点开会吗", sender=BOB))
            assert stage.submitted["route_hints"]["delivery_purpose"] == "ambient"

            await stage.writes("十点")
            await stage.answer("十点", purpose="ambient")

            assert cards(stage) == [] and messages(stage) == ["十点"]

        play(tmp_path, scenario, llm_intent_enabled=True, **ON)

    def test_a_card_that_cannot_be_sent_leaves_the_reply_to_ordinary_messages(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))
            stage.platform.faults.append(ApiError(230013, "Bot has NO availability to this user"))

            await stage.writes("你")
            await until(lambda: not stage.platform.faults)
            await stage.writes("你好")
            await stage.answer("你好呀")

            assert cards(stage) == [] and messages(stage) == ["你好呀"]

        play(tmp_path, scenario, **ON)


class TestSettling:
    def test_the_finished_card_is_the_reply_on_record(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("你觉得呢", at_bot=True))
            await write(stage, "吃")

            await stage.answer("吃面")

            [sent] = cards(stage)
            assert window(stage)[-1] == stage.adapter.outbox.history_text("吃面")
            # 消息流水一条消息只收第一次写入，所以写到一半的那几版不能记。
            journal = [request["body"] for request in stage.core.requests_to(_JOURNAL) if request["body"]["direction"] == "outbound"]
            assert [(entry["message_id"], entry["text"]) for entry in journal] == [(sent.message_id, "吃面")]

        play(tmp_path, scenario, **ON)

    def test_quoting_the_card_shows_the_model_what_it_said(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("你觉得呢", at_bot=True))
            await write(stage, "吃")
            await stage.answer("吃面")

            await stage.receive(message_event("为什么", sender=BOB, parent_id=cards(stage)[0].message_id))

            assert len(stage.core.submissions) == 2
            assert f"{inbound_text.QUOTE_HEADING}\n{inbound_text.BOT_NAME}: 吃面" in stage.submitted["text"]

        play(tmp_path, scenario, **ON)

    def test_the_reaction_and_the_file_still_go_out_beside_the_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("报告呢", private=True, message_id="om_ask"))
            await write(stage, "给")

            await stage.answer("[REACT:DONE]给你", attachments=[report(tmp_path)])

            assert shown(stage) == "给你"
            assert [sent.msg_type for sent in stage.platform.posted] == ["interactive", "file"]
            assert stage.platform.reactions == [("om_ask", "DONE")]

        play(tmp_path, scenario, **ON)

    def test_the_picture_lands_on_the_card_under_the_text(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("图呢", private=True))
            await write(stage, "给")

            await stage.answer("给你", attachments=[drawing(tmp_path)])

            [key] = stage.platform.uploads
            assert shown(stage) == "给你" and pictures(stage) == [f"![图片]({key})"] and not streaming(stage)
            assert len(stage.platform.posted) == 1

            await stage.receive(message_event("颜色不对", private=True, parent_id=cards(stage)[0].message_id))
            assert "[图片: chart.png]" in stage.submitted["text"]

        play(tmp_path, scenario, **ON)

    @pytest.mark.parametrize("trouble", ["upload", "card"])
    def test_a_picture_the_card_cannot_take_goes_out_after_it(self, tmp_path: Path, trouble: str) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("图呢", private=True))
            await write(stage, "给")
            if trouble == "upload":
                stage.platform.upload_faults.append(HttpFailed("timed out", sent=False))
            else:
                # 流式先关不掉，整张换也不收。
                stage.platform.card_faults.extend([ApiError(_CARD_REJECTED, "card content invalid")] * 2)

            await stage.answer("给你", attachments=[drawing(tmp_path)])

            assert shown(stage) == "给你" and pictures(stage) == [] and not streaming(stage)
            assert [sent.msg_type for sent in stage.platform.standing] == ["interactive", "image"]

        play(tmp_path, scenario, **ON)

    def test_when_nobody_knows_whether_the_picture_landed_the_card_is_taken_back(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("图呢", private=True))
            await write(stage, "给")
            stage.platform.card_faults.extend([HttpFailed("no reply from the platform", sent=True)] * 2)

            await stage.answer("给你", attachments=[drawing(tmp_path)])

            assert stage.platform.recalled == [cards(stage)[0].message_id]
            [sent] = stage.platform.standing
            assert sent.markdown == "给你" and [part["tag"] for [part] in sent.content["zh_cn"]["content"]] == ["md", "img"]

        play(tmp_path, scenario, **ON)

    def test_a_card_whose_streaming_already_ended_is_replaced_whole(self, tmp_path: Path) -> None:
        # 流式开满十分钟平台会自己关掉，之后流式的写法它不收。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))
            await write(stage, "你")
            stage.platform.card_faults.append(ApiError(_STREAMING_CLOSED, "streaming mode is closed"))

            await stage.answer("你好呀")

            assert shown(stage) == "你好呀" and not streaming(stage)
            assert messages(stage) == [] and stage.platform.recalled == []

        play(tmp_path, scenario, **ON)

    def test_a_card_that_cannot_be_finished_is_taken_back_and_the_reply_sent_plain(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))
            await write(stage, "你")
            stage.platform.card_faults.extend([HttpFailed("timed out", sent=False), HttpFailed("timed out", sent=False)])

            await stage.answer("你好呀")

            assert stage.platform.recalled == [cards(stage)[0].message_id]
            assert messages(stage) == ["你好呀"]

        play(tmp_path, scenario, **ON)

    def test_a_reply_too_long_for_one_card_spills_into_messages(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            long = "字" * 3900
            await stage.receive(message_event("写长一点", private=True))
            await write(stage, "甲")

            await stage.answer(f"甲{long}[SPLIT]乙{long}[SPLIT]丙{long}")

            assert shown(stage) == f"甲{long}\n\n乙{long}"
            assert messages(stage) == [f"丙{long}"]

        play(tmp_path, scenario, **ON)

    def test_a_reply_with_no_words_takes_the_card_back(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("谢谢", private=True, message_id="om_thanks"))
            await write(stage, "不客气")

            await stage.answer("[REACT:HEART]")

            assert stage.platform.standing == [] and stage.platform.recalled == [cards(stage)[0].message_id]
            assert stage.platform.reactions == [("om_thanks", "HEART")]

        play(tmp_path, scenario, **ON)

    def test_deciding_not_to_reply_takes_the_card_back(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("嗯", private=True))
            await write(stage, "好")

            await stage.answer("", action_type=OUTBOUND_NO_REPLY)

            assert stage.platform.standing == []

        play(tmp_path, scenario, **ON)

    def test_a_retried_reply_neither_rewrites_nor_repeats_the_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            attachments = [drawing(tmp_path), report(tmp_path)]
            await stage.receive(message_event("图呢", private=True))
            await write(stage, "给")
            stage.platform.faults.append(HttpFailed("connection refused", sent=False))

            with pytest.raises(SendError) as failed:
                await stage.answer("给你", attachments=attachments)
            assert failed.value.retryable
            changes = [call for call in stage.platform.calls if "/cardkit/" in call["path"]]
            await stage.answer("给你", attachments=attachments)

            assert [call for call in stage.platform.calls if "/cardkit/" in call["path"]] == changes
            assert shown(stage) == "给你" and len(pictures(stage)) == 1 and not streaming(stage)
            assert [sent.msg_type for sent in stage.platform.standing] == ["interactive", "file"]

        play(tmp_path, scenario, **ON)

    @pytest.mark.parametrize(("retryable", "kept"), [(True, True), (False, False)])
    def test_an_unfinished_card_waits_only_for_a_reply_that_will_be_sent_again(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retryable: bool, kept: bool,
    ) -> None:
        async def scenario(stage: Stage) -> None:
            async def refused(*args: Any, **kwargs: Any) -> list[str]:
                raise SendError("群里现在不让发", retryable=retryable)

            await stage.receive(message_event("你好", private=True))
            await write(stage, "你")
            monkeypatch.setattr(stage.adapter.outbox, "deliver", refused)

            with pytest.raises(SendError):
                await stage.answer("你好呀")

            assert (stage.platform.recalled == []) is kept

        play(tmp_path, scenario, **ON)


class TestCutShort:
    @pytest.mark.parametrize("ending", ["preempted", "timed_out", "context_cleared"])
    def test_a_turn_that_ends_without_a_reply_takes_the_card_back(self, tmp_path: Path, ending: str) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("讲个长故事", private=True))
            await write(stage, "从前有座山")
            trigger, callbacks = stage.trigger(), stage.adapter.callbacks

            if ending == "preempted":
                await callbacks.edit_status_message(trigger, "⚡ 已被新消息打断。")
            elif ending == "timed_out":
                await callbacks.delete_status_message(trigger)
            else:
                await callbacks.on_context_reset(trigger.conversation_key, "clear", [trigger])

            assert stage.platform.recalled == [cards(stage)[0].message_id]

        play(tmp_path, scenario, **ON)

    def test_a_card_that_cannot_be_recalled_is_marked_unfinished(self, tmp_path: Path) -> None:
        # 撤回要另开一项权限，没开的应用撤不掉。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("讲个长故事", private=True))
            await write(stage, "从前有座山")
            stage.platform.recall_faults.append(ApiError(_RECALL_NOT_ALLOWED, "no permission to recall"))

            await stage.adapter.callbacks.edit_status_message(stage.trigger(), "⚡ 已被新消息打断。")

            assert stage.platform.recalled == []
            assert shown(stage).startswith("从前有座山") and _UNFINISHED in shown(stage)
            assert not streaming(stage)

        play(tmp_path, scenario, **ON)

    def test_a_reply_that_comes_after_the_card_was_taken_back_is_sent_plain(self, tmp_path: Path) -> None:
        # 清空上下文时还在飞的回复照发。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))
            await write(stage, "你")
            trigger = stage.trigger()
            await stage.adapter.callbacks.on_context_reset(trigger.conversation_key, "clear", [trigger])

            await stage.answer("你好呀")

            assert messages(stage) == ["你好呀"] and len(cards(stage)) == 1

        play(tmp_path, scenario, **ON)

    def test_shutting_down_takes_unfinished_cards_back(self, tmp_path: Path) -> None:
        async def run() -> Stage:
            async with staged(tmp_path, **ON) as stage:
                await stage.receive(message_event("讲个长故事", private=True))
                await write(stage, "从前有座山")
            return stage

        stage = asyncio.run(run())

        assert stage.platform.recalled == [cards(stage)[0].message_id]

    def test_a_finished_card_is_left_alone_when_the_turn_is_closed_again(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))
            await write(stage, "你")
            trigger = stage.trigger()
            await stage.answer("你好呀")

            await stage.adapter.callbacks.edit_status_message(trigger, "⚠️ 任务已取消。")

            assert stage.platform.recalled == [] and shown(stage) == "你好呀"

        play(tmp_path, scenario, **ON)
