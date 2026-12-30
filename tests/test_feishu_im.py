"""飞书消息、资源、表情回复、群与成员接口的请求长什么样、应答里取哪些字段。接口调用层用替身。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters.feishu import im  # noqa: E402
from adapters.feishu.api import TRANSFER_TIMEOUT_SEC, Download, MalformedReply, Upload  # noqa: E402


class _Api:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "path": path, **kwargs})
        return self.replies.pop(0) if self.replies else {}

    async def download(self, path: str, **kwargs: Any) -> Download:
        self.calls.append({"method": "GET", "path": path, **kwargs})
        return self.replies.pop(0)


def _run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


class TestBotIdentity:
    def test_the_bots_open_id_comes_from_the_flat_reply(self) -> None:
        api = _Api({"code": 0, "bot": {"open_id": "ou_bot", "app_name": "咪啪"}})

        assert _run(im.bot_info(api)) == im.BotInfo("ou_bot", "咪啪")
        assert api.calls == [{"method": "GET", "path": "/open-apis/bot/v3/info", "flat": True}]

    @pytest.mark.parametrize("reply", [{"code": 0}, {"bot": {}}, {"bot": "x"}])
    def test_a_reply_without_an_open_id_is_not_trusted(self, reply: dict[str, Any]) -> None:
        # 认不出自己是谁，就判断不了哪条消息 @ 了自己。
        with pytest.raises(MalformedReply):
            _run(im.bot_info(_Api(reply)))


class TestSending:
    def test_a_message_is_addressed_by_the_query_and_carries_serialized_content(self) -> None:
        api = _Api({"message_id": "om_1", "chat_id": "oc_1"})

        sent = _run(im.send_message(
            api, receive_id="oc_1", receive_id_type=im.RECEIVE_CHAT, msg_type=im.MSG_TEXT,
            content={"text": "你好"}, uuid="u-1",
        ))

        assert sent == im.Sent("om_1", "oc_1")
        [call] = api.calls
        assert (call["method"], call["path"], call["params"]) == (
            "POST", "/open-apis/im/v1/messages", {"receive_id_type": "chat_id"},
        )
        assert call["body"] == {"receive_id": "oc_1", "msg_type": "text", "content": '{"text": "你好"}', "uuid": "u-1"}

    def test_content_is_a_string_the_platform_parses_again(self) -> None:
        api = _Api({"message_id": "om_1"})
        content = {"zh_cn": {"content": [[{"tag": "md", "text": "# 标题"}]]}}

        _run(im.send_message(api, receive_id="ou_1", receive_id_type=im.RECEIVE_OPEN_ID, msg_type=im.MSG_POST, content=content))

        body = api.calls[0]["body"]
        assert isinstance(body["content"], str) and json.loads(body["content"]) == content
        assert "uuid" not in body

    def test_a_dedupe_key_longer_than_the_platform_takes_is_refused_before_sending(self) -> None:
        api = _Api()

        with pytest.raises(ValueError):
            _run(im.send_message(
                api, receive_id="oc_1", receive_id_type=im.RECEIVE_CHAT, msg_type=im.MSG_TEXT,
                content={"text": "x"}, uuid="u" * (im.UUID_MAX_LENGTH + 1),
            ))

        assert api.calls == []

    def test_a_reply_names_the_message_in_the_path(self) -> None:
        api = _Api({"message_id": "om_2", "chat_id": "oc_1"})

        sent = _run(im.reply_message(api, message_id="om_1", msg_type=im.MSG_TEXT, content={"text": "好"}, uuid="u-2"))

        assert sent.message_id == "om_2"
        [call] = api.calls
        assert (call["method"], call["path"]) == ("POST", "/open-apis/im/v1/messages/om_1/reply")
        assert call["body"] == {"msg_type": "text", "content": '{"text": "好"}', "uuid": "u-2"}

    def test_replying_in_a_thread_is_opt_in(self) -> None:
        api = _Api({"message_id": "om_2"})

        _run(im.reply_message(api, message_id="om_1", msg_type=im.MSG_TEXT, content={"text": "好"}, in_thread=True))

        assert api.calls[0]["body"]["reply_in_thread"] is True

    def test_a_reply_without_a_message_id_is_not_mistaken_for_sent(self) -> None:
        with pytest.raises(MalformedReply):
            _run(im.send_message(
                _Api({}), receive_id="oc_1", receive_id_type=im.RECEIVE_CHAT, msg_type=im.MSG_TEXT, content={"text": "x"},
            ))

    def test_editing_replaces_the_whole_content(self) -> None:
        api = _Api({})

        _run(im.edit_message(api, message_id="om_1", msg_type=im.MSG_TEXT, content={"text": "改了"}))

        assert api.calls == [{
            "method": "PUT", "path": "/open-apis/im/v1/messages/om_1",
            "body": {"msg_type": "text", "content": '{"text": "改了"}'},
        }]

    def test_recalling_deletes_by_id(self) -> None:
        api = _Api({})

        _run(im.recall_message(api, "om_1"))

        assert api.calls == [{"method": "DELETE", "path": "/open-apis/im/v1/messages/om_1"}]

    @pytest.mark.parametrize("message_id", ["", "  "])
    def test_an_empty_id_never_reaches_the_collection_endpoint(self, message_id: str) -> None:
        # 空 ID 拼出来的路径是 /messages/，撤回就打到了别的接口上。
        api = _Api()

        with pytest.raises(ValueError):
            _run(im.recall_message(api, message_id))

        assert api.calls == []

    def test_an_id_from_outside_cannot_climb_the_path(self) -> None:
        api = _Api({})

        _run(im.recall_message(api, "om_1/../../chats"))

        assert api.calls[0]["path"] == "/open-apis/im/v1/messages/om_1%2F..%2F..%2Fchats"


class TestReadingMessages:
    def test_a_message_comes_back_as_its_items(self) -> None:
        api = _Api({"items": [{"message_id": "om_1"}, "junk", {"message_id": "om_2", "upper_message_id": "om_1"}]})

        assert _run(im.get_message(api, "om_1")) == [
            {"message_id": "om_1"}, {"message_id": "om_2", "upper_message_id": "om_1"},
        ]

    def test_a_reply_without_items_is_empty(self) -> None:
        assert _run(im.get_message(_Api({}), "om_1")) == []


class TestResources:
    def test_an_image_is_uploaded_as_a_message_image(self) -> None:
        api = _Api({"image_key": "img_1"})

        assert _run(im.upload_image(api, b"\x89PNG", file_name="cat.png")) == "img_1"
        assert api.calls == [{
            "method": "POST", "path": "/open-apis/im/v1/images",
            "upload": Upload({"image_type": "message"}, "image", "cat.png", b"\x89PNG"),
            "timeout": TRANSFER_TIMEOUT_SEC,
        }]

    @pytest.mark.parametrize("name,file_type", [
        ("voice.opus", "opus"), ("clip.MP4", "mp4"), ("a.pdf", "pdf"), ("b.docx", "doc"),
        ("c.xlsx", "xls"), ("d.pptx", "ppt"), ("e.zip", "stream"), ("README", "stream"),
    ])
    def test_the_file_type_follows_the_extension(self, name: str, file_type: str) -> None:
        assert im.file_type_of(name) == file_type

    def test_a_file_upload_carries_its_name_type_and_duration(self) -> None:
        api = _Api({"file_key": "file_1"})

        assert _run(im.upload_file(api, b"OggS", file_name="voice.opus", duration_ms=3000)) == "file_1"
        assert api.calls[0]["upload"] == Upload(
            {"file_type": "opus", "file_name": "voice.opus", "duration": "3000"}, "file", "voice.opus", b"OggS",
        )

    def test_a_file_without_a_duration_sends_none(self) -> None:
        api = _Api({"file_key": "file_1"})

        _run(im.upload_file(api, b"%PDF", file_name="a.pdf"))

        assert api.calls[0]["upload"].fields == {"file_type": "pdf", "file_name": "a.pdf"}

    def test_an_upload_reply_without_a_key_is_an_error(self) -> None:
        with pytest.raises(MalformedReply):
            _run(im.upload_image(_Api({}), b"x"))

    def test_a_resource_is_fetched_through_the_message_it_came_in(self) -> None:
        api = _Api(Download(b"data", "image/png"))

        got = _run(im.download_resource(api, message_id="om_1", key="img_1", kind=im.RESOURCE_IMAGE))

        assert got.content == b"data"
        assert api.calls == [{
            "method": "GET", "path": "/open-apis/im/v1/messages/om_1/resources/img_1", "params": {"type": "image"},
        }]


class TestReactions:
    def test_adding_returns_the_id_needed_to_take_it_back(self) -> None:
        api = _Api({"reaction_id": "r-1"})

        assert _run(im.add_reaction(api, message_id="om_1", emoji_type="THUMBSUP")) == "r-1"
        assert api.calls == [{
            "method": "POST", "path": "/open-apis/im/v1/messages/om_1/reactions",
            "body": {"reaction_type": {"emoji_type": "THUMBSUP"}},
        }]

    def test_removing_names_both_ids(self) -> None:
        api = _Api({})

        _run(im.remove_reaction(api, message_id="om_1", reaction_id="r-1"))

        assert api.calls == [{"method": "DELETE", "path": "/open-apis/im/v1/messages/om_1/reactions/r-1"}]


class TestChats:
    def test_chat_info_keeps_what_roles_and_routing_need(self) -> None:
        api = _Api({
            "name": "研发群", "owner_id": "ou_owner", "user_manager_id_list": ["ou_m1", "ou_m2"],
            "chat_mode": "group", "external": True, "bot_manager_id_list": ["cli_x"],
        })

        info = _run(im.chat_info(api, "oc_1"))

        assert info == im.ChatInfo("研发群", "ou_owner", frozenset({"ou_m1", "ou_m2"}), "group", True)
        assert api.calls == [{
            "method": "GET", "path": "/open-apis/im/v1/chats/oc_1", "params": {"user_id_type": "open_id"},
        }]

    def test_a_chat_the_bot_is_not_in_gives_what_little_there_is(self) -> None:
        assert _run(im.chat_info(_Api({"name": "别的群"}), "oc_1")) == im.ChatInfo("别的群", "", frozenset(), "", False)

    def test_members_are_read_page_after_page(self) -> None:
        api = _Api(
            {"items": [{"member_id": "ou_1", "name": "甲"}], "has_more": True, "page_token": "p2"},
            # 同一时刻进群的人会挤在一页里，条数多于 page_size 也正常。
            {"items": [{"member_id": "ou_2", "name": "乙"}, {"name": "没有 ID 的"}, "junk"], "has_more": False},
        )

        assert _run(im.chat_members(api, "oc_1")) == [im.Member("ou_1", "甲"), im.Member("ou_2", "乙")]
        assert [call["params"] for call in api.calls] == [
            {"member_id_type": "open_id", "page_size": 100},
            {"member_id_type": "open_id", "page_size": 100, "page_token": "p2"},
        ]

    def test_a_page_that_says_more_but_gives_no_token_ends_the_walk(self) -> None:
        api = _Api({"items": [{"member_id": "ou_1", "name": "甲"}], "has_more": True})

        assert _run(im.chat_members(api, "oc_1")) == [im.Member("ou_1", "甲")]
        assert len(api.calls) == 1


class TestUserNames:
    def test_names_are_asked_ten_at_a_time(self) -> None:
        ids = [f"ou_{index}" for index in range(12)]
        api = _Api(
            {"users": [{"user_id": "ou_0", "name": "零"}, {"user_id": "ou_1"}]},
            {"users": [{"user_id": "ou_11", "name": "十一"}]},
        )

        names = _run(im.user_names(api, [*ids, "ou_0", ""]))

        # 查不到的人（外部用户、不在通讯录范围里）结果里就没有，调用方得有兜底的称呼。
        assert names == {"ou_0": "零", "ou_11": "十一"}
        assert [call["body"]["user_ids"] for call in api.calls] == [ids[:10], ids[10:]]
        assert api.calls[0]["params"] == {"user_id_type": "open_id"}

    def test_asking_about_nobody_calls_nothing(self) -> None:
        api = _Api()

        assert _run(im.user_names(api, [])) == {}
        assert api.calls == []
