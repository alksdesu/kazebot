"""飞书适配器从收到事件到交给核心、再把回复和审批落回平台的行为。平台和核心都是替身，不碰网络。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from _feishu_harness import (  # noqa: E402
    ALICE,
    APP_ID,
    BOB,
    LOST_REPLY,
    ROOM,
    FakeFeishu,
    Stage,
    alias,
    card_action,
    configure,
    family,
    isolate,
    mention,
    message_event,
    play,
    private_chat_of,
    staged,
    until,
    window,
)
from adapters._shared import approval_receipts, inbound_text  # noqa: E402
from adapters._shared.send_guard import (  # noqa: E402
    AttachmentBatchError,
    OutboundSendContext,
    SendError,
    SendNotStartedError,
)
from adapters.feishu import events, forwarded  # noqa: E402
from adapters.feishu.api import ApiError, Download, HttpFailed  # noqa: E402
from adapters.feishu.working_mark import WORKING_EMOJI  # noqa: E402
from clonoth_sdk.types import APPROVAL_ALLOWED, OUTBOUND_NO_REPLY, IntentVerdict  # noqa: E402
from engine import memory_subjects  # noqa: E402
from engine.memory_namespace import conversation_namespace  # noqa: E402
from platforms import live as platform_live  # noqa: E402
from platforms.builtin import FEISHU  # noqa: E402
from platforms.descriptor import CHANNEL_GROUP, CHANNEL_PRIVATE, STATE_ROUTES  # noqa: E402
from platforms.registry import platform_state_path  # noqa: E402

CAROL = "ou_carol"
# 不在「家里」这个群里的人。
DAVE = "ou_dave"
FORWARD = "om_forward"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
OGG = b"OggS" + b"\x00" * 60
MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 52
_REPLY_PATH = "/reply"
_SEND_PATH = "/open-apis/im/v1/messages"
_RESOURCES_PATH = "/resources/"

@pytest.fixture(autouse=True)
def _own_files_only(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


def reaction_calls(stage: Stage) -> list[str]:
    return [call["method"] for call in stage.platform.calls if "/reactions" in call["path"]]


def forwarded_child(
    message_id: str, sender: str, text: str = "", *, minute: int = 0, upper: str = FORWARD,
    msg_type: str = "text", content: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """合并转发里的一条子消息，查消息接口给的样子。minute 是它比头一条晚几分钟。"""
    return {
        "message_id": message_id, "msg_type": msg_type, "chat_id": "oc_elsewhere", "upper_message_id": upper,
        "create_time": str(1_700_000_000_000 + minute * 60_000),
        "body": {"content": json.dumps({"text": text} if content is None else content, ensure_ascii=False)},
        "sender": {"id": sender, "sender_type": "user"},
    }


def merged_forward(platform: FakeFeishu, *children: dict[str, Any], sender: str = ALICE) -> None:
    """平台上有一条合并转发，里面装着这几条子消息。"""
    platform.messages[FORWARD] = {
        "message_id": FORWARD, "msg_type": forwarded.MERGE_FORWARD, "chat_id": ROOM,
        "body": {"content": "Merged and Forwarded Message"},
        "sender": {"id": sender, "sender_type": "user"},
    }
    platform.forwards[FORWARD] = list(children)


def forward_event(**message: Any) -> dict[str, Any]:
    return message_event(
        message_type=forwarded.MERGE_FORWARD, content={"text": "Merged and Forwarded Message"},
        message_id=FORWARD, **message,
    )


def approval_click(operator: str, approval_id: str, decision: str) -> dict[str, Any]:
    return card_action(operator, {"action": "approval", "approval_id": approval_id, "decision": decision})


class TestPrivateChat:
    def test_a_private_message_reaches_the_core_with_who_said_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.names[ALICE] = "爱丽丝"

            await stage.receive(message_event("你好", private=True))

            sent = stage.submitted
            name = alias(stage, ALICE)
            assert sent["channel"] == "feishu_private"
            assert sent["entry_node_id"] == "feishu.orchestrator"
            assert sent["use_context"] is True
            assert sent["request_text"] == f"爱丽丝（{name}）: 你好"
            assert sent["platform_auth"] == {
                "platform": "feishu", "user_id": ALICE, "is_admin": False,
                "group_role": "", "group_scope": "", "bot_scope": APP_ID,
            }
            assert sent["route_hints"]["target_type"] == CHANNEL_PRIVATE
            assert sent["route_hints"]["delivery_purpose"] == "direct"
            assert sent["memory_hints"]["subjects"] == [name]

        play(tmp_path, scenario)

    def test_the_model_never_sees_the_open_id(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.names[ALICE] = "爱丽丝"

            await stage.receive(message_event("你好", private=True))

            sent = stage.submitted
            text = sent["text"]
            assert sent["conversation_key"].startswith("feishu_private:")
            assert ALICE not in sent["conversation_key"] and ALICE not in text
            assert inbound_text.HISTORY_HEADING not in text
            assert f"稳定用户标识: {alias(stage, ALICE)}" in text
            assert "显示名: 爱丽丝" in text and "Clonoth 管理员: 否" in text
            assert text.endswith(inbound_text.REPLY_REQUEST)

        play(tmp_path, scenario)

    def test_the_reply_goes_back_to_the_same_person_as_markdown(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            await stage.answer("**好的**，这就办")

            [posted] = stage.platform.posted
            assert (posted.receive_id, posted.receive_id_type) == (private_chat_of(ALICE), "chat_id")
            assert posted.msg_type == "post" and posted.markdown == "**好的**，这就办"
            assert posted.reply_to == ""

        play(tmp_path, scenario)

    def test_the_route_back_survives_in_a_file_the_core_can_read(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            routes = json.loads(platform_state_path(FEISHU, STATE_ROUTES, tmp_path).read_text(encoding="utf-8"))
            assert routes["real_conversation_keys"] == {stage.submitted["conversation_key"]: f"feishu_private:{ALICE}"}
            assert routes["private_chats"] == {ALICE: private_chat_of(ALICE)}

        play(tmp_path, scenario)

    def test_a_route_file_from_before_private_chats_were_kept_still_loads(self, tmp_path: Path) -> None:
        path = platform_state_path(FEISHU, STATE_ROUTES, tmp_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "real_conversation_keys": {"stable-1": f"feishu_private:{BOB}"}}))

        async def scenario(stage: Stage) -> None:
            assert stage.adapter.routes.real_key("stable-1") == f"feishu_private:{BOB}"
            assert stage.adapter.routes.private_chat(BOB) == ""

            await stage.receive(message_event("你好", private=True))

            routes = json.loads(path.read_text(encoding="utf-8"))
            assert routes["real_conversation_keys"]["stable-1"] == f"feishu_private:{BOB}"
            assert routes["private_chats"] == {ALICE: private_chat_of(ALICE)}

        play(tmp_path, scenario)


class TestReachingAPerson:
    def test_someone_never_heard_from_is_addressed_by_open_id(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.outbox.send_text(stage.adapter.user_target(BOB), "你好")

            [posted] = stage.platform.posted
            assert (posted.receive_id, posted.receive_id_type) == (BOB, "open_id")

        play(tmp_path, scenario)

    def test_once_reached_the_next_message_goes_into_the_chat_that_opened(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            outbox, bob = stage.adapter.outbox, stage.adapter.user_target(BOB)

            await outbox.send_text(bob, "第一条")
            await outbox.send_text(bob, "第二条")

            _, second = stage.platform.posted
            assert (second.receive_id, second.receive_id_type) == (private_chat_of(BOB), "chat_id")

        play(tmp_path, scenario)

    def test_where_open_ids_are_blocked_a_reply_still_lands_in_the_chat(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.open_id_blocked = True
            await stage.receive(message_event("你好", private=True))

            await stage.answer("在")

            [posted] = stage.platform.posted
            assert (posted.receive_id, posted.markdown) == (private_chat_of(ALICE), "在")

        play(tmp_path, scenario)

    def test_where_open_ids_are_blocked_a_stranger_cannot_be_reached(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.open_id_blocked = True

            with pytest.raises(SendError) as caught:
                await stage.adapter.outbox.send_text(stage.adapter.user_target(BOB), "你好")

            assert caught.value.definitely_not_sent and not caught.value.retryable
            assert stage.platform.posted == []

        play(tmp_path, scenario)

    def test_a_resend_after_a_lost_answer_goes_where_the_first_try_went(self, tmp_path: Path) -> None:
        # 第一次平台也许已经收下了；重发前才知道他的单聊会话，换了地址就不敢说平台还认得这是同一条。
        async def scenario(stage: Stage) -> None:
            outbox, bob = stage.adapter.outbox, stage.adapter.user_target(BOB)
            context = OutboundSendContext(idempotency_key="notice-1", conversation_key=bob["conversation_key"])
            stage.platform.faults.append(LOST_REPLY)

            with pytest.raises(SendError):
                await outbox.send_text(bob, "你好", context=context)
            await stage.receive(message_event("在", private=True, sender=BOB))
            await outbox.send_text(bob, "你好", context=context)

            sends = [call for call in stage.platform.calls if call["path"] == _SEND_PATH]
            assert [(call["body"]["receive_id"], call["params"]["receive_id_type"]) for call in sends] == [
                (BOB, "open_id"), (BOB, "open_id"),
            ]
            assert sends[0]["body"]["uuid"] == sends[1]["body"]["uuid"]
            assert len(stage.platform.sent_to(BOB)) == 1

        play(tmp_path, scenario)

    def test_a_send_the_platform_refused_is_free_to_find_a_better_address(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.open_id_blocked = True
            outbox, bob = stage.adapter.outbox, stage.adapter.user_target(BOB)
            context = OutboundSendContext(idempotency_key="notice-1", conversation_key=bob["conversation_key"])

            with pytest.raises(SendError):
                await outbox.send_text(bob, "你好", context=context)
            await stage.receive(message_event("在", private=True, sender=BOB))
            await outbox.send_text(bob, "你好", context=context)

            [posted] = stage.platform.sent_to(BOB)
            assert (posted.receive_id, posted.receive_id_type) == (private_chat_of(BOB), "chat_id")

        play(tmp_path, scenario)

    def test_the_chat_is_still_known_after_a_restart(self, tmp_path: Path) -> None:
        async def run() -> None:
            async with staged(tmp_path) as before:
                await before.receive(message_event("你好", private=True))
            async with staged(tmp_path) as after:
                after.platform.open_id_blocked = True

                await after.adapter.outbox.send_text(after.adapter.user_target(ALICE), "还在")

                [posted] = after.platform.posted
                assert (posted.receive_id, posted.receive_id_type) == (private_chat_of(ALICE), "chat_id")

        asyncio.run(run())

    def test_an_admin_who_has_chatted_gets_the_approval_card_in_that_chat(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.open_id_blocked = True
            await stage.receive(message_event("在吗", private=True))

            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            # 鲍勃没和机器人聊过，这个租户里卡片送不到他；爱丽丝收到了，审批就还挂着。
            [card] = [posted for posted in stage.platform.posted if posted.msg_type == "interactive"]
            assert (card.receive_id, card.receive_id_type) == (private_chat_of(ALICE), "chat_id")
            assert stage.core.decisions == []

        play(tmp_path, scenario, admin_users=[ALICE, BOB])


class TestAdmission:
    def test_a_stranger_outside_the_list_gets_the_refusal_and_nothing_else(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            assert stage.core.submissions == []
            [posted] = stage.platform.posted
            assert (posted.receive_id, posted.markdown) == (private_chat_of(ALICE), "这个机器人不对外开放")

        play(tmp_path, scenario, allowed_private_users=[BOB], private_denied_reply="这个机器人不对外开放")

    def test_without_a_refusal_text_a_stranger_hears_nothing(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            assert stage.core.submissions == [] and stage.platform.posted == []

        play(tmp_path, scenario, allowed_private_users=[BOB])

    def test_an_admin_gets_through_a_list_they_are_not_on(self, tmp_path: Path) -> None:
        # 管理员得先能说上话，才拿得到要填进名单的 ID。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            assert stage.submitted["platform_auth"]["is_admin"] is True
            assert "Clonoth 管理员: 是" in stage.submitted["text"]

        play(tmp_path, scenario, allowed_private_users=[BOB], admin_users=[ALICE])

    def test_a_group_off_the_list_is_neither_answered_nor_remembered(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", at_bot=True))

            assert stage.core.submissions == [] and stage.platform.posted == []
            assert ROOM not in stage.adapter.history

        play(tmp_path, scenario, allowed_chats=["oc_elsewhere"])

    def test_an_empty_list_means_any_group_the_bot_was_added_to(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", at_bot=True))

            assert len(stage.core.submissions) == 1

        play(tmp_path, scenario)


class TestGroupChat:
    def test_talk_nobody_addressed_to_the_bot_is_only_remembered(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("今天吃什么", sender=BOB))

            assert stage.core.submissions == [] and stage.platform.posted == []
            [line] = window(stage)
            assert line.endswith(f"鲍勃({alias(stage, BOB)}): 今天吃什么")

        play(tmp_path, scenario)

    def test_a_mention_carries_the_talk_before_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("今天吃什么", sender=BOB))

            await stage.receive(message_event("你觉得呢", at_bot=True))

            sent = stage.submitted
            history, _, request = sent["text"].partition(inbound_text.IDENTITY_HEADING)
            assert sent["channel"] == "feishu_group"
            assert history.startswith(inbound_text.HISTORY_HEADING)
            assert f"鲍勃({alias(stage, BOB)}): 今天吃什么" in history
            # 触发的那条由指令块带出，不在群聊记录里再说一遍。
            assert "你觉得呢" not in history
            assert f"爱丽丝（{alias(stage, ALICE)}）: 你觉得呢" in request
            assert sent["request_text"] == f"爱丽丝（{alias(stage, ALICE)}）: 你觉得呢"
            assert sent["text"].endswith(inbound_text.REPLY_REQUEST)
            assert sent["route_hints"]["target_type"] == CHANNEL_GROUP

        play(tmp_path, scenario)

    def test_the_group_role_and_scope_travel_with_the_request(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("在吗", at_bot=True))
            await stage.receive(message_event("在吗", at_bot=True, sender=BOB))

            owner, member = (sent["platform_auth"] for sent in stage.core.submissions)
            assert owner["group_role"] == "owner" and member["group_role"] == "member"
            assert owner["group_scope"] == stage.submitted["conversation_key"]
            assert ROOM not in owner["group_scope"]

        play(tmp_path, scenario)

    def test_talk_already_handed_over_is_not_sent_again(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("今天吃什么", sender=BOB))
            await stage.receive(message_event("你觉得呢", at_bot=True))
            stage.adapter.session_state.accept_watermark(1)

            await stage.receive(message_event("还有呢", at_bot=True))

            text = stage.submitted["text"]
            assert "今天吃什么" not in text and "你觉得呢" not in text
            assert "（无新消息）" in text

        play(tmp_path, scenario)

    def test_the_mention_of_the_bot_is_not_part_of_what_was_said(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("帮我看看", at_bot=True))

            assert stage.submitted["request_text"].endswith(": 帮我看看")

        play(tmp_path, scenario)

    def test_somebody_else_mentioned_is_shown_by_name_and_alias(self, tmp_path: Path) -> None:
        # 模型要再 @ 他时，别名是唯一认得回来的写法。
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event(
                "@_user_1 说的对吗", at_bot=True, mentions=[mention(1, BOB, f"鲍勃 {ALICE}")],
            ))

            request = stage.submitted["request_text"]
            assert request.endswith(f"@鲍勃 {alias(stage, ALICE)}({alias(stage, BOB)}) 说的对吗")
            assert stage.submitted["memory_hints"]["subjects"] == [alias(stage, ALICE), alias(stage, BOB)]

        play(tmp_path, scenario)

    def test_a_prefix_calls_the_bot_and_is_stripped_from_the_request(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("！帮我查一下"))

            assert stage.submitted["request_text"].endswith(": 帮我查一下")

        play(tmp_path, scenario, signal_prefix=True)

    def test_the_bots_own_reply_joins_the_talk(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("你觉得呢", at_bot=True))

            await stage.answer("吃面")

            assert window(stage)[-1].endswith(f"{inbound_text.BOT_NAME}: 吃面")

        play(tmp_path, scenario)


class TestReplies:
    def test_the_first_part_quotes_the_message_that_called_the_bot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("你觉得呢", at_bot=True, message_id="om_ask"))

            await stage.answer(f"吃面[SPLIT][at:{alias(stage, ALICE)}] 你定")

            first, second = stage.platform.posted
            assert (first.reply_to, first.markdown) == ("om_ask", "吃面")
            # 引用只挂在第一条上：条条都引用同一句就成了刷屏。
            assert (second.reply_to, second.receive_id, second.receive_id_type) == ("", ROOM, "chat_id")
            assert second.markdown == f'<at user_id="{ALICE}"></at> 你定'

        play(tmp_path, scenario)

    def test_only_a_reply_to_an_admin_can_mention_everyone(self, tmp_path: Path) -> None:
        # 能触发机器人的人都能让模型写出 @全体成员。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("通知一下大家", at_bot=True, sender=BOB))
            await stage.answer("[at:all] 开会")
            await stage.receive(message_event("通知一下大家", at_bot=True, sender=ALICE))
            await stage.answer("[at:all] 开会")

            from_member, from_admin = (posted.markdown for posted in stage.platform.posted)
            assert from_member == "@all 开会"
            assert from_admin == '<at user_id="all"></at> 开会'

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_quoting_can_be_switched_off(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你觉得呢", at_bot=True))

            await stage.answer("吃面")

            [posted] = stage.platform.posted
            assert (posted.reply_to, posted.receive_id) == ("", ROOM)

        play(tmp_path, scenario, reply_to_trigger=False)

    def test_inside_a_thread_the_reply_always_quotes(self, tmp_path: Path) -> None:
        # 不引用的话回复就落到话题外面去了。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你觉得呢", at_bot=True, message_id="om_ask", thread_id="omt_1"))

            await stage.answer("吃面")

            [posted] = stage.platform.posted
            assert posted.reply_to == "om_ask"

        play(tmp_path, scenario, reply_to_trigger=False)

    def test_a_quoted_message_that_is_gone_does_not_lose_the_reply(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你觉得呢", at_bot=True))
            stage.platform.faults.append(ApiError(230011, "The message was withdrawn"))

            await stage.answer("吃面")

            [posted] = stage.platform.posted
            assert (posted.reply_to, posted.receive_id, posted.markdown) == ("", ROOM, "吃面")

        play(tmp_path, scenario)

    def test_a_replayed_event_is_not_sent_twice(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            await stage.answer("好的")
            await stage.answer("好的")

            assert len(stage.platform.posted) == 1

        play(tmp_path, scenario)

    def test_replies_over_the_part_limit_are_folded_into_the_last_one(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            await stage.answer("一[SPLIT]二[SPLIT]三[SPLIT]四")

            assert len(stage.platform.posted) == 2
            assert stage.platform.posted[0].markdown == "一"
            assert all(word in stage.platform.posted[1].markdown for word in "二三四")

        play(tmp_path, scenario, max_reply_parts=2)

    def test_a_reply_that_chose_silence_sends_nothing(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            await stage.answer("", action_type=OUTBOUND_NO_REPLY)

            assert stage.platform.posted == []

        play(tmp_path, scenario)


class TestSendFailures:
    def test_an_unanswered_send_is_retried_under_the_same_dedupe_key(self, tmp_path: Path) -> None:
        # 回执没回来不等于没发出去：带着同一个去重键重发，平台只认一次。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你觉得呢", at_bot=True))
            stage.platform.faults.append(LOST_REPLY)

            with pytest.raises(SendError) as failed:
                await stage.answer("吃面")
            await stage.answer("吃面")

            assert failed.value.retryable and not failed.value.ambiguous_ack
            keys = [call["body"]["uuid"] for call in stage.platform.calls if call["path"].endswith(_REPLY_PATH)]
            assert len(keys) == 2 and keys[0] == keys[1] and 0 < len(keys[0]) <= 50
            assert len(stage.platform.posted) == 1

        play(tmp_path, scenario)

    def test_a_request_that_never_left_is_safe_to_send_again(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))
            stage.platform.faults.append(HttpFailed("connection refused", sent=False))

            with pytest.raises(SendNotStartedError):
                await stage.answer("好的")
            await stage.answer("好的")

            assert len(stage.platform.posted) == 1

        play(tmp_path, scenario)

    def test_a_refusal_is_final_unless_the_platform_says_try_later(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))
            stage.platform.faults.extend([ApiError(230013, "Bot has NO availability to this user"), ApiError(230020, "rate")])

            with pytest.raises(SendError) as refused:
                await stage.answer("好的", event_id="first")
            with pytest.raises(SendError) as throttled:
                await stage.answer("好的", event_id="second")

            assert refused.value.definitely_not_sent and not refused.value.retryable
            assert throttled.value.definitely_not_sent and throttled.value.retryable
            assert stage.platform.posted == []

        play(tmp_path, scenario)

    def test_parts_of_one_reply_never_share_a_dedupe_key(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            await stage.answer("一[SPLIT]一")

            first, second = stage.platform.posted
            assert first.uuid and second.uuid and first.uuid != second.uuid

        play(tmp_path, scenario)


class TestCommands:
    def test_whoami_in_private_tells_the_caller_their_own_id(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/我是谁", private=True))

            assert stage.core.submissions == []
            [posted] = stage.platform.posted
            assert posted.receive_id == private_chat_of(ALICE)
            assert ALICE in posted.markdown and "不是这个机器人的管理员" in posted.markdown

        play(tmp_path, scenario)

    def test_whoami_tells_an_admin_they_are_one(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("／我是谁", private=True))

            assert "你是这个机器人的管理员" in stage.platform.posted[0].markdown

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_whoami_in_a_group_gives_the_chat_id_and_keeps_the_callers_id_private(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/我是谁", message_id="om_who"))

            assert stage.core.submissions == []
            [posted] = stage.platform.posted
            assert posted.reply_to == "om_who"
            assert ROOM in posted.markdown and ALICE not in posted.markdown

        play(tmp_path, scenario)

    def test_binding_in_private_issues_a_one_time_code(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/绑定身份", private=True))

            [request] = stage.core.identity
            assert request["action"] == "issue" and request["alias"] == alias(stage, ALICE)
            assert request["conversation_key"].startswith("feishu_private:")
            assert "K7M2Q9" in stage.platform.posted[0].markdown
            assert stage.core.submissions == []

        play(tmp_path, scenario)

    def test_a_code_from_another_channel_is_redeemed_here(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/绑定身份 K7M2Q9", private=True))

            [request] = stage.core.identity
            assert (request["action"], request["code"]) == ("redeem", "K7M2Q9")
            assert "认好了" in stage.platform.posted[0].markdown

        play(tmp_path, scenario)

    def test_binding_is_refused_in_a_group(self, tmp_path: Path) -> None:
        # 码发在群里全群都看得见。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/绑定身份"))

            assert stage.core.identity == []
            assert "私聊" in stage.platform.posted[0].markdown

        play(tmp_path, scenario)


class TestApprovals:
    def test_with_no_admin_configured_the_operation_is_denied_at_once(self, tmp_path: Path) -> None:
        # 挂着只会等到超时。
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            [decision] = stage.core.decisions
            assert (decision["approval_id"], decision["decision"]) == ("ap-1", "deny")
            assert stage.platform.posted == []

        play(tmp_path, scenario)

    def test_every_admin_gets_a_card_and_the_requester_is_told_to_wait(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("改一下配置", private=True, sender=CAROL))

            await stage.adapter.callbacks.show_approval_ui(
                "ap-1", "write_file", {"path": "bot.py"},
                conversation_key=stage.submitted["conversation_key"], session_id="session-1",
            )

            cards = [posted for posted in stage.platform.posted if posted.msg_type == "interactive"]
            assert [(card.receive_id, card.receive_id_type) for card in cards] == [(ALICE, "open_id"), (BOB, "open_id")]
            assert cards[0].content == {"type": "card", "data": {"card_id": "card_1"}}
            body = json.dumps(stage.platform.cards["card_1"], ensure_ascii=False)
            assert "bot.py" in body and "ap-1" in body and '"tag": "button"' in body
            # 按钮带不了时长，卡片上得说还有引用回复这条路。
            assert "同意 2h" in body
            [notice] = stage.platform.sent_to(CAROL)
            assert "管理员" in notice.markdown

        play(tmp_path, scenario, admin_users=[ALICE, BOB])

    def test_a_click_submits_the_decision_and_retires_every_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            reply = await stage.receive(approval_click(ALICE, "ap-1", "allow"))

            assert reply["toast"] == {"type": "success", "content": "已同意审批：ap-1"}
            [decision] = stage.core.decisions
            assert decision["decision"] == "allow"
            assert decision["approver"] == {"platform": "feishu", "user_id": ALICE, "bot_scope": APP_ID}
            assert (decision["grant_minutes"], decision["grant_permanent"]) == (None, False)
            for card in stage.platform.cards.values():
                assert card["header"]["template"] == "green"
                assert '"tag": "button"' not in json.dumps(card)

        play(tmp_path, scenario, admin_users=[ALICE, BOB])

    def test_the_decider_sees_the_receipt_and_the_others_see_who_decided(self, tmp_path: Path) -> None:
        # 授权是给作决定的那一位的，回执只写在他自己那张卡片上。
        async def scenario(stage: Stage) -> None:
            stage.platform.names[ALICE] = "爱丽丝"
            await stage.receive(message_event("在吗", private=True))
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            await stage.receive(approval_click(ALICE, "ap-1", "allow"))

            own, other = (json.dumps(card, ensure_ascii=False) for card in stage.platform.cards.values())
            assert "已同意审批：ap-1" in own and "操作：write_file" in own
            assert "已同意，由 爱丽丝 处理" in other and "已同意审批" not in other

        play(tmp_path, scenario, admin_users=[ALICE, BOB])

    def test_only_one_admin_decides(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})
            await stage.receive(approval_click(ALICE, "ap-1", "deny"))

            reply = await stage.receive(approval_click(BOB, "ap-1", "allow"))

            assert reply["toast"]["type"] == "warning" and "ap-1" in reply["toast"]["content"]
            assert [decision["decision"] for decision in stage.core.decisions] == ["deny"]

        play(tmp_path, scenario, admin_users=[ALICE, BOB])

    def test_a_click_from_someone_who_is_not_an_admin_changes_nothing(self, tmp_path: Path) -> None:
        # 卡片谁都点得到：管理员可能把它转进群里。
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            reply = await stage.receive(approval_click(CAROL, "ap-1", "allow"))

            assert reply["toast"]["type"] == "error"
            assert stage.core.decisions == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_decision_that_could_not_be_submitted_can_be_made_again(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})
            stage.core.approve_result = False

            failed = await stage.receive(approval_click(ALICE, "ap-1", "allow"))
            stage.core.approve_result = True
            retried = await stage.receive(approval_click(ALICE, "ap-1", "allow"))

            assert failed["toast"]["type"] == "warning" and retried["toast"]["type"] == "success"

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_typed_command_works_when_the_card_does_not(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            await stage.receive(message_event("/审批 拒绝 ap-1", private=True))

            [decision] = stage.core.decisions
            assert (decision["approval_id"], decision["decision"]) == ("ap-1", "deny")
            assert stage.platform.posted[-1].markdown == "已拒绝审批：ap-1\n操作：write_file"
            assert stage.core.submissions == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_typed_approval_can_carry_how_long_the_pass_lasts(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})
            await stage.adapter.callbacks.show_approval_ui("ap-2", "write_file", {"path": "bot.py"})

            await stage.receive(message_event("/审批 同意 ap-1 2h", private=True))
            await stage.receive(message_event("/审批 同意 ap-2 永久", private=True))

            timed, forever = stage.core.decisions
            assert (timed["grant_minutes"], timed["grant_permanent"]) == (120, False)
            assert (forever["grant_minutes"], forever["grant_permanent"]) == (None, True)

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_duration_that_cannot_be_read_decides_nothing(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            await stage.receive(message_event("/审批 同意 ap-1 一会儿", private=True))

            assert stage.core.decisions == []
            assert stage.platform.posted[-1].markdown == approval_receipts.GRANT_DURATION_HINT

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_quoting_the_card_with_one_word_decides(self, tmp_path: Path) -> None:
        # 卡片在，指的是哪条就没有歧义，不用带编号。
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})
            [card] = stage.platform.sent_to(ALICE)

            await stage.receive(message_event("同意 单次", private=True, parent_id=card.message_id))

            [decision] = stage.core.decisions
            assert (decision["approval_id"], decision["decision"], decision["grant_minutes"]) == ("ap-1", "allow", 0)
            assert stage.platform.posted[-1].markdown.startswith("已同意审批：ap-1")
            assert stage.core.submissions == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_quoting_somebody_elses_card_is_ordinary_talk(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})
            [card] = stage.platform.sent_to(ALICE)

            await stage.receive(message_event("同意", private=True, sender=BOB, parent_id=card.message_id))

            assert stage.core.decisions == []
            assert len(stage.core.submissions) == 1

        play(tmp_path, scenario, admin_users=[ALICE, BOB])

    def test_quoting_a_card_already_settled_says_so(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})
            [card] = stage.platform.sent_to(ALICE)
            await stage.receive(approval_click(ALICE, "ap-1", "allow"))

            await stage.receive(message_event("拒绝", private=True, parent_id=card.message_id))

            assert [decision["decision"] for decision in stage.core.decisions] == ["allow"]
            assert stage.platform.posted[-1].markdown.startswith("该审批已被处理：ap-1（已同意")

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_an_admin_can_take_back_their_own_pass(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.core.revoked = ["grant-1", "grant-2"]

            await stage.receive(message_event("/审批 收回", private=True))

            assert stage.core.revocations == [
                {"identity": {"platform": "feishu", "user_id": ALICE, "bot_scope": APP_ID}},
            ]
            assert stage.platform.posted[-1].markdown == approval_receipts.revoke_receipt(2)
            assert stage.core.submissions == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_taking_back_a_pass_is_for_admins_only(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/审批 收回", private=True, sender=CAROL))

            assert stage.core.revocations == []
            assert "只有管理员" in stage.platform.posted[-1].markdown

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_typed_command_from_a_stranger_is_turned_away(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            await stage.receive(message_event("/审批 同意 ap-1", private=True, sender=CAROL))

            assert stage.core.decisions == []
            assert "只有管理员" in stage.platform.sent_to(CAROL)[-1].markdown

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_an_approval_settled_elsewhere_retires_the_cards(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            await stage.adapter.callbacks.close_approval_ui("ap-1", status=APPROVAL_ALLOWED)
            await stage.adapter.drained()
            reply = await stage.receive(approval_click(ALICE, "ap-1", "deny"))

            assert '"tag": "button"' not in json.dumps(stage.platform.cards["card_1"])
            assert reply["toast"]["type"] == "warning" and stage.core.decisions == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_card_that_reaches_nobody_denies_the_operation(self, tmp_path: Path) -> None:
        # 管理员没和机器人说过话、或者不在应用的可用范围里。
        async def scenario(stage: Stage) -> None:
            stage.platform.faults.append(ApiError(230013, "Bot has NO availability to this user"))

            await stage.adapter.callbacks.show_approval_ui("ap-1", "write_file", {"path": "bot.py"})

            [decision] = stage.core.decisions
            assert decision["decision"] == "deny"

        play(tmp_path, scenario, admin_users=[ALICE])


class TestInboundAttachments:
    def test_a_picture_lands_in_the_workspace_and_rides_along(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["img_in"] = Download(PNG, "image/png")

            await stage.receive(message_event(private=True, message_type="image", content={"image_key": "img_in"}))

            [attachment] = stage.submitted["attachments"]
            assert (attachment["type"], attachment["mime_type"]) == ("image", "image/png")
            assert attachment["path"].startswith("data/attachments/")
            assert (tmp_path / attachment["path"]).read_bytes() == PNG
            assert stage.submitted["route_hints"]["has_image"] is True
            assert stage.submitted["request_text"].endswith(": [图片]")

        play(tmp_path, scenario)

    def test_a_file_keeps_its_name(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["file_in"] = Download(b"meeting notes", "text/plain")

            await stage.receive(message_event(
                private=True, message_type="file", content={"file_key": "file_in", "file_name": "notes.txt"},
            ))

            [attachment] = stage.submitted["attachments"]
            assert (attachment["type"], attachment["name"]) == ("file", "notes.txt")
            assert (tmp_path / attachment["path"]).read_bytes() == b"meeting notes"

        play(tmp_path, scenario)

    def test_a_type_that_is_not_accepted_is_never_downloaded(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event(
                private=True, message_type="file", content={"file_key": "file_in", "file_name": "run.exe"},
            ))

            assert stage.submitted["attachments"] is None
            assert "【附件处理提示】" in stage.submitted["text"]
            assert "文件 run.exe：" in stage.submitted["text"]
            assert not any(_RESOURCES_PATH in call["path"] for call in stage.platform.calls)

        play(tmp_path, scenario)

    def test_a_picture_over_the_limit_is_left_behind_with_a_note(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["img_in"] = Download(PNG + b"\x00" * 4096, "image/png")

            await stage.receive(message_event(private=True, message_type="image", content={"image_key": "img_in"}))

            assert stage.submitted["attachments"] is None
            assert "图片：超过大小上限" in stage.submitted["text"]

        play(tmp_path, scenario, image_max_bytes=1024)

    def test_something_that_only_claims_to_be_a_picture_is_not_passed_on(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["img_in"] = Download(b"%PDF-1.7 not a picture", "image/png")

            await stage.receive(message_event(private=True, message_type="image", content={"image_key": "img_in"}))

            assert stage.submitted["attachments"] is None
            assert "图片：不是能看的图片格式" in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_with_picture_input_off_nothing_is_fetched(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event(private=True, message_type="image", content={"image_key": "img_in"}))

            assert stage.submitted["attachments"] is None
            assert not any(_RESOURCES_PATH in call["path"] for call in stage.platform.calls)

        play(tmp_path, scenario, enable_image_input=False)

    def test_a_voice_message_is_handed_over_as_audio(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["voice_in"] = Download(OGG, "application/octet-stream")

            await stage.receive(message_event(
                private=True, message_type="audio", content={"file_key": "voice_in", "duration": 3400},
            ))

            [attachment] = stage.submitted["attachments"]
            assert (attachment["type"], attachment["mime_type"], attachment["name"]) == ("audio", "audio/ogg", "audio.ogg")
            assert attachment["path"].startswith("data/attachments/") and attachment["path"].endswith(".ogg")
            assert (tmp_path / attachment["path"]).read_bytes() == OGG
            assert stage.submitted["route_hints"]["has_image"] is False
            assert stage.submitted["request_text"].endswith(": [语音 3 秒]")

        play(tmp_path, scenario)

    def test_a_video_keeps_its_name(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["clip_in"] = Download(MP4, "video/mp4")

            await stage.receive(message_event(
                private=True, message_type="media",
                content={"file_key": "clip_in", "image_key": "img_cover", "file_name": "demo.mp4", "duration": 12000},
            ))

            [attachment] = stage.submitted["attachments"]
            assert (attachment["type"], attachment["mime_type"], attachment["name"]) == ("video", "video/mp4", "demo.mp4")
            assert (tmp_path / attachment["path"]).read_bytes() == MP4

        play(tmp_path, scenario)

    def test_a_voice_over_the_limit_is_left_behind_with_a_note(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["voice_in"] = Download(OGG + b"\x00" * 4096, "audio/ogg")

            await stage.receive(message_event(private=True, message_type="audio", content={"file_key": "voice_in"}))

            assert stage.submitted["attachments"] is None
            assert "语音：超过大小上限" in stage.submitted["text"]

        play(tmp_path, scenario, audio_max_bytes=1024)

    @pytest.mark.parametrize("message_type,content,note", [
        ("audio", {"file_key": "media_in"}, "语音：不是模型收得下的音视频格式"),
        ("media", {"file_key": "media_in", "file_name": "demo.mp4"}, "视频 demo.mp4：不是模型收得下的音视频格式"),
    ])
    def test_a_recording_the_model_cannot_take_is_not_passed_on(
        self, tmp_path: Path, message_type: str, content: dict[str, Any], note: str,
    ) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.resources["media_in"] = Download(b"#!AMR\n" + b"\x00" * 32, "audio/amr")

            await stage.receive(message_event(private=True, message_type=message_type, content=content))

            assert stage.submitted["attachments"] is None
            assert note in stage.submitted["text"]

        play(tmp_path, scenario)

    @pytest.mark.parametrize("message_type,switch", [("audio", "enable_audio_input"), ("media", "enable_video_input")])
    def test_with_its_input_off_a_recording_is_never_fetched(self, tmp_path: Path, message_type: str, switch: str) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event(private=True, message_type=message_type, content={"file_key": "media_in"}))

            assert stage.submitted["attachments"] is None
            assert not any(_RESOURCES_PATH in call["path"] for call in stage.platform.calls)

        play(tmp_path, scenario, **{switch: False})


class TestOutboundAttachments:
    def test_a_delivered_file_is_uploaded_and_sent_as_its_own_message(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            report = tmp_path / "data" / "out" / "report.pdf"
            report.parent.mkdir(parents=True)
            report.write_bytes(b"%PDF-1.7 report")
            await stage.receive(message_event("报告呢", private=True))

            await stage.answer("给你", attachments=[{"path": "data/out/report.pdf", "name": "report.pdf"}])

            text, sent = stage.platform.posted
            assert text.markdown == "给你"
            assert (sent.msg_type, sent.content) == ("file", {"file_key": "file_1"})
            assert sent.receive_id == private_chat_of(ALICE)
            assert stage.platform.uploads == {"file_1": b"%PDF-1.7 report"}

        play(tmp_path, scenario)

    def test_a_delivered_picture_is_sent_as_a_picture(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            chart = tmp_path / "data" / "out" / "chart.png"
            chart.parent.mkdir(parents=True)
            chart.write_bytes(PNG)
            await stage.receive(message_event("图呢", private=True))

            await stage.answer("", attachments=[{"path": "data/out/chart.png"}])

            [sent] = stage.platform.posted
            assert (sent.msg_type, sent.content) == ("image", {"image_key": "img_1"})

        play(tmp_path, scenario)

    def test_one_bad_attachment_does_not_hold_back_the_others(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            chart = tmp_path / "data" / "out" / "chart.png"
            chart.parent.mkdir(parents=True)
            chart.write_bytes(PNG)
            await stage.receive(message_event("图呢", private=True))

            with pytest.raises(AttachmentBatchError):
                await stage.answer("", attachments=[{"path": "data/out/missing.png"}, {"path": "data/out/chart.png"}])

            assert [sent.msg_type for sent in stage.platform.posted] == ["image"]

        play(tmp_path, scenario)

    def test_a_path_outside_the_data_directory_is_refused(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            (tmp_path / "secret.txt").write_text("token", encoding="utf-8")
            await stage.receive(message_event("给我", private=True))

            with pytest.raises(AttachmentBatchError):
                await stage.answer("", attachments=[{"path": "secret.txt"}])

            assert stage.platform.posted == [] and stage.platform.uploads == {}

        play(tmp_path, scenario)


class TestReactions:
    def test_a_reaction_lands_on_the_message_that_called_the_bot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("谢谢", at_bot=True, message_id="om_thanks"))

            await stage.answer("[REACT:HEART]不客气")

            assert stage.platform.reactions == [("om_thanks", "HEART")]
            assert stage.platform.posted[0].markdown == "不客气"

        play(tmp_path, scenario)

    def test_a_reaction_alone_is_a_whole_reply(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("谢谢", private=True, message_id="om_thanks"))

            await stage.answer("[REACT:THUMBSUP]")

            assert stage.platform.reactions == [("om_thanks", "THUMBSUP")]
            assert stage.platform.posted == []

        play(tmp_path, scenario)

    def test_an_id_outside_the_catalog_is_dropped_without_losing_the_text(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("谢谢", private=True))

            await stage.answer("[REACT:NOT_A_REAL_ONE]不客气")

            assert stage.platform.reactions == []
            assert stage.platform.posted[0].markdown == "不客气"

        play(tmp_path, scenario)

    def test_reactions_can_be_switched_off(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("谢谢", private=True))

            await stage.answer("[REACT:HEART]不客气")

            assert stage.platform.reactions == []
            assert stage.platform.posted[0].markdown == "不客气"
            assert "REACT" not in json.dumps(stage.submitted["output_guide"], ensure_ascii=False)

        play(tmp_path, scenario, enable_reactions=False)


class TestMergedForwards:
    def test_a_record_sent_straight_to_the_bot_is_read_line_by_line(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.names.update({DAVE: "戴夫", CAROL: "卡萝"})
            merged_forward(
                stage.platform,
                forwarded_child("om_c1", DAVE, "周五上线"),
                forwarded_child("om_c2", CAROL, "测试还没跑完", minute=1),
            )

            await stage.receive(forward_event(private=True))

            record = f"{forwarded.HEADING}\n1. [06:13] 戴夫: 周五上线\n2. [06:14] 卡萝: 测试还没跑完\n{forwarded.ENDING}"
            assert record in stage.submitted["text"]
            assert "[合并转发的聊天记录]" not in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_replying_to_a_record_shows_all_of_it(self, tmp_path: Path) -> None:
        # 引用的普通消息压成一行、截到上限；聊天记录这样一压，后面几条就没了。
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.names[DAVE] = "戴夫"
            merged_forward(stage.platform, *(
                forwarded_child(f"om_c{index}", DAVE, f"第 {index} 件事要在周五之前做完", minute=index)
                for index in range(1, 7)
            ))

            await stage.receive(message_event("总结一下", sender=BOB, at_bot=True, parent_id=FORWARD))

            text = stage.submitted["text"]
            opening = f"{inbound_text.QUOTE_HEADING}\n爱丽丝({alias(stage, ALICE)}): {forwarded.HEADING}\n1. [06:14] 戴夫: 第 1 件事"
            assert opening in text
            assert f"6. [06:19] 戴夫: 第 6 件事要在周五之前做完\n{forwarded.ENDING}" in text

        play(tmp_path, scenario, history_text_limit=50)

    def test_pictures_inside_are_named_but_never_fetched(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            merged_forward(
                stage.platform,
                forwarded_child("om_c1", DAVE, msg_type="image", content={"image_key": "img_inside"}),
            )

            await stage.receive(forward_event(private=True))

            assert "1. [06:13] 转发用户: [图片]" in stage.submitted["text"]
            assert stage.submitted["attachments"] is None
            assert not [call for call in stage.platform.calls if _RESOURCES_PATH in call["path"]]

        play(tmp_path, scenario)

    def test_a_record_nested_inside_stays_a_placeholder(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            merged_forward(
                stage.platform,
                forwarded_child("om_c1", DAVE, "看下面这段"),
                forwarded_child("om_inner", DAVE, msg_type=forwarded.MERGE_FORWARD, content={"text": "Merged and Forwarded Message"}),
                forwarded_child("om_deep", CAROL, "里层的一句话", upper="om_inner"),
            )

            await stage.receive(forward_event(private=True))

            text = stage.submitted["text"]
            assert "2. [06:13] 转发用户: [合并转发的聊天记录]" in text
            assert "里层的一句话" not in text

        play(tmp_path, scenario)

    def test_a_record_that_cannot_be_fetched_stays_a_placeholder(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(forward_event(private=True))

            assert "[合并转发的聊天记录]" in stage.submitted["text"]
            assert forwarded.HEADING not in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_strangers_in_the_record_are_not_given_an_alias(self, tmp_path: Path) -> None:
        # 转来的多是和这里无关的人：给每个人都开一个别名，别名表就被路人占满了。
        async def scenario(stage: Stage) -> None:
            stage.platform.names[DAVE] = "戴夫"
            merged_forward(stage.platform, forwarded_child("om_c1", DAVE, "周五上线"))

            await stage.receive(forward_event(private=True))

            assert stage.adapter.aliases.user_alias_of(DAVE) is None

        play(tmp_path, scenario)

    def test_someone_already_known_here_keeps_their_alias(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("我先说一句", sender=BOB))
            merged_forward(stage.platform, forwarded_child("om_c1", BOB, "周五上线"))

            await stage.receive(message_event("这是谁说的", at_bot=True, parent_id=FORWARD))

            assert f"1. [06:13] 鲍勃({alias(stage, BOB)}): 周五上线" in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_a_long_record_is_cut_with_a_note(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            merged_forward(stage.platform, *(
                forwarded_child(f"om_c{index}", DAVE, f"第 {index} 句") for index in range(forwarded.MAX_MESSAGES + 5)
            ))

            await stage.receive(forward_event(private=True))

            text = stage.submitted["text"]
            assert f"{forwarded.MAX_MESSAGES}. [06:13] 转发用户: 第 {forwarded.MAX_MESSAGES - 1} 句" in text
            assert f"第 {forwarded.MAX_MESSAGES} 句" not in text
            assert f"…（后面还有 5 条没有带上）\n{forwarded.ENDING}" in text

        play(tmp_path, scenario)


class TestWorkingMark:
    def test_a_message_for_the_bot_is_marked_until_the_reply_is_out(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("帮我查一下", private=True, message_id="om_ask"))
            assert stage.platform.reactions == [("om_ask", WORKING_EMOJI)]

            await stage.answer("查到了")

            assert stage.platform.reactions == []
            assert stage.platform.posted[0].markdown == "查到了"

        play(tmp_path, scenario)

    def test_a_mention_in_a_group_is_marked_too(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", at_bot=True, message_id="om_call"))

            assert stage.platform.reactions == [("om_call", WORKING_EMOJI)]

        play(tmp_path, scenario)

    def test_talk_the_bot_only_overheard_is_not_marked(self, tmp_path: Path) -> None:
        # 插不插话由模型定：贴了又决定不开口，像是话说到一半。
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("有人知道几点开会吗", sender=BOB))

            assert stage.submitted["route_hints"]["delivery_purpose"] == "ambient"
            assert reaction_calls(stage) == []

        play(tmp_path, scenario, llm_intent_enabled=True)

    def test_the_models_own_reaction_stays_after_the_mark_is_gone(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("谢谢", private=True, message_id="om_thanks"))

            await stage.answer("[REACT:HEART]不客气")

            assert stage.platform.reactions == [("om_thanks", "HEART")]

        play(tmp_path, scenario)

    def test_it_can_be_switched_off(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True))
            await stage.answer("在")

            assert reaction_calls(stage) == []

        play(tmp_path, scenario, enable_working_mark=False)

    def test_a_mark_that_could_not_be_placed_holds_nothing_back(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.reaction_faults.append(HttpFailed("timed out", sent=False))
            await stage.receive(message_event("在吗", private=True))

            await stage.answer("在")

            assert stage.platform.posted[0].markdown == "在"
            assert reaction_calls(stage) == ["POST"]

        play(tmp_path, scenario)

    def test_a_reply_that_beats_the_mark_leaves_nothing_behind(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            gate = stage.platform.reaction_gate = asyncio.Event()
            document = message_event("在吗", private=True, message_id="om_fast")
            stage.platform.hear(document)
            await stage.adapter.handle_event(document)
            await until(lambda: stage.adapter.session_state.get_trigger(1) is not None)

            answering = asyncio.ensure_future(stage.answer("在"))
            await until(lambda: stage.platform.posted)
            # 回复已经出去了，贴表态的请求还没答回来。
            assert stage.platform.reactions == []
            gate.set()
            await answering

            assert stage.platform.reactions == []
            assert reaction_calls(stage) == ["POST", "DELETE"]

        play(tmp_path, scenario)

    def test_a_reply_that_could_not_be_sent_still_lifts_the_mark(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True))
            stage.platform.faults.append(ApiError(230001, "invalid request"))

            with pytest.raises(SendError):
                await stage.answer("在")

            assert stage.platform.reactions == []

        play(tmp_path, scenario)

    @pytest.mark.parametrize("ending", ["cancelled", "timed_out", "context_cleared"])
    def test_a_turn_that_ends_without_a_reply_loses_its_mark(self, tmp_path: Path, ending: str) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("算一下", private=True))
            trigger, callbacks = stage.trigger(), stage.adapter.callbacks

            if ending == "cancelled":
                await callbacks.edit_status_message(trigger, "⚠️ 任务已取消。")
            elif ending == "timed_out":
                await callbacks.delete_status_message(trigger)
            else:
                await callbacks.on_context_reset(trigger.conversation_key, "clear", [trigger])

            assert stage.platform.reactions == []
            assert reaction_calls(stage) == ["POST", "DELETE"]

        play(tmp_path, scenario)

    def test_marks_still_up_are_lifted_when_the_process_stops(self, tmp_path: Path) -> None:
        async def run() -> None:
            async with staged(tmp_path) as stage:
                await stage.receive(message_event("算一下", private=True, message_id="om_long"))
                platform = stage.platform
                assert platform.reactions == [("om_long", WORKING_EMOJI)]
            # 留在消息上的话，看起来会一直像是还在处理。
            assert platform.reactions == []

        asyncio.run(run())


class TestQuotedMessages:
    def test_the_message_being_replied_to_is_shown_to_the_model(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.messages["om_parent"] = {
                "message_id": "om_parent", "msg_type": "text", "chat_id": ROOM,
                "body": {"content": json.dumps({"text": "明天十点开会"}, ensure_ascii=False)},
                "sender": {"id": BOB, "sender_type": "user"},
            }

            await stage.receive(message_event("这个要准备什么", at_bot=True, parent_id="om_parent"))

            quoted = f"{inbound_text.QUOTE_HEADING}\n鲍勃({alias(stage, BOB)}): 明天十点开会"
            assert quoted in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_replying_to_the_bot_calls_it_without_a_mention(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("你觉得呢", at_bot=True))
            await stage.answer("吃面")

            await stage.receive(message_event("为什么", sender=BOB, parent_id=stage.platform.posted[-1].message_id))

            assert len(stage.core.submissions) == 2
            assert stage.submitted["request_text"].endswith(": 为什么")

        play(tmp_path, scenario)

    def test_after_a_restart_the_platform_still_says_which_messages_were_the_bots(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.messages["om_old"] = {
                "message_id": "om_old", "msg_type": "post", "chat_id": ROOM,
                "body": {"content": json.dumps({"title": "", "content": [[{"tag": "text", "text": "吃面"}]]}, ensure_ascii=False)},
                "sender": {"id": APP_ID, "sender_type": "app"},
            }

            await stage.receive(message_event("为什么", sender=BOB, parent_id="om_old"))

            assert f"{inbound_text.QUOTE_HEADING}\n{inbound_text.BOT_NAME}: 吃面" in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_a_reply_to_someone_else_is_just_talk(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.platform.messages["om_parent"] = {
                "message_id": "om_parent", "msg_type": "text", "chat_id": ROOM,
                "body": {"content": json.dumps({"text": "明天十点开会"}, ensure_ascii=False)},
                "sender": {"id": ALICE, "sender_type": "user"},
            }

            await stage.receive(message_event("收到", sender=BOB, parent_id="om_parent"))

            assert stage.core.submissions == []

        play(tmp_path, scenario)


class TestJoiningIn:
    def test_the_model_is_asked_whether_to_join_talk_not_addressed_to_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("明天有空吗", sender=ALICE, at_bot=False))
            stage.core.submissions.clear()

            await stage.receive(message_event("有人知道几点开会吗", sender=BOB))

            [asked] = stage.core.judged[-1:]
            assert asked["text"] == "有人知道几点开会吗" and asked["channel"] == "feishu_group"
            assert asked["speaker"] == "鲍勃"
            assert any("明天有空吗" in line for line in asked["context_lines"])
            assert not any("有人知道几点开会吗" in line for line in asked["context_lines"])
            sent = stage.submitted
            assert sent["text"].endswith(inbound_text.INTERJECT_REQUEST)
            assert sent["route_hints"]["delivery_purpose"] == "ambient"

        play(tmp_path, scenario, llm_intent_enabled=True)

    def test_an_uninvited_reply_does_not_quote_anyone(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("有人知道几点开会吗", sender=BOB))

            await stage.answer("十点")

            [posted] = stage.platform.posted
            assert (posted.reply_to, posted.receive_id) == ("", ROOM)

        play(tmp_path, scenario, llm_intent_enabled=True)

    def test_when_the_model_declines_the_bot_stays_out(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            stage.core.verdict = IntentVerdict(agreed=False, decided=True, reason="不关它的事")

            await stage.receive(message_event("有人知道几点开会吗", sender=BOB))

            assert stage.core.submissions == []
            assert len(window(stage)) == 1

        play(tmp_path, scenario, llm_intent_enabled=True)

    def test_a_direct_call_is_never_put_to_the_vote(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.core.verdict = IntentVerdict(agreed=False, decided=True)

            await stage.receive(message_event("几点开会", at_bot=True))

            assert stage.core.judged == [] and len(stage.core.submissions) == 1

        play(tmp_path, scenario, llm_intent_enabled=True)

    def test_choosing_silence_gives_the_uninvited_slot_back(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("有人知道几点开会吗", sender=BOB))
            presence = stage.adapter.presence
            assert presence.proactive_count(ROOM, time.time(), 3600.0) == 1

            await stage.answer("", action_type=OUTBOUND_NO_REPLY)

            assert presence.proactive_count(ROOM, time.time(), 3600.0) == 0
            assert stage.platform.posted == []

        play(tmp_path, scenario, llm_intent_enabled=True)


class TestEnrollment:
    """主动找过它的人才建档，按人存的记忆只给建过档的人加载。"""

    def test_a_private_chat_enrolls_the_person_and_where_that_chat_keeps_its_memory(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            stage.platform.names[ALICE] = "爱丽丝"

            await stage.receive(message_event("你好", private=True))

            name = alias(stage, ALICE)
            entry = memory_subjects.load_roster(tmp_path)[name]
            assert (entry["interactions"], entry["display_name"]) == (1, "爱丽丝")
            assert memory_subjects.private_namespace_of(entry) == conversation_namespace(stage.submitted["conversation_key"])
            assert memory_subjects.resolve_load_subjects(tmp_path, stage.submitted["memory_hints"]["subjects"]) == [name]

        play(tmp_path, scenario)

    def test_calling_it_in_a_group_enrolls_the_caller_without_a_private_chat(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("在吗", at_bot=True))

            roster = memory_subjects.load_roster(tmp_path)
            assert set(roster) == {alias(stage, ALICE)}
            assert roster[alias(stage, ALICE)]["display_name"] == "爱丽丝"
            assert memory_subjects.private_namespace_of(roster[alias(stage, ALICE)]) == ""

        play(tmp_path, scenario)

    def test_talk_it_joins_on_its_own_enrolls_nobody(self, tmp_path: Path) -> None:
        # 插话也建档的话，群一活跃所有人迟早都有档案。
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("有人知道几点开会吗", sender=BOB))

            assert stage.submitted["route_hints"]["delivery_purpose"] == "ambient"
            assert memory_subjects.enrolled_subjects(tmp_path) == set()

        play(tmp_path, scenario, llm_intent_enabled=True)

    def test_an_enrolled_person_is_recognised_by_name_in_what_others_say(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("你好", sender=BOB, private=True))

            await stage.receive(message_event("鲍勃昨天说了什么", at_bot=True))

            assert stage.submitted["memory_hints"]["subjects"] == [alias(stage, ALICE), alias(stage, BOB)]

        play(tmp_path, scenario)


class TestEvents:
    def test_a_message_pushed_twice_is_handled_once(self, tmp_path: Path) -> None:
        # 平台至少投递一次，重推时 event_id 不保证相同。
        async def scenario(stage: Stage) -> None:
            first = message_event("你好", private=True, message_id="om_same")
            again = message_event("你好", private=True, message_id="om_same")

            await stage.receive(first)
            await stage.receive(again)

            assert len(stage.core.submissions) == 1

        play(tmp_path, scenario)

    def test_other_bots_are_not_answered(self, tmp_path: Path) -> None:
        # 两个机器人互相触发会聊个没完。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", at_bot=True, sender="ou_otherbot", sender_type="bot"))

            assert stage.core.submissions == [] and ROOM not in stage.adapter.history

        play(tmp_path, scenario)

    def test_an_event_in_the_old_envelope_is_ignored(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            document = message_event("你好", private=True)
            document["schema"] = "1.0"

            assert await stage.receive(document) is None
            assert stage.core.submissions == []

        play(tmp_path, scenario)

    def test_leaving_a_group_forgets_its_talk(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天吃什么", sender=BOB))
            removed = message_event()
            removed["header"]["event_type"] = events.EVENT_BOT_REMOVED
            removed["event"] = {"chat_id": ROOM}

            await stage.receive(removed)

            assert ROOM not in stage.adapter.history

        play(tmp_path, scenario)


@contextlib.contextmanager
def _within(seconds: int) -> Iterator[None]:
    """到点还没出来就当场失败。空转的事件循环等不到任何超时，只有信号打得断它。"""
    def overdue(*_: Any) -> None:
        raise AssertionError(f"{seconds} 秒了还没出来")

    previous = signal.signal(signal.SIGALRM, overdue)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


class TestWaitingForBackgroundWork:
    def test_work_that_ended_within_the_same_tick_does_not_stall_the_wait(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            async def nothing() -> None:
                return None

            stage.adapter.spawn(nothing())
            # 让它跑完，但还没轮到事件循环把它从后台任务里摘掉。
            await asyncio.sleep(0)
            assert [task.done() for task in stage.adapter._tasks] == [True]

            with _within(5):
                await stage.adapter.drained()

            assert not stage.adapter._tasks

        play(tmp_path, scenario)

    def test_work_started_by_the_work_being_waited_for_is_waited_for_too(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            finished: list[str] = []

            async def later() -> None:
                await asyncio.sleep(0.01)
                finished.append("later")

            async def first() -> None:
                stage.adapter.spawn(later())
                finished.append("first")

            stage.adapter.spawn(first())

            with _within(5):
                await stage.adapter.drained()

            assert finished == ["first", "later"]

        play(tmp_path, scenario)


class TestContextReset:
    def test_clearing_the_context_empties_the_group_window(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天吃什么", sender=BOB))
            await stage.receive(message_event("你觉得呢", at_bot=True))

            await stage.adapter.callbacks.on_context_reset(stage.submitted["conversation_key"], "clear", [])
            await stage.receive(message_event("还在吗", at_bot=True))

            assert "今天吃什么" not in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_a_reply_still_in_flight_does_not_fall_back_into_the_cleared_window(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你觉得呢", at_bot=True))
            pending = stage.trigger()

            await stage.adapter.callbacks.on_context_reset(stage.submitted["conversation_key"], "clear", [pending])
            await stage.answer("吃面")

            # 回复照发，但它是上一段上下文的产物。
            assert len(stage.platform.posted) == 1
            assert ROOM not in stage.adapter.history or window(stage) == []

        play(tmp_path, scenario)

    def test_compaction_keeps_the_window_and_hands_the_recent_talk_over_again(self, tmp_path: Path) -> None:
        # compact 只把早期原文换成摘要，近期的原文下一轮要补回去。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天吃什么", sender=BOB))
            await stage.receive(message_event("你觉得呢", at_bot=True))
            stage.adapter.session_state.accept_watermark(1)

            await stage.adapter.callbacks.on_context_reset(stage.submitted["conversation_key"], "compact", [])
            await stage.receive(message_event("还在吗", at_bot=True))

            assert "今天吃什么" in stage.submitted["text"]

        play(tmp_path, scenario)

    def test_an_engine_restart_hands_the_whole_window_over_again(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天吃什么", sender=BOB))
            await stage.receive(message_event("你觉得呢", at_bot=True))
            stage.adapter.session_state.accept_watermark(1)

            await stage.adapter.callbacks.on_engine_restarted({})
            await stage.receive(message_event("还在吗", at_bot=True))

            assert "今天吃什么" in stage.submitted["text"]

        play(tmp_path, scenario)


class TestLiveState:
    def test_the_published_state_says_who_is_connected_as_what(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("今天吃什么", sender=BOB))
            stage.adapter.connected = True

            stage.adapter.publish_live(force=True)

            state = platform_live.read_live_state(FEISHU, tmp_path)
            assert state[platform_live.CONNECTED] is True and state[platform_live.ONLINE] is True
            assert state[platform_live.ACCOUNT] == APP_ID
            assert state["group_names"] == {ROOM: "家里"}
            assert state[platform_live.PUBLISHED_AT] > 0
            assert state["values"]["group_trigger"] == "mention_only"

        play(tmp_path, scenario)

    def test_missing_scopes_are_published_with_what_each_one_costs(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            assert stage.adapter.live_payload()[platform_live.RUNTIME]["missing_scopes"] == {}

            stage.adapter.missing_scopes = {"im:resource": "发不了图片和文件"}

            runtime = stage.adapter.live_payload()[platform_live.RUNTIME]
            assert runtime["missing_scopes"] == {"im:resource": "发不了图片和文件"}

        play(tmp_path, scenario)

    def test_a_dropped_link_is_not_reported_as_online(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            payload = stage.adapter.live_payload()

            assert payload[platform_live.CONNECTED] is False and payload[platform_live.ONLINE] is False

        play(tmp_path, scenario)

    def test_the_word_list_rules_are_published_for_the_console(self, tmp_path: Path) -> None:
        # 界面按这条规则收名单，自己重写一遍就会收下了保存后又消失。
        async def scenario(stage: Stage) -> None:
            rules = stage.adapter.live_payload()["input_rules"]

            assert rules["admin_users"]["pattern"] == r"^ou_[0-9A-Za-z]+$"
            assert rules["allowed_chats"]["pattern"] == r"^oc_[0-9A-Za-z]+$"

        play(tmp_path, scenario)

    def test_a_list_changed_while_running_takes_effect_on_the_next_message(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))
            configure(stage.adapter, allowed_private_users=[BOB])

            await stage.receive(message_event("还在吗", private=True))

            assert len(stage.core.submissions) == 1

        play(tmp_path, scenario)
