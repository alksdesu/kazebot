"""飞书上和别的渠道一样该有的几样：总命令表、提醒的引用回复、直接回同意、清上下文、安静期、提到的人顺延。"""
from __future__ import annotations

import sys
import time
from pathlib import Path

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
    family,
    isolate,
    mention,
    message_event,
    play,
    window,
)
from adapters._shared import approval_receipts  # noqa: E402
from adapters._shared.feature_gateway import QuietDeliveryDeferred  # noqa: E402
from adapters._shared.inbound_files import attachment_dir  # noqa: E402
from adapters._shared.send_guard import OutboundSendContext  # noqa: E402
from engine import memory_subjects  # noqa: E402

_REMINDER_CONTEXT = "/v1/reminders/reply-context"
_REMINDER_ACTIONS = "/v1/reminders/reply-actions"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


async def pending_approval(stage: Stage, approval_id: str = "ap-1") -> None:
    await stage.adapter.callbacks.show_approval_ui(approval_id, "write_file", {"path": "bot.py"})


class TestHelp:
    def test_the_command_list_is_answered_on_the_spot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/帮助", private=True))

            assert stage.core.submissions == []
            listed = stage.platform.posted[0].markdown
            assert "/我是谁" in listed and "/绑定身份" in listed and "/群协作帮助" in listed
            # 审批那两行别人用不上。
            assert "/审批" not in listed

        play(tmp_path, scenario)

    def test_an_admin_is_also_shown_how_to_decide_approvals(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("／help", private=True))

            listed = stage.platform.posted[0].markdown
            assert approval_receipts.DECIDE_HELP[0] in listed and approval_receipts.REVOKE_HELP[0] in listed

        play(tmp_path, scenario, admin_users=[ALICE])


class TestReminderReplies:
    def test_a_reply_to_something_that_is_no_reminder_is_just_talk(self, tmp_path: Path) -> None:
        # 引用任意一条消息回「完成了」，以前会被当成操作提醒，群里收到一句「提醒操作未完成」。
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("完成了", at_bot=True, parent_id="om_chat"))

            assert stage.core.requests_to(_REMINDER_CONTEXT) and not stage.core.requests_to(_REMINDER_ACTIONS)
            assert "完成了" in stage.submitted["request_text"]

        play(tmp_path, scenario)

    def test_an_ordinary_message_costs_no_reminder_lookup(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("完成了", private=True))

            assert not stage.core.requests_to(_REMINDER_CONTEXT)
            assert len(stage.core.submissions) == 1

        play(tmp_path, scenario)


class TestCommandsInTheWindow:
    def test_what_it_answered_on_the_spot_is_kept_for_the_next_turn(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)

            await stage.receive(message_event("/我是谁"))

            said, answered = window(stage)
            assert "/我是谁" in said and "chat_id" in answered

        play(tmp_path, scenario)


