"""/绑定身份：在一个渠道的私聊里要码，到另一个渠道的私聊里交码。指令本身各平台共用，这里连 QQ 的接线一起量。"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
_TESTS = Path(__file__).resolve().parent
if str(_TESTS) not in sys.path:
    sys.path.insert(0, str(_TESTS))

from _onebot_harness import load_runtime  # noqa: E402

from adapters._shared import identity_binding  # noqa: E402
from adapters._shared.memory_hints import private_conversation_key  # noqa: E402
from engine import memory_subjects  # noqa: E402
from engine.memory_namespace import conversation_namespace  # noqa: E402

_PRIVATE = "qq_private:" + "a" * 24
_GROUP = "qq_group:" + "b" * 24
_USER_QQ = 10001


class _Client:
    def __init__(self, boom: Exception | None = None) -> None:
        self.boom = boom
        self.issued: list[dict[str, Any]] = []
        self.redeemed: list[dict[str, Any]] = []

    async def issue_identity_code(self, **kwargs: Any) -> dict[str, Any]:
        self.issued.append(kwargs)
        if self.boom is not None:
            raise self.boom
        return {"code": "12345678", "expires_in": 600}

    async def redeem_identity_code(self, **kwargs: Any) -> dict[str, Any]:
        self.redeemed.append(kwargs)
        if self.boom is not None:
            raise self.boom
        return {"ok": True, "members": []}


def _refusal(status: int, detail: str) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://supervisor/v1/identity/codes/redeem")
    return httpx.HTTPStatusError("refused", request=request, response=httpx.Response(status, json={"detail": detail}))


def _handle(client: _Client, text: Any, *, alias: str = "UserA", conversation_key: str = _PRIVATE) -> str | None:
    return asyncio.run(identity_binding.handle(
        client, text=text, alias=alias, conversation_key=conversation_key, is_private=bool(conversation_key),
    ))


class TestRecognition:
    @pytest.mark.parametrize("text,code", [
        ("/绑定身份", ""),
        ("  /绑定身份  ", ""),
        ("/绑定身份 12345678", "12345678"),
        ("／身份绑定  1234 5678 ", "1234 5678"),
        ("/BIND 12345678", "12345678"),
        ("/bind", ""),
    ])
    def test_the_command_and_what_follows_it(self, text: str, code: str) -> None:
        assert identity_binding.parse(text) == code

    @pytest.mark.parametrize("text", ["绑定身份", "/绑定", "/绑定身份吧", "/绑定身份12345678", "帮我 /绑定身份", "", None])
    def test_everything_else_is_ordinary_chat(self, text: Any) -> None:
        # 返回 None 才会继续走聊天；误判会把普通对话吞掉。
        assert identity_binding.parse(text) is None

    def test_ordinary_chat_never_reaches_the_supervisor(self) -> None:
        client = _Client()

        assert _handle(client, "今天绑定身份了吗") is None
        assert client.issued == [] and client.redeemed == []


class TestAskingForACode:
    def test_the_reply_carries_the_code_and_how_to_use_it(self) -> None:
        client = _Client()

        reply = _handle(client, "/绑定身份")

        assert client.issued == [{"alias": "UserA", "conversation_key": _PRIVATE}]
        assert "12345678" in reply and "10 分钟" in reply
        assert f"{identity_binding.COMMAND} 12345678" in reply

    def test_a_group_is_told_to_go_private_and_no_code_is_made(self) -> None:
        client = _Client()

        reply = _handle(client, "/绑定身份", conversation_key="")

        assert "私聊" in reply and "12345678" not in reply
        assert client.issued == []

    def test_somebody_who_cannot_be_told_apart_gets_no_code(self) -> None:
        client = _Client()

        reply = _handle(client, "/绑定身份", alias="")

        assert "认不出" in reply
        assert client.issued == []


class TestHandingACodeBack:
    def test_the_code_goes_to_the_supervisor_with_who_and_where(self) -> None:
        client = _Client()

        reply = _handle(client, "/绑定身份 12345678", alias="UserK", conversation_key="otherchat_private:x")

        assert client.redeemed == [{"alias": "UserK", "conversation_key": "otherchat_private:x", "code": "12345678"}]
        assert "认好了" in reply

    def test_a_code_typed_in_a_group_is_not_sent_anywhere(self) -> None:
        client = _Client()

        reply = _handle(client, "/绑定身份 12345678", conversation_key="")

        assert "私聊" in reply
        assert client.redeemed == []

    def test_the_supervisors_reason_is_what_the_user_reads(self) -> None:
        client = _Client(boom=_refusal(400, "这个码不对，或者已经过期了。回到要码的那个渠道重新要一个"))

        assert _handle(client, "/绑定身份 00000000") == "这个码不对，或者已经过期了。回到要码的那个渠道重新要一个"

    @pytest.mark.parametrize("text", ["/绑定身份", "/绑定身份 12345678"])
    def test_a_supervisor_that_cannot_be_reached_is_reported_plainly(self, text: str) -> None:
        reply = _handle(_Client(boom=ConnectionError("supervisor down")), text)

        assert "没做成" in reply and "supervisor" not in reply


class TestWhichConversationsArePrivate:
    @pytest.mark.parametrize("conversation_key,kept", [
        (_PRIVATE, _PRIVATE),
        (f"  {_PRIVATE} ", _PRIVATE),
        (_GROUP, ""),
        ("qq_forward:12345", ""),
        ("console:operator", ""),
        ("", ""),
        (None, ""),
    ])
    def test_only_a_private_chat_keeps_its_key(self, conversation_key: Any, kept: str) -> None:
        assert private_conversation_key(conversation_key) == kept


class TestQQWiring:
    @pytest.fixture()
    def runtime(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        return load_runtime(monkeypatch, tmp_path)

    def _ask(
        self, runtime: Any, monkeypatch: pytest.MonkeyPatch, client: _Client, text: str,
        *, user_id: Any = _USER_QQ, conversation_key: str = _PRIVATE,
    ) -> str | None:
        monkeypatch.setattr(runtime.state._adapter, "client", client)
        return asyncio.run(runtime.commands._maybe_handle_identity_binding_command(
            event=SimpleNamespace(user_id=user_id), user_text=text, conversation_key=conversation_key,
        ))

    def test_a_private_chat_asks_under_the_senders_alias(self, runtime, monkeypatch) -> None:
        client = _Client()

        reply = self._ask(runtime, monkeypatch, client, "/绑定身份")

        alias = runtime.anonymize._anonymize_user_id(_USER_QQ)
        assert client.issued == [{"alias": alias, "conversation_key": _PRIVATE}]
        assert "12345678" in reply

    def test_a_group_never_asks(self, runtime, monkeypatch) -> None:
        client = _Client()

        reply = self._ask(runtime, monkeypatch, client, "/绑定身份 12345678", conversation_key="")

        assert "私聊" in reply
        assert client.issued == [] and client.redeemed == []

    @pytest.mark.parametrize("user_id", ["", "80000000", 1])
    def test_a_sender_without_a_stable_identity_cannot_bind(self, runtime, monkeypatch, user_id: Any) -> None:
        # 匿名占位号全群共用、认不出的号共用一个占位别名：认下来等于把不相干的人认成同一个。
        client = _Client()

        reply = self._ask(runtime, monkeypatch, client, "/绑定身份", user_id=user_id)

        assert "认不出" in reply
        assert client.issued == []

    def test_ordinary_chat_falls_through_without_issuing_an_alias(self, runtime, monkeypatch, tmp_path: Path) -> None:
        client = _Client()

        assert self._ask(runtime, monkeypatch, client, "你好", user_id=20002) is None
        assert runtime.state._adapter.aliases.user_alias_of("20002") is None

    def test_the_help_lists_it_for_everybody(self, runtime) -> None:
        text = runtime.commands._help_text(SimpleNamespace(user_id=_USER_QQ))

        assert identity_binding.COMMAND in text

    def test_a_private_message_records_where_that_chats_memory_lives(self, runtime, tmp_path: Path) -> None:
        event = SimpleNamespace(user_id=_USER_QQ, message_id=1, get_message=lambda: [])

        [alias] = runtime.anonymize._collect_memory_subjects(event, "你好", _PRIVATE)

        entry = memory_subjects.load_roster(tmp_path)[alias]
        assert memory_subjects.private_namespace_of(entry) == conversation_namespace(_PRIVATE)

    def test_a_group_message_records_no_private_chat(self, runtime, tmp_path: Path) -> None:
        event = SimpleNamespace(user_id=_USER_QQ, message_id=1, get_message=lambda: [])

        [alias] = runtime.anonymize._collect_memory_subjects(event, "你好", _GROUP)

        assert memory_subjects.private_namespace_of(memory_subjects.load_roster(tmp_path)[alias]) == ""
