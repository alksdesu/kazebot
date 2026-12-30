"""飞书卡片实体：卡片长什么样、修改怎么排队按序发、回调怎么应答。接口调用层用替身。"""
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

from adapters.feishu import cardkit  # noqa: E402
from adapters.feishu.api import ApiError, MalformedReply  # noqa: E402

_CARD_PATH = "/open-apis/cardkit/v1/cards/7371713483664506900"


class _Api:
    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls: list[dict[str, Any]] = []

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "path": path, **kwargs})
        # 真的网络会让出执行权，并发的修改才交错得起来。
        await asyncio.sleep(0)
        reply = self.replies.pop(0) if self.replies else {}
        if isinstance(reply, Exception):
            raise reply
        return reply


def _session(api: _Api) -> cardkit.CardSession:
    return cardkit.CardSession(api, "7371713483664506900")


def _buttons(card: dict[str, Any]) -> list[dict[str, Any]]:
    actions = next(element for element in card["body"]["elements"] if element.get("element_id") == cardkit.ACTIONS_ELEMENT)
    return [column["elements"][0] for column in actions["columns"]]


class TestAnswerCard:
    def test_a_plain_answer_is_one_markdown_block_without_a_header(self) -> None:
        card = cardkit.answer_card(content="# 标题")

        assert card["schema"] == "2.0" and "header" not in card
        assert card["body"]["elements"] == [{"tag": "markdown", "element_id": "answer", "content": "# 标题"}]
        assert card["config"] == {"streaming_mode": False, "update_multi": True, "width_mode": "fill"}

    def test_a_streaming_answer_turns_the_typewriter_on(self) -> None:
        config = cardkit.answer_card(streaming=True)["config"]

        assert config["streaming_mode"] is True
        assert config["streaming_config"]["print_strategy"] == "fast"
        # 摘要留空，会话列表里才显示平台默认的「生成中」。
        assert config["summary"] == {"content": ""}

    def test_the_summary_is_what_the_chat_list_previews(self) -> None:
        assert cardkit.answer_card(content="正文", summary="正文")["config"]["summary"] == {"content": "正文"}

    def test_closing_the_stream_replaces_the_generating_notice(self) -> None:
        assert cardkit.streaming_settings(streaming=False, summary="答完了") == {
            "config": {"streaming_mode": False, "summary": {"content": "答完了"}},
        }

    def test_a_card_entity_is_sent_by_its_id(self) -> None:
        assert cardkit.card_message_content("42") == {"type": "card", "data": {"card_id": "42"}}


class TestApprovalCard:
    def test_each_button_carries_the_decision_and_the_approval_it_belongs_to(self) -> None:
        card = cardkit.approval_card(approval_id="a-123", title="需要审批：执行命令", detail="`rm -rf build`")

        allow, deny = _buttons(card)
        assert allow["behaviors"] == [{
            "type": "callback", "value": {"action": "approval", "approval_id": "a-123", "decision": "allow"},
        }]
        assert deny["behaviors"][0]["value"] == {"action": "approval", "approval_id": "a-123", "decision": "deny"}
        assert (allow["text"]["content"], deny["text"]["content"]) == ("同意", "拒绝")
        assert card["header"]["title"]["content"] == "需要审批：执行命令"
        assert card["body"]["elements"][0] == {"tag": "markdown", "content": "`rm -rf build`"}

    def test_a_settled_card_has_nothing_left_to_click(self) -> None:
        card = cardkit.settled_approval_card(title="需要审批", detail="详情", outcome="UserA 已同意", allowed=True)

        assert "button" not in json.dumps(card)
        assert card["body"]["elements"][-1] == {"tag": "markdown", "element_id": "actions", "content": "UserA 已同意"}

    def test_the_outcome_shows_in_the_header_colour(self) -> None:
        allowed = cardkit.settled_approval_card(title="t", detail="d", outcome="o", allowed=True)
        denied = cardkit.settled_approval_card(title="t", detail="d", outcome="o", allowed=False)

        assert allowed["header"]["template"] != denied["header"]["template"]

    def test_a_card_stays_within_what_the_platform_allows_to_update(self) -> None:
        # update_multi 前后都得为真，之后才能按消息或按实体把它换掉。
        assert cardkit.approval_card(approval_id="a", title="t", detail="d")["config"]["update_multi"] is True


class TestCallbackReply:
    def test_doing_nothing_is_an_empty_object(self) -> None:
        assert cardkit.callback_reply() == {}

    def test_a_toast_tells_whoever_clicked(self) -> None:
        assert cardkit.callback_reply(toast="已同意", kind=cardkit.TOAST_SUCCESS) == {
            "toast": {"type": "success", "content": "已同意"},
        }

    def test_a_card_replaces_the_whole_card(self) -> None:
        card = cardkit.settled_approval_card(title="t", detail="d", outcome="o", allowed=False)

        assert cardkit.callback_reply(card=card)["card"] == {"type": "raw", "data": card}


class TestCreating:
    def test_the_card_json_travels_as_a_string(self) -> None:
        api = _Api({"card_id": "42"})
        card = cardkit.answer_card(content="你好")

        assert asyncio.run(cardkit.create_card(api, card)) == "42"
        [call] = api.calls
        assert (call["method"], call["path"], call["body"]["type"]) == ("POST", "/open-apis/cardkit/v1/cards", "card_json")
        assert isinstance(call["body"]["data"], str) and json.loads(call["body"]["data"]) == card

    def test_a_reply_without_a_card_id_is_an_error(self) -> None:
        with pytest.raises(MalformedReply):
            asyncio.run(cardkit.create_card(_Api({}), {}))


