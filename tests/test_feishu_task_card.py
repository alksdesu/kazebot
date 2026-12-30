"""飞书的长任务卡片：模型列了步骤就发一张卡片，步骤、工具和用时原地更新，答案也写在上面；卡内能停。平台和核心都是假的。"""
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

from _feishu_harness import (  # noqa: E402
    ALICE,
    BOB,
    Posted,
    Stage,
    card_action,
    family,
    isolate,
    message_event,
    play,
    staged,
    until,
    window,
)
from adapters._shared import inbound_text  # noqa: E402
from adapters.feishu import cardkit, task_view  # noqa: E402
from adapters.feishu.api import ApiError, HttpFailed  # noqa: E402
from adapters.feishu.task_card import TaskCard  # noqa: E402
from clonoth_sdk.task_activity import (  # noqa: E402
    STEP_DONE,
    STEP_PENDING,
    STEP_RUNNING,
    NodeStarted,
    StepsChanged,
    TaskStep,
    ToolFinished,
    ToolStarted,
)

ENTRY = "feishu.orchestrator"
CODER = "bootstrap.coder"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
QUIET: dict[str, Any] = {"enable_working_mark": False}
STREAMING: dict[str, Any] = {**QUIET, "enable_reply_streaming": True}
_JOURNAL = "/v1/materials/journal/messages"
_DONE, _RUNNING, _PENDING = "succeed_filled", "loading_outlined", "ellipse_outlined"