class TestBareApprovalWords:
    def test_a_lone_yes_decides_the_only_pending_approval(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await pending_approval(stage)

            await stage.receive(message_event("同意", private=True))

            [decision] = stage.core.decisions
            assert (decision["approval_id"], decision["decision"]) == ("ap-1", "allow")
            assert stage.core.submissions == []

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_with_two_pending_it_asks_which_one(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await pending_approval(stage, "ap-1")
            await pending_approval(stage, "ap-2")

            await stage.receive(message_event("同意", private=True))

            assert stage.core.decisions == [] and stage.core.submissions == []
            assert stage.platform.sent_to(ALICE)[-1].markdown == approval_receipts.AMBIGUOUS_TARGET_HINT

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_with_nothing_pending_a_yes_is_ordinary_talk(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("同意", private=True))

            assert stage.core.decisions == [] and len(stage.core.submissions) == 1

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_the_shortcut_can_be_switched_off(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await pending_approval(stage)

            await stage.receive(message_event("同意", private=True))

            assert stage.core.decisions == []
            assert stage.platform.sent_to(ALICE)[-1].markdown == approval_receipts.AMBIGUOUS_TARGET_HINT

        play(tmp_path, scenario, admin_users=[ALICE], approval_bare_verb_unique=False)

    def test_somebody_who_is_not_an_admin_is_just_talking(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await pending_approval(stage)

            await stage.receive(message_event("同意", sender=BOB, private=True))

            assert stage.core.decisions == [] and len(stage.core.submissions) == 1

        play(tmp_path, scenario, admin_users=[ALICE])

    def test_a_reply_to_an_unknown_message_falls_back_to_the_only_pending_one_when_allowed(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await pending_approval(stage)

            await stage.receive(message_event("同意", private=True, parent_id="om_elsewhere"))

            assert [decision["approval_id"] for decision in stage.core.decisions] == ["ap-1"]

        play(tmp_path, scenario, admin_users=[ALICE], approval_reply_unique_fallback=True)

    def test_without_the_fallback_such_a_reply_decides_nothing(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await pending_approval(stage)

            await stage.receive(message_event("同意", private=True, parent_id="om_elsewhere"))

            assert stage.core.decisions == []

        play(tmp_path, scenario, admin_users=[ALICE])


class TestClearingAConversation:
    def test_the_group_starts_over_with_nothing_held_against_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            adapter = stage.adapter
            await stage.receive(message_event("在吗", at_bot=True))
            key = stage.submitted["conversation_key"]
            received = attachment_dir(tmp_path, key)
            received.mkdir(parents=True)
            (received / "photo.png").write_bytes(b"x")
            adapter.presence.bot_spoke(ROOM, time.time())
            assert adapter.presence.is_present(ROOM, time.time(), 600.0)

            await adapter.callbacks.on_context_reset(key, "clear", [])

            assert not adapter.presence.is_present(ROOM, time.time(), 600.0)
            assert not received.exists()

        play(tmp_path, scenario)

    def test_a_compaction_keeps_what_the_process_holds(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            adapter = stage.adapter
            await stage.receive(message_event("在吗", at_bot=True))
            key = stage.submitted["conversation_key"]
            received = attachment_dir(tmp_path, key)
            received.mkdir(parents=True)
            adapter.presence.bot_spoke(ROOM, time.time())

            await adapter.callbacks.on_context_reset(key, "compact", [])

            assert adapter.presence.is_present(ROOM, time.time(), 600.0) and received.exists()

        play(tmp_path, scenario)

    def test_a_key_it_never_saw_removes_nothing(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            kept = attachment_dir(tmp_path, "feishu_private:" + "0" * 24)
            kept.mkdir(parents=True)

            await stage.adapter.callbacks.on_context_reset("", "clear", [])
            await stage.adapter.callbacks.on_context_reset("feishu_private:" + "0" * 24, "clear", [])

            assert kept.exists()

        play(tmp_path, scenario)


class TestQuietGroups:
    def test_a_reply_that_is_only_a_file_waits_like_one_with_words(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("把文件发我", at_bot=True))
            target = dict(stage.trigger().platform_data["target"])
            stage.core.quiet = {"mode": "silent", "expires_at": time.time() + 600}
            report = tmp_path / "report.txt"
            report.write_text("内容", encoding="utf-8")
            sent_before = len(stage.platform.posted)

            with pytest.raises(QuietDeliveryDeferred):
                await stage.adapter.outbox.send_attachments(
                    target, [{"type": "file", "path": str(report), "name": "report.txt"}],
                    context=OutboundSendContext(idempotency_key="quiet-file", conversation_key=target["conversation_key"]),
                )

            assert len(stage.platform.posted) == sent_before

        play(tmp_path, scenario)


class TestPeopleCarriedOver:
    def test_someone_mentioned_last_turn_is_still_loaded_this_turn(self, tmp_path: Path) -> None:
        # 「@鲍勃 你认识他吗」之后问「他电话多少」，这一句里已经没有任何名字。
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            memory_subjects.record_interaction(tmp_path, alias(stage, BOB))

            await stage.receive(message_event("@_user_1 你认识他吗", at_bot=True, mentions=[mention(1, BOB, "鲍勃")]))
            await stage.receive(message_event("他电话多少", at_bot=True))

            assert stage.submitted["memory_hints"]["subjects"] == [alias(stage, ALICE), alias(stage, BOB)]

            await stage.receive(message_event("算了不问了", at_bot=True))

            assert stage.submitted["memory_hints"]["subjects"] == [alias(stage, ALICE)]

        play(tmp_path, scenario)

    def test_clearing_the_conversation_forgets_who_was_mentioned(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("@_user_1 你认识他吗", at_bot=True, mentions=[mention(1, BOB, "鲍勃")]))

            await stage.adapter.callbacks.on_context_reset(stage.submitted["conversation_key"], "clear", [])
            await stage.receive(message_event("他电话多少", at_bot=True))

            assert stage.submitted["memory_hints"]["subjects"] == [alias(stage, ALICE)]

        play(tmp_path, scenario)