class TestChangingACard:
    def test_every_change_carries_the_next_sequence_number(self) -> None:
        api = _Api()
        session = _session(api)

        async def scenario() -> None:
            await session.write_text("answer", "你")
            await session.write_text("answer", "你好")
            await session.update_settings(cardkit.streaming_settings(streaming=False, summary="你好"))
            await session.replace(cardkit.answer_card(content="你好"))
            await session.replace_element("actions", {"tag": "markdown", "content": "完"})

        asyncio.run(scenario())

        assert [call["body"]["sequence"] for call in api.calls] == [1, 2, 3, 4, 5]
        assert [(call["method"], call["path"]) for call in api.calls] == [
            ("PUT", f"{_CARD_PATH}/elements/answer/content"),
            ("PUT", f"{_CARD_PATH}/elements/answer/content"),
            ("PATCH", f"{_CARD_PATH}/settings"),
            ("PUT", _CARD_PATH),
            ("PUT", f"{_CARD_PATH}/elements/actions"),
        ]

    def test_streamed_text_is_the_whole_text_so_far(self) -> None:
        api = _Api()

        asyncio.run(_session(api).write_text("answer", "到目前为止的全部"))

        assert api.calls[0]["body"] == {"content": "到目前为止的全部", "sequence": 1}

    def test_nested_json_is_packed_into_strings(self) -> None:
        api = _Api()
        session = _session(api)
        settings = cardkit.streaming_settings(streaming=False, summary="完")
        card = cardkit.answer_card(content="完")

        async def scenario() -> None:
            await session.update_settings(settings)
            await session.replace(card)
            await session.replace_element("actions", {"tag": "markdown", "content": "完"})

        asyncio.run(scenario())

        assert json.loads(api.calls[0]["body"]["settings"]) == settings
        assert api.calls[1]["body"]["card"]["type"] == "card_json"
        assert json.loads(api.calls[1]["body"]["card"]["data"]) == card
        assert json.loads(api.calls[2]["body"]["element"]) == {"tag": "markdown", "content": "完"}

    def test_concurrent_changes_go_out_one_at_a_time_in_order(self) -> None:
        # 序号乱序或重复平台直接拒收，所以同一张卡片的修改不能并发着发。
        api = _Api()
        session = _session(api)

        async def scenario() -> None:
            await asyncio.gather(*(session.write_text("answer", "字" * count) for count in range(1, 6)))

        asyncio.run(scenario())

        assert [call["body"]["sequence"] for call in api.calls] == [1, 2, 3, 4, 5]
        assert [len(call["body"]["content"]) for call in api.calls] == [1, 2, 3, 4, 5]

    def test_a_failed_change_does_not_reuse_its_sequence_number(self) -> None:
        # 失败的那次可能已经被平台收下，序号退回去重用就成了重复的序号。
        api = _Api(ApiError(1500, "internal"), {})
        session = _session(api)

        async def scenario() -> None:
            with pytest.raises(ApiError):
                await session.write_text("answer", "你")
            await session.write_text("answer", "你好")

        asyncio.run(scenario())

        assert [call["body"]["sequence"] for call in api.calls] == [1, 2]

    def test_ids_are_kept_inside_their_path_segment(self) -> None:
        api = _Api()

        asyncio.run(cardkit.CardSession(api, "4/2").write_text("a/b", "x"))

        assert api.calls[0]["path"] == "/open-apis/cardkit/v1/cards/4%2F2/elements/a%2Fb/content"


class TestBuildingBlocks:
    def test_text_someone_else_wrote_is_shown_not_parsed(self) -> None:
        escaped = cardkit.escape_markdown("<at id=all></at> **粗** ~~划~~ [链](x) `码` a_b # - | \\ & !")

        assert not set("<>*~[]`_#|\\!") & set(escaped.replace("&#", ""))
        assert escaped.startswith("&#60;at id=all&#62;&#60;/at&#62; &#42;&#42;粗")

    def test_plain_words_pass_through(self) -> None:
        assert cardkit.escape_markdown("查资料，整理成 3 条结论。") == "查资料，整理成 3 条结论。"

    def test_a_card_with_a_header_keeps_it_above_the_body(self) -> None:
        header = {"title": {"tag": "plain_text", "content": "任务"}, "template": "blue"}
        card = cardkit.card([cardkit.markdown("正文"), cardkit.divider()], summary="进度", header=header)

        assert card["header"] == header and card["config"]["summary"] == {"content": "进度"}
        assert [element["tag"] for element in card["body"]["elements"]] == ["markdown", "hr"]
        assert not card["config"]["streaming_mode"] and "streaming_config" not in card["config"]

    def test_a_panel_carries_its_elements_folded_or_open(self) -> None:
        panel = cardkit.panel("**步骤** 1/2", [cardkit.markdown("一", prefix=cardkit.icon("succeed_filled", "green"))], expanded=True)

        assert panel["expanded"] and panel["header"]["title"] == {"tag": "markdown", "content": "**步骤** 1/2"}
        assert panel["elements"] == [{
            "tag": "markdown", "content": "一", "icon": {"tag": "standard_icon", "token": "succeed_filled", "color": "green"},
        }]

    def test_a_callback_button_brings_its_value_back(self) -> None:
        button = cardkit.callback_button("停止", {"action": cardkit.ACTION_TASK_STOP, "turn": 7}, size="small", disabled=True)

        assert button["behaviors"] == [{"type": "callback", "value": {"action": "task_stop", "turn": 7}}]
        assert button["disabled"] and button["size"] == "small" and button["type"] == "default"