@pytest.fixture(autouse=True)
def _own_files_only(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


def plan(*statuses: str, node: str = ENTRY, task: str = "root", names: tuple[str, ...] = ()) -> StepsChanged:
    listed = tuple(
        TaskStep(names[index] if names else f"第 {index + 1} 步", status) for index, status in enumerate(statuses)
    )
    return StepsChanged(task, node, node == ENTRY, steps=listed)


def started(call: str, tool: str, *, node: str = ENTRY, **arguments: Any) -> ToolStarted:
    return ToolStarted("root", node, node == ENTRY, call_id=call, tool_name=tool, arguments=arguments)


def finished(call: str, tool: str, status: str = "success", *, elapsed_ms: float = 2000) -> ToolFinished:
    return ToolFinished("root", ENTRY, True, call_id=call, tool_name=tool, status=status, elapsed_ms=elapsed_ms)


def cards(stage: Stage) -> list[Posted]:
    return [posted for posted in stage.platform.posted if posted.msg_type == "interactive"]


def messages(stage: Stage) -> list[str]:
    return [posted.markdown for posted in stage.platform.standing if posted.msg_type == "post"]


def card(stage: Stage) -> dict[str, Any]:
    """最近发出去的那张卡片现在的样子。"""
    return stage.platform.cards[cards(stage)[-1].card_id]


def body(stage: Stage) -> list[dict[str, Any]]:
    return card(stage)["body"]["elements"]


def flat(stage: Stage) -> str:
    return json.dumps(card(stage), ensure_ascii=False)


def tags(stage: Stage) -> list[str]:
    return [tag["text"]["content"] for tag in card(stage)["header"]["text_tag_list"]]


def panels(stage: Stage, title: str) -> list[dict[str, Any]]:
    return [
        element for element in body(stage)
        if element["tag"] == "collapsible_panel" and element["header"]["title"]["content"].startswith(f"**{title}**")
    ]


def step_lines(stage: Stage, title: str = "步骤") -> list[tuple[str, str]]:
    [panel] = panels(stage, title)
    return [(line["icon"]["token"], line["content"]) for line in panel["elements"] if "icon" in line]


def process(stage: Stage) -> list[str]:
    [panel] = panels(stage, "过程")
    return panel["elements"][0]["content"].split("\n")


def element(stage: Stage, element_id: str) -> dict[str, Any] | None:
    return next((item for item in body(stage) if item.get("element_id") == element_id), None)


def status(stage: Stage) -> str:
    line = element(stage, task_view.STATUS_ELEMENT)
    return line["content"] if line is not None else ""


def answer(stage: Stage) -> str:
    written = element(stage, cardkit.ANSWER_ELEMENT)
    return written["content"] if written is not None else ""


def stop_button(stage: Stage) -> dict[str, Any] | None:
    for item in body(stage):
        for column in item.get("columns", ()):
            for inner in column["elements"]:
                if inner["tag"] == "button":
                    return inner
    return None


def footer(stage: Stage) -> str:
    return body(stage)[-1].get("content", "")


async def does(stage: Stage, *activities: Any, shows: Any = None) -> None:
    """核心报来几个动静，等卡片跟上。shows 是卡片跟上了的判断，不给就只等发出去。"""
    for activity in activities:
        await stage.does(activity)
    await until(shows or (lambda: bool(cards(stage))))


class TestAppearing:
    def test_tools_alone_do_not_earn_a_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天几度", private=True))

            await stage.does(started("c1", "web_search", query="天气"))
            await stage.does(finished("c1", "web_search"))
            await stage.answer("二十度")

            assert cards(stage) == [] and messages(stage) == ["二十度"]

        play(tmp_path, scenario, **QUIET)

    def test_listing_steps_posts_the_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("帮我查一下卡片的资料", private=True))

            await does(stage, plan(STEP_RUNNING, STEP_PENDING))

            header = card(stage)["header"]
            assert header["title"]["content"] == "帮我查一下卡片的资料" and header["template"] == "blue"
            assert header["subtitle"]["content"] == "第 1 步" and tags(stage) == ["0/2", "进行中"]
            assert step_lines(stage) == [(_RUNNING, "**第 1 步**"), (_PENDING, "第 2 步")]
            assert status(stage).startswith("正在思考")
            assert card(stage)["config"]["summary"] == {"content": "进行中 0/2 · 第 1 步"}
            assert not card(stage)["config"]["streaming_mode"]
            button = stop_button(stage)
            assert button is not None and button["behaviors"][0]["value"] == {"action": cardkit.ACTION_TASK_STOP, "turn": 1}

        play(tmp_path, scenario, **QUIET)

    def test_nothing_is_posted_while_the_switch_is_off(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))

            await stage.does(plan(STEP_RUNNING))
            await stage.answer("查到了")

            assert cards(stage) == [] and messages(stage) == ["查到了"]

        play(tmp_path, scenario, enable_task_card=False, **QUIET)

    def test_talk_the_bot_joins_uninvited_gets_no_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("有人知道几点开会吗", sender=BOB))

            await stage.does(plan(STEP_RUNNING))
            await stage.answer("十点", purpose="ambient")

            assert cards(stage) == [] and messages(stage) == ["十点"]

        play(tmp_path, scenario, llm_intent_enabled=True, **QUIET)

    def test_in_a_group_the_card_quotes_the_message_that_called_the_bot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("整理一下周报", at_bot=True, message_id="om_call"))

            await does(stage, plan(STEP_RUNNING))

            [sent] = cards(stage)
            assert sent.reply_to == "om_call" and card(stage)["header"]["title"]["content"] == "整理一下周报"

        play(tmp_path, scenario, **QUIET)

    def test_what_ran_before_the_steps_were_listed_is_on_the_card_too(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await stage.does(started("c1", "web_search", query="卡片"))
            await stage.does(finished("c1", "web_search"))

            await does(stage, plan(STEP_RUNNING))

            assert process(stage) == ["<font color='green'>✓</font> 联网搜索：卡片 · 2 秒"]

        play(tmp_path, scenario, **QUIET)

    def test_a_delegates_own_list_sits_under_its_name(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("改个 bug", private=True))
            await stage.does(NodeStarted("child", CODER, False, node_name="编程助手", model="model-b"))

            await does(
                stage, plan(STEP_RUNNING), plan(STEP_DONE, STEP_RUNNING, node=CODER, task="child"),
                shows=lambda: bool(cards(stage)) and bool(panels(stage, "编程助手")),
            )

            assert tags(stage) == ["0/1", "进行中"]
            assert step_lines(stage, "编程助手")[0][0] == _DONE
            assert panels(stage, "编程助手")[0]["header"]["title"]["content"] == "**编程助手** 1/2"

        play(tmp_path, scenario, **QUIET)

    def test_a_request_with_no_words_still_has_a_title(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("x", private=True))
            stage.trigger().platform_data["request"] = ""

            await does(stage, plan(STEP_RUNNING))

            assert card(stage)["header"]["title"]["content"] == task_view.UNTITLED

        play(tmp_path, scenario, **QUIET)


class TestFollowing:
    def test_progress_is_redrawn_on_the_same_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING, STEP_PENDING))

            await does(stage, plan(STEP_DONE, STEP_RUNNING), shows=lambda: tags(stage) == ["1/2", "进行中"])

            assert step_lines(stage) == [(_DONE, "<font color='grey'>~~第 1 步~~</font>"), (_RUNNING, "**第 2 步**")]
            assert card(stage)["header"]["subtitle"]["content"] == "第 2 步"
            assert len(stage.platform.posted) == 1

        play(tmp_path, scenario, **QUIET)

    def test_a_running_tool_is_named_and_then_filed_under_the_process(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))

            await does(
                stage, started("c1", "read_web", url="https://example.com/doc"),
                shows=lambda: status(stage).startswith("正在读网页"),
            )
            assert "example" in status(stage) and process(stage)[0].startswith("<font color='blue'>…</font> 读网页")

            await does(stage, finished("c1", "read_web", "error"), shows=lambda: status(stage).startswith("正在思考"))
            [line] = process(stage)
            assert line.startswith("<font color='red'>✗</font> 读网页") and line.endswith("没成")
            assert panels(stage, "过程")[0]["header"]["title"]["content"] == "**过程** 1 次调用，1 次没成"

        play(tmp_path, scenario, **QUIET)

    def test_the_seconds_keep_counting_between_changes(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(TaskCard, "_tick_sec", 0.01)

        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))

            await until(lambda: any(
                call["path"].endswith(f"/elements/{task_view.STATUS_ELEMENT}") for call in stage.platform.calls
            ))

            assert status(stage).startswith("正在思考 · 已用时")

        play(tmp_path, scenario, **QUIET)

    @pytest.mark.parametrize("tool, arguments", [
        ("execute_command", {"command": "curl -H 'Authorization: Bearer sk-secret' https://example.com"}),
        ("manage_secret", {"name": "API_KEY", "value": "sk-secret"}),
        ("write_file", {"path": "data/sk-secret.txt", "content": "sk-secret"}),
    ])
    def test_commands_paths_and_secrets_stay_off_the_card(
        self, tmp_path: Path, tool: str, arguments: dict[str, Any],
    ) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("部署一下", private=True))
            await does(stage, plan(STEP_RUNNING))

            await does(stage, started("c1", tool, **arguments), shows=lambda: bool(panels(stage, "过程")))

            assert "sk-secret" not in flat(stage) and "curl" not in flat(stage)

        play(tmp_path, scenario, **QUIET)

    def test_what_the_model_wrote_in_a_step_is_shown_as_it_is_not_obeyed(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("通知大家", at_bot=True))

            await does(stage, plan(STEP_RUNNING, names=("叫 <at id=all></at> 看 **这里**",)))

            [(_, line)] = step_lines(stage)
            assert "<at" not in line and "&#60;at id=all&#62;" in line and "&#42;&#42;这里" in line

        play(tmp_path, scenario, **QUIET)

    def test_a_redraw_the_platform_dropped_is_made_up_for(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(TaskCard, "_tick_sec", 0.01)

        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING, STEP_PENDING))
            stage.platform.card_faults.append(HttpFailed("timed out", sent=False))

            await does(stage, plan(STEP_DONE, STEP_RUNNING), shows=lambda: tags(stage) == ["1/2", "进行中"])

        play(tmp_path, scenario, **QUIET)

    def test_a_platform_that_keeps_refusing_is_left_alone_and_the_reply_still_arrives(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(TaskCard, "_tick_sec", 0.01)

        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))
            stage.platform.card_faults.extend(ApiError(99991400, "too many requests") for _ in range(40))

            await stage.does(plan(STEP_DONE))
            await until(lambda: len(stage.platform.card_faults) == 35)
            await asyncio.sleep(0.05)
            assert len(stage.platform.card_faults) == 35
            stage.platform.card_faults.clear()

            await stage.answer("查到了")

            assert answer(stage) == "查到了" and tags(stage) == ["1/1", "已完成"]

        play(tmp_path, scenario, **QUIET)

    def test_a_card_that_cannot_be_sent_leaves_the_reply_to_ordinary_messages(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            stage.platform.faults.extend(ApiError(230013, "Bot has NO availability to this user") for _ in range(8))

            await stage.does(plan(STEP_RUNNING))
            await until(lambda: len(stage.platform.faults) < 8)
            stage.platform.faults.clear()
            await stage.answer("查到了")

            assert cards(stage) == [] and messages(stage) == ["查到了"]

        play(tmp_path, scenario, **QUIET)


    def test_the_seconds_tick_slower_once_minutes_are_what_shows(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))
            live = await stage.adapter.drafts.close(stage.trigger())
            assert isinstance(live, TaskCard) and live._tick_sec == 1.0

            live.board.started_at -= 61

            assert live._tick_sec == 5.0

        play(tmp_path, scenario, **QUIET)


