"""飞书上的排队和打断：上一条没答完时把新的一条接进去，或者排着等它答完。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _path in (str(_ROOT), str(_ROOT / "tests")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from _feishu_harness import (  # noqa: E402
    ALICE,
    BOB,
    Stage,
    configure,
    family,
    isolate,
    message_event,
    play,
    until,
)
from adapters.feishu.working_mark import WORKING_EMOJI  # noqa: E402
from clonoth_sdk.types import OUTBOUND_NO_REPLY, DeliveryContext  # noqa: E402

_PREEMPT = {"enable_preempt": True}
_QUEUE = {"enable_queue": True, "queue_workers": 1, "queue_interval": 0}
_QUEUE_WAITING = {**_QUEUE, "queue_wait_for_reply": True, "queue_reply_timeout": 30}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


async def submitted(stage: Stage, count: int) -> None:
    await until(lambda: len(stage.core.submissions) >= count)
    assert len(stage.core.submissions) == count


class TestPreempt:
    def test_a_second_message_joins_the_task_that_is_still_running(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("帮我查明天的天气", private=True))
            stage.core.still_running(1)

            await stage.receive(message_event("要北京的", private=True))

            assert len(stage.core.submissions) == 1
            [joined] = stage.core.preempted
            assert joined["task_id"] == "task-1" and "要北京的" in joined["message"]
            assert joined["output_guide"] and "subjects" in joined["memory_hints"]

        play(tmp_path, scenario, **_PREEMPT)

    def test_the_answer_then_belongs_to_the_newer_message(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("帮我查明天的天气", at_bot=True, message_id="om_first"))
            stage.core.still_running(1)

            await stage.receive(message_event("要北京的", at_bot=True, message_id="om_second"))
            await stage.answer("北京明天晴", inbound_seq=1)

            assert stage.platform.posted[-1].reply_to == "om_second"
            # 「在处理」跟着挪到了新的那条上，答完一起撤掉。
            assert (("om_first", WORKING_EMOJI) not in stage.platform.reactions)
            assert (("om_second", WORKING_EMOJI) not in stage.platform.reactions)

        play(tmp_path, scenario, **_PREEMPT)

    def test_while_it_runs_the_working_mark_sits_on_the_newer_message(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("帮我查明天的天气", private=True, message_id="om_first"))
            stage.core.still_running(1)

            await stage.receive(message_event("要北京的", private=True, message_id="om_second"))

            assert stage.platform.reactions == [("om_second", WORKING_EMOJI)]

        play(tmp_path, scenario, **_PREEMPT)

    def test_in_a_group_nobody_cuts_into_someone_elses_task(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("帮我查明天的天气", sender=ALICE, at_bot=True))
            stage.core.still_running(1)

            await stage.receive(message_event("顺便查下股价", sender=BOB, at_bot=True))

            assert stage.core.preempted == [] and len(stage.core.submissions) == 2

        play(tmp_path, scenario, **_PREEMPT)

    def test_a_task_that_will_not_take_it_leaves_the_message_to_start_its_own(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("帮我查明天的天气", private=True))
            stage.core.still_running(1)
            stage.core.preempt_accepted = False

            await stage.receive(message_event("要北京的", private=True))

            assert len(stage.core.preempted) == 1 and len(stage.core.submissions) == 2

        play(tmp_path, scenario, **_PREEMPT)

    def test_it_is_off_unless_switched_on(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("帮我查明天的天气", private=True))
            stage.core.still_running(1)

            await stage.receive(message_event("要北京的", private=True))

            assert stage.core.preempted == [] and len(stage.core.submissions) == 2

        play(tmp_path, scenario)

    def test_a_request_does_not_ride_on_an_interjection_that_may_stay_silent(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("今天真顺", sender=ALICE))
            assert stage.submitted["route_hints"]["delivery_purpose"] == "ambient"
            stage.core.still_running(1)

            await stage.receive(message_event("几点开会", sender=ALICE, at_bot=True))

            assert stage.core.preempted == [] and len(stage.core.submissions) == 2

        play(tmp_path, scenario, llm_intent_enabled=True, cooldown_group_sec=0, cooldown_user_sec=0, **_PREEMPT)


class TestQueue:
    def test_a_queued_message_is_handed_over_by_a_worker(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            assert await stage.adapter.reconcile_queue() is True

            await stage.receive(message_event("在吗", private=True))

            await submitted(stage, 1)
            assert stage.adapter.live_payload()["runtime"]["queue_workers_running"] == 1

        play(tmp_path, scenario, **_QUEUE)

    def test_the_next_one_waits_for_the_reply_to_the_one_before(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.adapter.reconcile_queue()
            await stage.receive(message_event("帮我查明天的天气", sender=ALICE, at_bot=True))
            await submitted(stage, 1)

            await stage.receive(message_event("顺便查下股价", sender=BOB, at_bot=True))
            assert len(stage.core.submissions) == 1

            await stage.answer("明天晴", inbound_seq=1)

            await submitted(stage, 2)

        play(tmp_path, scenario, **_QUEUE_WAITING)

    def test_what_the_same_person_adds_while_waiting_becomes_one_request(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.reconcile_queue()
            await stage.receive(message_event("帮我查明天的天气", private=True))
            await submitted(stage, 1)

            await stage.receive(message_event("再查下后天的", private=True))
            await stage.receive(message_event("要北京的", private=True))
            await stage.answer("明天晴", inbound_seq=1)

            await submitted(stage, 2)
            assert "再查下后天的" in stage.submitted["text"] and "要北京的" in stage.submitted["text"]

        play(tmp_path, scenario, **_QUEUE_WAITING)

    def test_choosing_to_say_nothing_also_lets_the_next_one_through(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.adapter.reconcile_queue()
            await stage.receive(message_event("帮我查明天的天气", sender=ALICE, at_bot=True))
            await submitted(stage, 1)
            await stage.receive(message_event("顺便查下股价", sender=BOB, at_bot=True))

            await stage.answer("", inbound_seq=1, action_type=OUTBOUND_NO_REPLY)

            await submitted(stage, 2)

        play(tmp_path, scenario, **_QUEUE_WAITING)

    def test_a_final_reply_that_arrives_without_its_trigger_lets_the_next_one_through(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.adapter.reconcile_queue()
            await stage.receive(message_event("帮我查明天的天气", sender=ALICE, at_bot=True))
            await submitted(stage, 1)
            conversation_key = stage.submitted["conversation_key"]
            await stage.receive(message_event("顺便查下股价", sender=BOB, at_bot=True))

            await stage.adapter.callbacks.send_to_channel(
                conversation_key, "还在查", [], is_final=False,
                delivery_context=DeliveryContext(event_id="mid", idempotency_key="mid", source_inbound_seq=1),
            )
            assert len(stage.core.submissions) == 1
            await stage.adapter.callbacks.send_to_channel(
                conversation_key, "明天晴", [], is_final=True,
                delivery_context=DeliveryContext(event_id="end", idempotency_key="end", source_inbound_seq=1),
            )

            await submitted(stage, 2)

        play(tmp_path, scenario, **_QUEUE_WAITING)

    def test_clearing_the_context_drops_what_was_still_waiting(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.adapter.reconcile_queue()
            await stage.receive(message_event("帮我查明天的天气", sender=ALICE, at_bot=True))
            await submitted(stage, 1)
            conversation_key = stage.submitted["conversation_key"]
            await stage.receive(message_event("顺便查下股价", sender=BOB, at_bot=True))

            await stage.adapter.callbacks.on_context_reset(conversation_key, "clear", [stage.trigger(1)])
            await stage.adapter.drained()

            assert len(stage.adapter.queue) == 0 and len(stage.core.submissions) == 1

        play(tmp_path, scenario, **_QUEUE_WAITING)

    def test_switching_the_queue_off_sends_the_workers_home(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.adapter.reconcile_queue()
            configure(stage.adapter, enable_queue=False)

            assert await stage.adapter.reconcile_queue() is True
            await until(lambda: stage.adapter.live_payload()["runtime"]["queue_workers_running"] == 0)
            await stage.receive(message_event("在吗", private=True))

            assert len(stage.core.submissions) == 1

        play(tmp_path, scenario, **_QUEUE)

    def test_without_the_switch_nothing_is_queued(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            assert await stage.adapter.reconcile_queue() is False

            await stage.receive(message_event("在吗", private=True))

            assert len(stage.core.submissions) == 1 and len(stage.adapter.queue) == 0

        play(tmp_path, scenario)
