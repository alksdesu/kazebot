"""飞书事件的信封、去重，和各种消息内容读成给模型的文字。"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters.feishu import events  # noqa: E402
from adapters.feishu.events import Mention, SeenEvents, dedupe_key, incoming_message, parse_event  # noqa: E402
from adapters.feishu.message_content import (  # noqa: E402
    MEDIA_AUDIO,
    MEDIA_FILE,
    MEDIA_IMAGE,
    MEDIA_VIDEO,
    Readable,
    Resource,
    readable,
)

_BOT = "ou_bot"
_TENANT = "tenant-home"


def _envelope(body: dict[str, Any], *, kind: str = events.EVENT_MESSAGE, event_id: str = "ev-1", **header: Any) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id, "event_type": kind, "create_time": "1608725989000",
            "app_id": "cli_test", "tenant_key": _TENANT, **header,
        },
        "event": body,
    }


def _message_event(
    content: Any = None, *, message_type: str = "text", chat_type: str = "group", mentions: list[dict[str, Any]] | None = None,
    sender_tenant: str = _TENANT, sender_type: str = "user", **message: Any,
) -> dict[str, Any]:
    payload = content if isinstance(content, str) else json.dumps(content if content is not None else {"text": "hi"})
    body: dict[str, Any] = {
        "sender": {
            "sender_id": {"open_id": "ou_sender", "union_id": "on_sender"},
            "sender_type": sender_type, "tenant_key": sender_tenant,
        },
        "message": {
            "message_id": "om_1", "chat_id": "oc_1", "chat_type": chat_type, "message_type": message_type,
            "content": payload, "create_time": "1609073151345", **message,
        },
    }
    if mentions is not None:
        body["message"]["mentions"] = mentions
    return _envelope(body)


def _mention(index: int, open_id: str, name: str, kind: str = "user") -> dict[str, Any]:
    return {"key": f"@_user_{index}", "id": {"open_id": open_id}, "mentioned_type": kind, "name": name}


def _incoming(*args: Any, **kwargs: Any) -> events.IncomingMessage:
    message = incoming_message(parse_event(_message_event(*args, **kwargs)))
    assert message is not None
    return message


def _read(*args: Any, **kwargs: Any) -> Readable:
    return readable(_incoming(*args, **kwargs), bot_open_id=_BOT, name_of=lambda mention: mention.name)


class TestEnvelope:
    def test_a_v2_envelope_is_read(self) -> None:
        event = parse_event(_envelope({"x": 1}, kind="im.chat.updated_v1"))

        assert event == events.Event("ev-1", "im.chat.updated_v1", 1608725989.0, "cli_test", _TENANT, {"x": 1})

    @pytest.mark.parametrize("document", [
        None, "text", [], {},
        # 1.0 版本的事件：同一件事两个版本都处理会做两遍。
        {"uuid": "u", "ts": "1", "event": {"type": "message"}},
        {"schema": "2.0", "header": {}, "event": {}},
        {"schema": "1.0", "header": {"event_type": "x"}},
    ])
    def test_anything_else_is_not_an_event(self, document: Any) -> None:
        assert parse_event(document) is None

    def test_an_unreadable_time_is_zero_rather_than_a_crash(self) -> None:
        assert parse_event(_envelope({}, create_time="soon")).created_at == 0.0


class TestDeduplication:
    def test_a_message_is_recognised_by_its_message_id(self) -> None:
        # 官方要求收消息按 message_id 去重：同一条消息重推时 event_id 不保证相同。
        first = parse_event(_message_event())
        again = parse_event({**_message_event(), "header": {**_message_event()["header"], "event_id": "ev-2"}})

        assert dedupe_key(first) == dedupe_key(again) == "message:om_1"

    def test_other_events_are_recognised_by_their_event_id(self) -> None:
        assert dedupe_key(parse_event(_envelope({}, kind="im.chat.updated_v1", event_id="ev-9"))) == "event:ev-9"

    def test_an_event_without_any_id_has_no_key(self) -> None:
        assert dedupe_key(parse_event(_envelope({}, kind="im.chat.updated_v1", event_id=""))) == ""

    def test_a_key_is_new_once(self) -> None:
        seen = SeenEvents()

        assert [seen.first_time("a"), seen.first_time("a"), seen.first_time("b")] == [True, False, True]

    def test_an_event_without_a_key_is_always_processed(self) -> None:
        seen = SeenEvents()

        assert seen.first_time("") and seen.first_time("")

    def test_a_key_is_remembered_past_the_last_redelivery(self) -> None:
        now = [0.0]
        seen = SeenEvents(clock=lambda: now[0])
        seen.first_time("a")

        # 平台最晚在 6 小时后还会重推一次。
        now[0] = 6 * 3600 + 60
        assert seen.first_time("a") is False
        now[0] = 7 * 3600 + 1
        assert seen.first_time("a") is True

    def test_the_oldest_keys_make_room_when_full(self) -> None:
        seen = SeenEvents(capacity=2)
        for key in ("a", "b", "c"):
            seen.first_time(key)

        assert [seen.first_time("b"), seen.first_time("c"), seen.first_time("a")] == [False, False, True]

    def test_a_repeat_does_not_push_anything_out(self) -> None:
        seen = SeenEvents(capacity=2)
        seen.first_time("a")
        seen.first_time("b")

        assert seen.first_time("b") is False and seen.first_time("a") is False


class TestIncomingMessage:
    def test_the_fields_the_adapter_routes_by(self) -> None:
        message = _incoming(
            {"text": "@_user_1 你好"}, mentions=[_mention(1, _BOT, "咪啪", "bot")],
            parent_id="om_p", root_id="om_r", thread_id="omt_1",
        )

        assert (message.message_id, message.chat_id, message.is_group, message.message_type) == ("om_1", "oc_1", True, "text")
        assert message.content == {"text": "@_user_1 你好"}
        assert message.mentions == (Mention("@_user_1", _BOT, "咪啪", True),)
        assert (message.sender_id, message.sender_is_bot, message.external) == ("ou_sender", False, False)
        assert (message.parent_id, message.root_id, message.thread_id) == ("om_p", "om_r", "omt_1")
        assert message.sent_at == 1609073151.345

    def test_a_p2p_chat_is_not_a_group(self) -> None:
        assert _incoming(chat_type="p2p").is_group is False

    def test_a_sender_from_another_tenant_is_external(self) -> None:
        assert _incoming(sender_tenant="tenant-elsewhere").external is True

    def test_another_bot_is_told_apart_from_a_person(self) -> None:
        assert _incoming(sender_type="bot").sender_is_bot is True

    def test_fields_the_platform_leaves_out_are_empty(self) -> None:
        message = _incoming()

        assert (message.mentions, message.parent_id, message.root_id, message.thread_id) == ((), "", "", "")

    def test_a_merged_forward_carries_a_fixed_sentence_instead_of_json(self) -> None:
        assert _incoming("Merged and Forwarded Message", message_type="merge_forward").content == {
            "text": "Merged and Forwarded Message",
        }

    def test_a_recalled_message_has_no_content(self) -> None:
        assert _incoming("").content == {}

    @pytest.mark.parametrize("missing", ["message_id", "chat_id"])
    def test_a_message_without_its_ids_is_dropped(self, missing: str) -> None:
        document = _message_event()
        del document["event"]["message"][missing]

        assert incoming_message(parse_event(document)) is None

    def test_a_message_without_a_sender_is_dropped(self) -> None:
        document = _message_event()
        document["event"]["sender"]["sender_id"] = {}

        assert incoming_message(parse_event(document)) is None

    def test_a_mention_without_an_open_id_is_ignored(self) -> None:
        message = _incoming(mentions=[{"key": "@_user_1", "id": {}, "name": "x"}, _mention(2, "ou_2", "乙")])

        assert [mention.open_id for mention in message.mentions] == ["ou_2"]

    def test_the_event_time_stands_in_for_a_missing_message_time(self) -> None:
        document = _message_event()
        del document["event"]["message"]["create_time"]

        assert incoming_message(parse_event(document)).sent_at == 1608725989.0


class TestReadingText:
    def test_plain_text_is_kept(self) -> None:
        assert _read({"text": "今天吃什么\n火锅？"}) == Readable("今天吃什么\n火锅？")

    def test_a_mention_of_the_bot_is_removed_and_noted(self) -> None:
        got = _read({"text": "@_user_1 帮我看看"}, mentions=[_mention(1, _BOT, "咪啪", "bot")])

        assert (got.text, got.mentions_bot, got.mentioned) == ("帮我看看", True, ())

    def test_other_people_are_named_and_listed_in_order(self) -> None:
        got = _read(
            {"text": "@_user_2 和 @_user_1 还有 @_user_2 来一下"},
            mentions=[_mention(1, "ou_a", "甲"), _mention(2, "ou_b", "乙")],
        )

        assert got.text == "@乙 和 @甲 还有 @乙 来一下"
        assert (got.mentioned, got.mentions_bot) == (("ou_b", "ou_a"), False)

    def test_ten_does_not_get_cut_into_one_and_zero(self) -> None:
        mentions = [_mention(1, "ou_1", "一"), _mention(10, "ou_10", "十")]

        assert _read({"text": "@_user_10 @_user_1"}, mentions=mentions).text == "@十 @一"

    def test_everyone_is_spelled_out(self) -> None:
        got = _read({"text": "@_all 开会"})

        assert (got.text, got.mentions_everyone) == ("@全体成员 开会", True)

    def test_a_placeholder_nobody_explains_is_left_alone(self) -> None:
        assert _read({"text": "@_user_7 在吗"}).text == "@_user_7 在吗"

    def test_the_caller_decides_how_people_are_called(self) -> None:
        message = _incoming({"text": "@_user_1 好"}, mentions=[_mention(1, "ou_a", "")])

        got = readable(message, bot_open_id=_BOT, name_of=lambda mention: mention.name or "UserK")

        assert got.text == "@UserK 好"

    def test_code_indentation_survives(self) -> None:
        assert _read({"text": "看这段：\n    if x:\n        pass"}).text == "看这段：\n    if x:\n        pass"


class TestReadingRichText:
    def _post(self, *paragraphs: list[dict[str, Any]], title: str = "", **kwargs: Any) -> Readable:
        return _read({"title": title, "content": list(paragraphs)}, message_type="post", **kwargs)

    def test_paragraphs_become_lines_under_the_title(self) -> None:
        got = self._post(
            [{"tag": "text", "text": "第一段"}, {"tag": "text", "text": "接着"}],
            [],
            [{"tag": "text", "text": "第三段"}],
            title="周报",
        )

        assert got.text == "周报\n第一段接着\n\n第三段"

    def test_an_empty_title_leaves_no_blank_line(self) -> None:
        assert self._post([{"tag": "text", "text": "正文"}]).text == "正文"

    def test_links_keep_their_target(self) -> None:
        got = self._post([{"tag": "a", "text": "文档", "href": "https://example.com/a"}, {"tag": "a", "href": "https://b"}])

        assert got.text == "[文档](https://example.com/a)https://b"

    def test_mentions_inside_rich_text_follow_the_same_rules(self) -> None:
        got = self._post(
            [{"tag": "at", "user_id": "@_user_1", "user_name": "咪啪"}, {"tag": "text", "text": " 看下 "},
             {"tag": "at", "user_id": "@_user_2", "user_name": "乙"}, {"tag": "at", "user_id": "@_user_9", "user_name": "丙"}],
            mentions=[_mention(1, _BOT, "咪啪", "bot"), _mention(2, "ou_b", "乙")],
        )

        # mentions 里对不上的那个，用富文本自带的名字。
        assert got.text == "看下 @乙@丙"
        assert (got.mentions_bot, got.mentioned) == (True, ("ou_b",))

    def test_images_and_videos_are_listed_for_download(self) -> None:
        got = self._post(
            [{"tag": "text", "text": "看图"}],
            [{"tag": "img", "image_key": "img_1"}],
            [{"tag": "media", "file_key": "file_1", "image_key": "img_cover"}],
        )

        assert got.text == "看图\n[图片]\n[视频]"
        assert got.resources == (Resource("image", "img_1", MEDIA_IMAGE), Resource("file", "file_1", MEDIA_VIDEO))

    def test_code_blocks_rules_and_emotions(self) -> None:
        got = self._post(
            [{"tag": "code_block", "language": "python", "text": "def f():\n    return 1"}],
            [{"tag": "hr"}],
            [{"tag": "emotion", "emoji_type": "SMILE"}, {"tag": "unknown"}, "junk"],
        )

        assert got.text == "```python\ndef f():\n    return 1\n```\n---\n[SMILE]"

    def test_markdown_kept_by_the_platform_is_passed_through(self) -> None:
        assert self._post([{"tag": "md", "text": "# 标题\n\n- 一"}]).text == "# 标题\n\n- 一"


class TestReadingOtherKinds:
    def test_an_image(self) -> None:
        assert _read({"image_key": "img_1"}, message_type="image") == Readable(
            "[图片]", (Resource("image", "img_1", MEDIA_IMAGE),),
        )

    def test_a_file(self) -> None:
        assert _read({"file_key": "file_1", "file_name": "报告.pdf"}, message_type="file") == Readable(
            "[文件：报告.pdf]", (Resource("file", "file_1", MEDIA_FILE, "报告.pdf"),),
        )

    def test_a_voice_message_says_how_long_it_is(self) -> None:
        assert _read({"file_key": "file_1", "duration": 3400}, message_type="audio") == Readable(
            "[语音 3 秒]", (Resource("file", "file_1", MEDIA_AUDIO, "", 3400),),
        )

    def test_a_video(self) -> None:
        got = _read({"file_key": "file_1", "image_key": "img_c", "file_name": "a.mp4", "duration": 9000}, message_type="media")

        assert got == Readable("[视频：a.mp4]", (Resource("file", "file_1", MEDIA_VIDEO, "a.mp4", 9000),))

    def test_a_folder_is_named_but_cannot_be_fetched(self) -> None:
        assert _read({"file_key": "f", "file_name": "资料"}, message_type="folder") == Readable("[文件夹：资料]")

    @pytest.mark.parametrize("message_type,content,text", [
        ("sticker", {"file_key": "s"}, "[表情包]"),
        ("interactive", {"elements": []}, "[卡片消息]"),
        ("share_chat", {"chat_id": "oc_2"}, "[分享了一个群]"),
        ("share_user", {"user_id": "ou_2"}, "[分享了一张个人名片]"),
        ("merge_forward", "Merged and Forwarded Message", "[合并转发的聊天记录]"),
        ("location", {"name": "人民广场"}, "[位置：人民广场]"),
        ("hongbao", {"text": "恭喜发财"}, "[红包：恭喜发财]"),
        ("calendar", {"summary": "周会"}, "[日程：周会]"),
        ("share_calendar_event", {"summary": "评审"}, "[日程：评审]"),
        ("video_chat", {"topic": "对齐"}, "[视频会议：对齐]"),
        ("vote", {"topic": "午饭"}, "[投票：午饭]"),
        ("todo", {"summary": {"content": [[{"tag": "text", "text": "交报告"}]]}}, "[任务：交报告]"),
        ("location", {}, "[位置]"),
        ("brand_new_kind", {}, "[暂不支持的消息：brand_new_kind]"),
    ])
    def test_everything_else_gets_a_note_the_model_can_read(self, message_type: str, content: Any, text: str) -> None:
        got = _read(content, message_type=message_type)

        assert (got.text, got.resources) == (text, ())

    def test_a_resource_without_its_key_is_not_listed(self) -> None:
        assert _read({}, message_type="image") == Readable("[图片]")