class TestAnswer:
    def test_the_answer_is_typed_onto_the_same_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_DONE))

            await stage.writes("查")
            await until(lambda: answer(stage) == "查")
            assert card(stage)["config"]["streaming_mode"] and status(stage).startswith("正在写回答")
            await stage.writes("查到")
            await until(lambda: answer(stage) == "查到")
            assert stage.platform.card_writes[cards(stage)[0].card_id] == ["查到"]

            await stage.answer("查到了")

            assert answer(stage) == "查到了" and not card(stage)["config"]["streaming_mode"]
            assert card(stage)["config"]["summary"] == {"content": "查到了"}
            assert card(stage)["header"]["template"] == "green" and tags(stage) == ["1/1", "已完成"]
            assert stop_button(stage) is None and status(stage) == "" and footer(stage).startswith("<font color='grey'>用时")
            assert len(stage.platform.posted) == 1 and stage.platform.recalled == []

        play(tmp_path, scenario, **STREAMING)

    def test_with_typing_off_the_answer_lands_in_one_go(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_DONE))

            await stage.writes("查")
            await asyncio.sleep(0.02)
            assert answer(stage) == ""
            await stage.answer("查到了")

            assert answer(stage) == "查到了" and messages(stage) == []

        play(tmp_path, scenario, **QUIET)

    def test_finished_steps_fold_away_under_the_answer(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_DONE, STEP_RUNNING))
            assert panels(stage, "步骤")[0]["expanded"]

            await stage.answer("查到了")

            assert not panels(stage, "步骤")[0]["expanded"]
            # 没标完成的那一步没人接着做了，不能还转着圈。
            assert step_lines(stage)[1] == (_PENDING, "第 2 步") and tags(stage) == ["1/2", "已完成"]

        play(tmp_path, scenario, **QUIET)

    def test_the_finished_card_is_the_reply_on_record(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("你觉得呢", at_bot=True))
            await does(stage, plan(STEP_DONE))

            await stage.answer("吃面")
            await stage.receive(message_event("为什么", sender=BOB, parent_id=cards(stage)[0].message_id))

            [sent] = cards(stage)
            assert stage.adapter.outbox.history_text("吃面") in window(stage)
            journal = [request["body"] for request in stage.core.requests_to(_JOURNAL) if request["body"]["direction"] == "outbound"]
            assert [(entry["message_id"], entry["text"]) for entry in journal] == [(sent.message_id, "吃面")]
            assert f"{inbound_text.QUOTE_HEADING}\n{inbound_text.BOT_NAME}: 吃面" in stage.submitted["text"]

        play(tmp_path, scenario, **QUIET)

    def test_a_reply_too_long_for_the_card_spills_into_messages(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            long = "字" * 3900
            await stage.receive(message_event("写长一点", private=True))
            await does(stage, plan(STEP_DONE))

            await stage.answer(f"甲{long}[SPLIT]乙{long}[SPLIT]丙{long}")

            assert answer(stage) == f"甲{long}\n\n乙{long}" and messages(stage) == [f"丙{long}"]
            assert cardkit.card_size(card(stage)) <= cardkit.CARD_LIMIT_BYTES

        play(tmp_path, scenario, **QUIET)

    def test_a_reply_that_does_not_fit_at_all_goes_out_whole_and_the_card_keeps_the_story(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("写长一点", private=True))
            await does(stage, plan(STEP_DONE))

            # 一条就顶到了消息的字节上限，卡片上还有标题和步骤，放不下它。
            await stage.answer("字" * 9990)

            assert answer(stage) == "" and tags(stage) == ["1/1", "已完成"] and stage.platform.recalled == []
            assert len(messages(stage)) == 1 and messages(stage)[0].startswith("字" * 9000)

        play(tmp_path, scenario, message_limit=40000, **QUIET)

    def test_a_reply_that_is_only_a_file_still_closes_the_card_as_done(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            report = tmp_path / "data" / "out" / "report.png"
            report.parent.mkdir(parents=True)
            report.write_bytes(PNG)
            await stage.receive(message_event("出个图", private=True))
            await does(stage, plan(STEP_DONE))

            await stage.answer("", attachments=[{"path": "data/out/report.png"}])

            assert tags(stage) == ["1/1", "已完成"] and stop_button(stage) is None
            assert [sent.msg_type for sent in stage.platform.posted] == ["interactive", "image"]
            assert stage.platform.recalled == []

        play(tmp_path, scenario, **QUIET)

    def test_a_picture_in_the_answer_sits_on_the_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            chart = tmp_path / "data" / "out" / "chart.png"
            chart.parent.mkdir(parents=True)
            chart.write_bytes(PNG)
            await stage.receive(message_event("画个图", private=True))
            await does(stage, plan(STEP_DONE))

            await stage.answer("画好了", attachments=[{"path": "data/out/chart.png"}])

            assert answer(stage) == "画好了" and tags(stage) == ["1/1", "已完成"]
            [key] = stage.platform.uploads
            assert body(stage)[-2]["content"] == f"![图片]({key})"
            assert len(stage.platform.posted) == 1

        play(tmp_path, scenario, **QUIET)

    def test_a_chart_in_the_answer_is_drawn_on_the_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("画个图", private=True))
            await does(stage, plan(STEP_DONE))
            chart = '{"type": "line", "title": "走势", "labels": ["一月", "二月"], "series": [{"values": [1, 2]}]}'

            await stage.answer(f"看图：\n```chart\n{chart}\n```\n就这样")

            kinds = [item["tag"] for item in body(stage)]
            assert kinds[kinds.index("hr") + 1:-1] == ["markdown", "chart", "markdown"]
            assert card(stage)["config"]["summary"] == {"content": "看图： [图表：走势] 就这样"}

        play(tmp_path, scenario, **QUIET)


class TestEnding:
    def test_a_cancelled_turn_leaves_the_card_marked_stopped(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_DONE, STEP_RUNNING), started("c1", "web_search", query="卡片"))

            await stage.adapter.callbacks.edit_status_message(stage.trigger(), "⚠️ 任务已取消。")

            assert card(stage)["header"]["template"] == "grey" and tags(stage) == ["1/2", "已停止"]
            assert process(stage) == ["<font color='grey'>–</font> 联网搜索：卡片 · 没做完"]
            assert stop_button(stage) is None and status(stage) == ""
            assert stage.platform.recalled == [] and len(stage.platform.posted) == 1

        play(tmp_path, scenario, **QUIET)

    def test_a_turn_nobody_heard_back_from_is_marked_unattended(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))

            await stage.adapter.callbacks.delete_status_message(stage.trigger())

            assert tags(stage) == ["0/1", "不再跟进"]

        play(tmp_path, scenario, **QUIET)

    def test_shutting_down_closes_the_cards_still_open(self, tmp_path: Path) -> None:
        async def run() -> Stage:
            async with staged(tmp_path, **QUIET) as stage:
                await stage.receive(message_event("查资料", private=True))
                await does(stage, plan(STEP_RUNNING))
                return stage

        stage = asyncio.run(run())

        assert tags(stage) == ["0/1", "不再跟进"]

    def test_a_reply_that_comes_after_all_still_lands_on_the_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_DONE))
            trigger = stage.trigger()
            sealed = await stage.adapter.drafts.close(trigger)
            assert sealed is not None
            await sealed.withdraw()

            await stage.answer("查到了")

            assert answer(stage) == "查到了" and messages(stage) == []

        play(tmp_path, scenario, **QUIET)

    def test_activity_keeps_a_turn_with_a_card_from_timing_out(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("改个 bug", private=True))
            await does(stage, plan(STEP_RUNNING))
            trigger = stage.trigger()
            trigger.created_at = 0.0

            await stage.does(started("c1", "read_file", node=CODER))

            assert not trigger.is_stale()

        play(tmp_path, scenario, **QUIET)

    def test_a_turn_without_a_card_times_out_as_before(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("今天几度", private=True))
            trigger = stage.trigger()
            trigger.created_at = 0.0

            await stage.does(started("c1", "web_search", query="天气"))

            assert trigger.is_stale()

        play(tmp_path, scenario, **QUIET)


