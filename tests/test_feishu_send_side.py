"""飞书发送这一侧和别的渠道一样该有的几样：投递回执、没有触发可依时的引用、搜索进度提示、一条消息只贴一个表态。"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(_ROOT), str(_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from _feishu_harness import (  # noqa: E402
    ALICE,
    ROOM,
    Stage,
    family,
    isolate,
    message_event,
    play,
)
from adapters._shared import progress_notice  # noqa: E402
from adapters._shared.feature_gateway import QuietDeliveryDeferred  # noqa: E402
from adapters._shared.send_guard import SendError  # noqa: E402
from adapters.feishu.api import ApiError, HttpFailed  # noqa: E402
from clonoth_sdk.types import DeliveryContext  # noqa: E402
from platforms.builtin import FEISHU  # noqa: E402
from platforms.receipts import DESTINATION_GROUP, DESTINATION_PRIVATE, destination_scope  # noqa: E402

_SEARCHING = "[feishu.orchestrator] 执行 1 个工具：web_search"
_RUNNING_A_COMMAND = "[feishu.orchestrator] 执行 1 个工具：execute_command"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


def statuses(stage: Stage) -> list[str]:
    return [receipt["status"] for _, receipt in stage.core.deliveries]


def progress(*records: str) -> Any:
    return SimpleNamespace(progress_records=list(records))


class TestDeliveryReceipts:
    def test_a_reply_is_reported_to_the_task_that_wrote_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True))

            await stage.answer("在的", task_id="task-1")

            assert [task for task, _ in stage.core.deliveries] == ["task-1", "task-1"]
            assert statuses(stage) == ["pending", "sent"]
            receipt = stage.core.deliveries[-1][1]
            assert (receipt["kind"], receipt["destination"]) == ("message", DESTINATION_PRIVATE)
            # 核心拿发起人的私聊算同一个摘要，对得上才认「发回给了发起人」。
            assert receipt["destination_scope"] == destination_scope(FEISHU.id, DESTINATION_PRIVATE, ALICE)

        play(tmp_path, scenario)

    def test_a_group_reply_names_the_group(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("在吗", at_bot=True))

            await stage.answer("在的", task_id="task-1")

            receipt = stage.core.deliveries[-1][1]
            assert receipt["destination"] == DESTINATION_GROUP
            assert receipt["destination_scope"] == destination_scope(FEISHU.id, DESTINATION_GROUP, ROOM)

        play(tmp_path, scenario)

    def test_nothing_is_reported_for_a_send_no_task_asked_for(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("/我是谁", private=True))

            assert stage.platform.posted and stage.core.deliveries == []

        play(tmp_path, scenario)

    def test_a_message_the_platform_refused_is_reported_as_failed(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True))
            stage.platform.faults.append(ApiError(230001, "invalid request"))

            with pytest.raises(SendError):
                await stage.answer("在的", task_id="task-1")

            assert statuses(stage) == ["pending", "failed"]

        play(tmp_path, scenario)

    def test_a_send_nobody_can_vouch_for_is_reported_as_unknown(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True))
            stage.platform.faults.append(RuntimeError("boom"))

            with pytest.raises(SendError):
                await stage.answer("在的", task_id="task-1")

            assert statuses(stage) == ["pending", "unknown"]

        play(tmp_path, scenario)

    def test_a_replayed_reply_is_one_logical_delivery(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True))
            trigger = stage.trigger()

            for _ in range(2):
                await stage.adapter.callbacks.send_reply(trigger, "在的", [], delivery_context=DeliveryContext(
                    event_id="reply-1", idempotency_key="reply-1", task_id="task-1",
                    source_inbound_seq=trigger.inbound_seq, conversation_key=trigger.conversation_key,
                ))

            assert len(stage.platform.posted) == 1
            assert statuses(stage) == ["pending", "sent", "sent"]
            assert len({receipt["receipt_id"] for _, receipt in stage.core.deliveries}) == 1

        play(tmp_path, scenario)

    def test_a_delivered_file_counts_as_a_file(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("报告呢", private=True))
            report = stage.adapter.settings.workspace / "data" / "report.txt"
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text("都在这了", encoding="utf-8")

            await stage.answer("", attachments=[{"path": "data/report.txt", "name": "report.txt"}], task_id="task-1")

            assert [receipt["kind"] for _, receipt in stage.core.deliveries] == ["file", "file"]
            assert statuses(stage) == ["pending", "sent"]

        play(tmp_path, scenario)

    def test_a_receipt_the_core_did_not_take_does_not_send_the_reply_twice(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True))

            async def offline(task_id: str, receipt: Any) -> None:
                raise RuntimeError("offline")

            stage.core.report_task_delivery = offline  # type: ignore[method-assign]

            await stage.answer("在的", task_id="task-1")

            assert [posted.markdown for posted in stage.platform.posted] == ["在的"]

        play(tmp_path, scenario)


class TestQuotingWithoutATrigger:
    def test_the_core_is_told_which_message_a_reply_belongs_to(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True, message_id="om_ask"))

            assert stage.submitted["route_hints"]["reply_message_id"] == "om_ask"

        play(tmp_path, scenario)

    def test_output_that_arrives_with_no_trigger_quotes_what_the_core_names(self, tmp_path: Path) -> None:
        # 重启之后、子任务的产出：触发已经不在了，目标是按会话键还原的。
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("查一下", at_bot=True, message_id="om_ask"))
            conversation_key = stage.submitted["conversation_key"]

            await stage.adapter.callbacks.send_to_channel(conversation_key, "查到了", [], delivery_context=DeliveryContext(
                event_id="late-1", idempotency_key="late-1", conversation_key=conversation_key,
                reply_message_id="om_ask",
            ))

            assert stage.platform.posted[-1].reply_to == "om_ask"

        play(tmp_path, scenario)

    def test_it_stays_unquoted_when_quoting_is_switched_off(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("查一下", at_bot=True, message_id="om_ask"))
            conversation_key = stage.submitted["conversation_key"]

            await stage.adapter.callbacks.send_to_channel(conversation_key, "查到了", [], delivery_context=DeliveryContext(
                event_id="late-1", idempotency_key="late-1", conversation_key=conversation_key,
                reply_message_id="om_ask",
            ))

            assert stage.platform.posted[-1].reply_to == ""

        play(tmp_path, scenario, reply_to_trigger=False)

    def test_a_reply_that_still_has_its_trigger_keeps_its_own_choice(self, tmp_path: Path) -> None:
        # 私聊的回复不引用；核心带回来的那条不能把这个决定盖掉。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("在吗", private=True, message_id="om_ask"))

            await stage.answer("在的", reply_message_id="om_ask")

            assert stage.platform.posted[-1].reply_to == ""

        play(tmp_path, scenario)


class TestSearchProgress:
    def test_a_search_is_announced_once(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天金价多少", private=True))
            trigger = stage.trigger()

            for _ in range(3):
                await stage.adapter.callbacks.update_progress(trigger, progress(_SEARCHING))

            assert [posted.markdown for posted in stage.platform.posted] == [progress_notice.FIRST_NOTICE]

        play(tmp_path, scenario)

    def test_a_long_search_gets_one_more_note(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        now = {"at": time.time()}
        monkeypatch.setattr(progress_notice.time, "time", lambda: now["at"])

        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天金价多少", private=True))
            trigger = stage.trigger()

            await stage.adapter.callbacks.update_progress(trigger, progress(_SEARCHING))
            for _ in range(3):
                now["at"] += 25.0
                await stage.adapter.callbacks.update_progress(trigger, progress(_SEARCHING))

            said = [posted.markdown for posted in stage.platform.posted]
            assert len(said) == 2 and "已等 25 秒" in said[1]

        play(tmp_path, scenario)

    def test_only_what_is_running_now_counts(self, tmp_path: Path) -> None:
        # 搜完之后那条记录还留着，后面跑的是别的。
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天金价多少", private=True))

            await stage.adapter.callbacks.update_progress(stage.trigger(), progress(_SEARCHING, _RUNNING_A_COMMAND))

            assert stage.platform.posted == []

        play(tmp_path, scenario)

    def test_it_goes_quiet_once_the_answer_is_on_its_way(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天金价多少", private=True))
            trigger = stage.trigger()

            await stage.answer("六百多")
            await stage.adapter.callbacks.update_progress(trigger, progress(_SEARCHING))

            assert [posted.markdown for posted in stage.platform.posted] == ["六百多"]

        play(tmp_path, scenario)

    def test_an_interjection_nobody_asked_for_is_not_announced(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("今天金价多少"))
            assert len(stage.core.submissions) == 1

            await stage.adapter.callbacks.update_progress(stage.trigger(), progress(_SEARCHING))

            assert stage.platform.posted == []

        play(tmp_path, scenario, llm_intent_enabled=True)

    def test_a_note_that_cannot_be_sent_is_not_an_error(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天金价多少", private=True))
            stage.platform.faults.append(ApiError(230001, "invalid request"))

            await stage.adapter.callbacks.update_progress(stage.trigger(), progress(_SEARCHING))

            assert stage.platform.posted == []

        play(tmp_path, scenario)


class TestOneReactionPerMessage:
    def test_an_interim_reply_and_the_final_one_share_a_single_reaction(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("谢谢", private=True, message_id="om_thanks"))
            trigger = stage.trigger()

            await stage.adapter.callbacks.send_intermediate_reply(trigger, "[REACT:HEART]稍等", delivery_context=DeliveryContext(
                event_id="interim-1", idempotency_key="interim-1", conversation_key=trigger.conversation_key,
            ))
            await stage.answer("[REACT:THUMBSUP]不客气")

            assert stage.platform.reactions == [("om_thanks", "HEART")]

        play(tmp_path, scenario)

    def test_a_reaction_that_did_not_land_can_be_tried_again(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("谢谢", private=True, message_id="om_thanks"))
            trigger = stage.trigger()
            stage.platform.reaction_faults.append(HttpFailed("timed out", sent=False))

            await stage.adapter.callbacks.send_intermediate_reply(trigger, "[REACT:HEART]稍等", delivery_context=DeliveryContext(
                event_id="interim-1", idempotency_key="interim-1", conversation_key=trigger.conversation_key,
            ))
            await stage.answer("[REACT:THUMBSUP]不客气")

            assert stage.platform.reactions == [("om_thanks", "THUMBSUP")]

        play(tmp_path, scenario)

    def test_a_reaction_waits_out_a_silenced_group_like_any_reply(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("谢谢", at_bot=True, message_id="om_thanks"))
            stage.core.quiet = {"mode": "silent", "expires_at": time.time() + 600}

            with pytest.raises(QuietDeliveryDeferred):
                await stage.answer("[REACT:HEART]")

            assert stage.platform.reactions == []

        play(tmp_path, scenario)

    def test_the_outbox_says_whether_the_reaction_landed(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            outbox = stage.adapter.outbox

            assert await outbox.react("om_any", ["HEART"]) is True
            assert await outbox.react("om_any", ["HEART"]) is False
            assert await outbox.react("om_other", ["NOT_A_REAL_ONE"]) is False

        play(tmp_path, scenario)