class TestStopping:
    @staticmethod
    def stop(operator: str, turn: int = 1) -> dict[str, Any]:
        return card_action(operator, {"action": cardkit.ACTION_TASK_STOP, "turn": turn})

    def test_the_one_who_asked_can_stop_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))
            stage.trigger().task_id = "task-1"

            reply = await stage.receive(self.stop(ALICE))

            assert reply == {"toast": {"type": cardkit.TOAST_SUCCESS, "content": "正在停止"}}
            assert stage.core.cancelled == ["task-1"]
            await until(lambda: tags(stage) == ["0/1", "正在停止"])
            button = stop_button(stage)
            assert button is not None and button["disabled"] and status(stage) == "正在停止"

        play(tmp_path, scenario, **QUIET)

    def test_a_turn_whose_task_is_not_known_yet_is_stopped_by_session(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))

            await stage.receive(self.stop(ALICE))

            assert stage.core.cancelled == [stage.trigger().session_id]

        play(tmp_path, scenario, **QUIET)

    def test_somebody_else_in_the_group_cannot(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("整理周报", at_bot=True))
            await does(stage, plan(STEP_RUNNING))

            reply = await stage.receive(self.stop(BOB))

            assert reply["toast"]["type"] == cardkit.TOAST_ERROR and stage.core.cancelled == []
            assert tags(stage) == ["0/1", "进行中"]

        play(tmp_path, scenario, **QUIET)

    def test_an_admin_can_stop_anyones(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("整理周报", at_bot=True))
            await does(stage, plan(STEP_RUNNING))

            reply = await stage.receive(self.stop(BOB))

            assert reply["toast"]["type"] == cardkit.TOAST_SUCCESS and len(stage.core.cancelled) == 1

        play(tmp_path, scenario, admin_users=[BOB], **QUIET)

    def test_a_second_press_does_not_ask_twice(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))
            await stage.receive(self.stop(ALICE))

            reply = await stage.receive(self.stop(ALICE))

            assert reply["toast"]["type"] == cardkit.TOAST_INFO and len(stage.core.cancelled) == 1

        play(tmp_path, scenario, **QUIET)

    def test_a_stop_the_core_turned_down_can_be_pressed_again(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))
            stage.core.cancel_accepted = False

            reply = await stage.receive(self.stop(ALICE))

            assert reply["toast"]["type"] == cardkit.TOAST_WARNING
            await until(lambda: tags(stage) == ["0/1", "进行中"])
            button = stop_button(stage)
            assert button is not None and not button.get("disabled")

        play(tmp_path, scenario, **QUIET)

    def test_a_press_on_a_card_already_over_says_so(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_DONE))
            await stage.answer("查到了")

            reply = await stage.receive(self.stop(ALICE))

            assert reply == {"toast": {"type": cardkit.TOAST_INFO, "content": "这个任务已经结束了"}}
            assert stage.core.cancelled == []

        play(tmp_path, scenario, **QUIET)

    def test_the_stopped_task_ends_the_card_when_the_core_confirms(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("查资料", private=True))
            await does(stage, plan(STEP_RUNNING))
            await stage.receive(self.stop(ALICE))

            await stage.adapter.callbacks.edit_status_message(stage.trigger(), "⚠️ 任务已取消。")

            assert tags(stage) == ["0/1", "已停止"] and stop_button(stage) is None

        play(tmp_path, scenario, **QUIET)


class TestRoom:
    def test_a_crowded_card_gives_up_its_detail_to_make_room_for_the_answer(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("大活", private=True))
            wordy = tuple("*" * 190 + str(index) for index in range(30))
            calls = [
                activity for index in range(40) for activity in (
                    started(f"c{index}", "read_web", url="https://example.com/" + "路" * 55 + str(index)),
                    finished(f"c{index}", "read_web"),
                )
            ]
            await does(
                stage, *calls, plan(*([STEP_PENDING] * 30), names=wordy),
                plan(*([STEP_PENDING] * 30), names=wordy, node=CODER, task="child"),
                shows=lambda: bool(cards(stage)) and bool(panels(stage, CODER)),
            )
            assert len(process(stage)) == 40 and len(step_lines(stage)) == 30
            # 几份步骤加起来只画得下四十行，委派出去的那份排在后面，画不下的记个数。
            assert len(step_lines(stage, CODER)) == 10
            assert panels(stage, CODER)[0]["elements"][-1]["content"] == "<font color='grey'>后面还有 20 步</font>"
            said = "字" * 3000

            await stage.answer(said)

            assert answer(stage) == said and messages(stage) == []
            assert process(stage) == ["<font color='grey'>明细太长，这里放不下</font>"]
            assert cardkit.card_size(card(stage)) <= cardkit.CARD_LIMIT_BYTES

        play(tmp_path, scenario, **QUIET)
