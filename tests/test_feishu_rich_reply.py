"""回复里的图表和多图：模型写的 chart 代码块画成图表，一条回复的几张图拼成一组。平台不收时退回原来的发法。"""
from __future__ import annotations

import json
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
    family,
    isolate,
    message_event,
    play,
    until,
)
from adapters._shared import inbound_text, output_guide, reply_charts  # noqa: E402
from adapters._shared.reply_charts import Chart, Series  # noqa: E402
from adapters._shared.send_guard import SendError  # noqa: E402
from adapters.feishu import cardkit, rich_reply  # noqa: E402
from adapters.feishu.api import ApiError, HttpFailed  # noqa: E402
from platforms.builtin import FEISHU  # noqa: E402

QUIET: dict[str, Any] = {"enable_working_mark": False}
STREAMING: dict[str, Any] = {**QUIET, "enable_reply_streaming": True}
_JOURNAL = "/v1/materials/journal/messages"
_CARD_REJECTED = 300240
_RATE_LIMITED = 99991400
ROOM_FOR_ALL = 99


@pytest.fixture(autouse=True)
def _own_files_only(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


def source(kind: str = "bar", **changes: Any) -> str:
    data: dict[str, Any] = {
        "type": kind, "title": "季度营收", "labels": ["Q1", "Q2", "Q3"],
        "series": [{"name": "去年", "values": [12, 15, 9]}],
        **changes,
    }
    return json.dumps(data, ensure_ascii=False)


def fence(kind: str = "bar", **changes: Any) -> str:
    return f"```chart\n{source(kind, **changes)}\n```"


def png(index: int) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + bytes([index]) * 64


def picture(workspace: Path, index: int) -> dict[str, Any]:
    path = workspace / "data" / "out" / f"p{index}.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png(index))
    return {"path": f"data/out/p{index}.png"}


def document(workspace: Path) -> dict[str, Any]:
    path = workspace / "data" / "out" / "report.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("报告", encoding="utf-8")
    return {"path": "data/out/report.txt"}


def paragraphs(posted: Posted) -> list[list[dict[str, Any]]]:
    return posted.content["zh_cn"]["content"]


def pictured(stage: Stage, posted: Posted) -> list[bytes]:
    """一条普通消息里排着的图，按顺序。"""
    return [stage.platform.uploads[part["image_key"]] for [part] in paragraphs(posted) if part["tag"] == "img"]


def kinds(stage: Stage) -> list[str]:
    return [posted.msg_type for posted in stage.platform.posted]


def card_of(stage: Stage, posted: Posted) -> dict[str, Any]:
    return stage.platform.cards[posted.card_id]


def elements(stage: Stage, posted: Posted) -> list[dict[str, Any]]:
    return card_of(stage, posted)["body"]["elements"]


class TestReading:
    @pytest.mark.parametrize("kind", reply_charts.KINDS)
    def test_every_kind_is_read(self, kind: str) -> None:
        assert reply_charts.parse_chart(source(kind)) == Chart(
            kind, "季度营收", ("Q1", "Q2", "Q3"), (Series("去年", (12, 15, 9)),),
        )

    def test_numbers_as_labels_and_unnamed_series_are_fine(self) -> None:
        chart = reply_charts.parse_chart(source(labels=[2024, 2025, 2026], series=[{"values": [1, 2.5, 3]}], title=""))

        assert chart == Chart("bar", "", ("2024", "2025", "2026"), (Series("系列 1", (1, 2.5, 3)),))

    @pytest.mark.parametrize("broken", [
        "不是 JSON",
        "[1, 2, 3]",
        source("radar"),
        source(labels=[]),
        source(labels=["Q1", "Q2"]),
        source(labels=["Q1", "", "Q3"]),
        source(labels=[str(index) for index in range(61)], series=[{"values": list(range(61))}]),
        source(series=[]),
        source(series=[{"values": [1, 2, "三"]}]),
        source(series=[{"values": [1, 2, True]}]),
        source(series=[{"name": "甲", "values": [1, 2, 3]}, {"name": "甲", "values": [4, 5, 6]}]),
        source(series=[{"name": str(index), "values": [1, 2, 3]} for index in range(9)]),
        source(title="题" * 61),
        source("pie", series=[{"name": "甲", "values": [1, 2, 3]}, {"name": "乙", "values": [4, 5, 6]}]),
        source("ring", series=[{"values": [1, -2, 3]}]),
        '{"type": "bar", "labels": ["a"], "series": [{"values": [NaN]}]}',
    ])
    def test_what_cannot_be_drawn_is_not_read(self, broken: str) -> None:
        assert reply_charts.parse_chart(broken) is None

    def test_text_and_charts_keep_their_order(self) -> None:
        pieces = reply_charts.split(f"先看\n{fence()}\n再看\n{fence('pie')}\n完", room=ROOM_FOR_ALL)

        assert [piece if isinstance(piece, str) else piece.kind for piece in pieces] == ["先看", "bar", "再看", "pie", "完"]

    def test_a_block_that_cannot_be_drawn_stays_in_the_text(self) -> None:
        text = f"看\n```chart\n{{坏的}}\n```\n完"

        assert reply_charts.split(text, room=ROOM_FOR_ALL) == [text]
        assert not reply_charts.has_chart(text, room=ROOM_FOR_ALL)

    def test_charts_beyond_the_room_stay_as_code(self) -> None:
        pieces = reply_charts.split(f"{fence()}\n{fence('line')}", room=1)

        assert isinstance(pieces[0], Chart) and pieces[1] == fence("line")

    def test_other_code_blocks_are_none_of_its_business(self) -> None:
        text = "```python\nprint(1)\n```"

        assert reply_charts.split(text, room=ROOM_FOR_ALL) == [text]

    def test_on_record_a_chart_is_one_line(self) -> None:
        assert reply_charts.plain(f"先看\n{fence()}\n{fence(title='')}", room=ROOM_FOR_ALL) == "先看\n\n[图表：季度营收]\n\n[图表]"

    def test_a_chart_still_being_written_holds_a_place(self) -> None:
        half = f"先看\n```chart\n{source()[:30]}"

        assert reply_charts.preview(half, room=ROOM_FOR_ALL, placeholder="〔图〕") == "先看\n〔图〕"
        assert reply_charts.preview(f"先看\n{fence()}\n完", room=ROOM_FOR_ALL, placeholder="〔图〕") == "先看\n\n〔图〕\n\n完"

    def test_a_block_that_cannot_be_drawn_does_not_swallow_what_follows(self) -> None:
        text = "看\n```chart\n{坏的}\n```\n后面的话"

        assert reply_charts.preview(text, room=ROOM_FOR_ALL, placeholder="〔图〕") == text


class TestGuide:
    def test_the_example_the_model_is_shown_is_one_it_can_use(self) -> None:
        section = output_guide.chart_section(FEISHU, per_reply=rich_reply.CHARTS_PER_CARD)

        assert rich_reply.has_chart(section.text) and not section.volatile
        assert "最多 5 张图" in section.text and all(kind in section.text for kind in reply_charts.KINDS)

    def test_the_sections_follow_the_switches(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("你好", private=True))

            keys = [section["key"] for section in stage.submitted["output_guide"]["sections"]]
            assert (output_guide.SECTION_CHARTS in keys, output_guide.SECTION_TASK_STEPS in keys) == expected

        expected = (True, True)
        play(tmp_path / "on", scenario, **QUIET)
        expected = (False, False)
        play(tmp_path / "off", scenario, enable_reply_charts=False, enable_task_card=False, **QUIET)

    def test_the_steps_section_names_the_tool(self) -> None:
        assert "update_todos" in output_guide.task_steps_section(FEISHU).text


class TestDrawing:
    def test_one_series_is_a_plain_axis(self) -> None:
        spec = rich_reply.chart_spec(Chart("line", "走势", ("一月", "二月"), (Series("销量", (1, 2)),)))

        assert spec == {
            "type": "line", "title": {"text": "走势"}, "xField": "label", "yField": "value",
            "data": {"values": [
                {"label": "一月", "series": "销量", "value": 1}, {"label": "二月", "series": "销量", "value": 2},
            ]},
        }

    def test_several_series_of_bars_stand_side_by_side(self) -> None:
        spec = rich_reply.chart_spec(Chart("bar", "", ("Q1",), (Series("去年", (1,)), Series("今年", (2,)))))

        assert spec["xField"] == ["label", "series"] and spec["seriesField"] == "series"
        assert spec["legends"] == {"visible": True, "orient": "bottom"} and "title" not in spec

    def test_several_lines_share_one_axis(self) -> None:
        spec = rich_reply.chart_spec(Chart("area", "", ("Q1",), (Series("去年", (1,)), Series("今年", (2,)))))

        assert spec["xField"] == "label" and spec["seriesField"] == "series"

    @pytest.mark.parametrize("kind, hole", [("pie", False), ("ring", True)])
    def test_a_round_chart_is_a_pie_with_or_without_a_hole(self, kind: str, hole: bool) -> None:
        spec = rich_reply.chart_spec(Chart(kind, "占比", ("甲", "乙"), (Series("系列 1", (3, 7)),)))

        assert spec["type"] == "pie" and ("innerRadius" in spec) is hole
        assert (spec["categoryField"], spec["valueField"]) == ("label", "value")
        assert spec["data"] == {"values": [{"label": "甲", "value": 3}, {"label": "乙", "value": 7}]}


class TestChartReplies:
    def test_a_reply_with_a_chart_goes_out_as_a_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("营收怎么样", at_bot=True, message_id="om_ask"))
            said = f"今年不错：\n{fence()}\n继续保持"

            await stage.answer(said)

            [sent] = stage.platform.posted
            assert sent.msg_type == "interactive" and sent.reply_to == "om_ask"
            assert [item["tag"] for item in elements(stage, sent)] == ["markdown", "chart", "markdown"]
            assert elements(stage, sent)[1]["chart_spec"]["title"] == {"text": "季度营收"}
            assert card_of(stage, sent)["config"]["summary"] == {"content": "今年不错： [图表：季度营收] 继续保持"}
            journal = [request["body"] for request in stage.core.requests_to(_JOURNAL) if request["body"]["direction"] == "outbound"]
            assert [(entry["message_id"], entry["text"]) for entry in journal] == [
                (sent.message_id, "今年不错：\n\n[图表：季度营收]\n\n继续保持"),
            ]

            # 引用这张卡片时，模型看到的是它当时写的原文，数据还在。
            await stage.receive(message_event("第二季度是多少", sender=BOB, parent_id=sent.message_id))
            assert f"{inbound_text.QUOTE_HEADING}\n{inbound_text.BOT_NAME}: 今年不错" in stage.submitted["text"]
            assert '"values": [12, 15, 9]' in stage.submitted["text"]

        play(tmp_path, scenario, **QUIET)

    def test_only_the_part_with_the_chart_becomes_a_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("营收怎么样", private=True))

            await stage.answer(f"先说结论[SPLIT]{fence('pie')}[SPLIT]就这些")

            assert kinds(stage) == ["post", "interactive", "post"]

        play(tmp_path, scenario, **QUIET)

    def test_with_the_switch_off_the_block_is_shown_as_code(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("营收怎么样", private=True))

            await stage.answer(f"看：\n{fence()}")

            [sent] = stage.platform.posted
            assert sent.msg_type == "post" and "```chart" in sent.markdown

        play(tmp_path, scenario, enable_reply_charts=False, **QUIET)

    def test_a_block_that_cannot_be_drawn_goes_out_as_it_was_written(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("营收怎么样", private=True))

            await stage.answer(f"看：\n{fence('radar')}")

            [sent] = stage.platform.posted
            assert sent.msg_type == "post" and "radar" in sent.markdown

        play(tmp_path, scenario, **QUIET)

    def test_a_card_the_platform_will_not_take_falls_back_to_text(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("营收怎么样", private=True))
            stage.platform.card_refusals.append(ApiError(_CARD_REJECTED, "card content invalid"))

            await stage.answer(f"看：\n{fence()}")

            [sent] = stage.platform.posted
            assert sent.msg_type == "post" and "```chart" in sent.markdown

        play(tmp_path, scenario, **QUIET)

    @pytest.mark.parametrize("fault", [ApiError(_RATE_LIMITED, "too many requests"), HttpFailed("timed out", sent=False)])
    def test_a_card_that_only_has_to_wait_is_not_sent_twice_as_text(self, tmp_path: Path, fault: BaseException) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("营收怎么样", private=True))
            stage.platform.card_refusals.append(fault)

            with pytest.raises(SendError) as failure:
                await stage.answer(f"看：\n{fence()}")
            assert failure.value.retryable and stage.platform.posted == []

            await stage.answer(f"看：\n{fence()}")
            assert kinds(stage) == ["interactive"]

        play(tmp_path, scenario, **QUIET)

    def test_a_chart_too_big_for_a_card_stays_text(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("全量数据", private=True))
            labels = ["标" * 39 + str(index % 10) + str(index // 10) for index in range(60)]
            wide = fence(labels=labels, series=[
                {"name": f"组{index}", "values": list(range(60))} for index in range(8)
            ])

            await stage.answer(wide)

            assert kinds(stage) == ["post"]

        play(tmp_path, scenario, message_limit=40000, **QUIET)

    def test_a_reply_being_typed_shows_a_placeholder_then_the_chart(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("营收怎么样", private=True))

            def shown() -> str:
                sent = [posted for posted in stage.platform.posted if posted.msg_type == "interactive"]
                return elements(stage, sent[-1])[0]["content"] if sent else ""

            await stage.writes(f"看：\n```chart\n{source()[:40]}")
            await until(lambda: shown().startswith("看：\n<font color='grey'>（图表"))
            assert "labels" not in shown()

            await stage.answer(f"看：\n{fence()}\n完")

            [sent] = stage.platform.posted
            assert [item["tag"] for item in elements(stage, sent)] == ["markdown", "chart", "markdown"]
            assert not card_of(stage, sent)["config"]["streaming_mode"]

        play(tmp_path, scenario, **STREAMING)


class TestImageGrids:
    @pytest.mark.parametrize("count, mode", [(2, "double"), (3, "triple"), (4, "bisect"), (6, "bisect"), (7, "trisect"), (9, "trisect")])
    def test_the_pictures_of_one_reply_are_laid_out_together(self, tmp_path: Path, count: int, mode: str) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            await stage.answer("", attachments=[picture(tmp_path, index) for index in range(count)])

            [grid] = stage.platform.posted
            assert grid.msg_type == "interactive"
            [layout] = elements(stage, grid)
            assert (layout["tag"], layout["combination_mode"]) == ("img_combination", mode)
            keys = [image["img_key"] for image in layout["img_list"]]
            assert [stage.platform.uploads[key] for key in keys] == [png(index) for index in range(count)]

        play(tmp_path, scenario, **QUIET)

    def test_one_picture_is_just_a_picture(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            await stage.answer("", attachments=[picture(tmp_path, 1)])

            assert kinds(stage) == ["image"]

        play(tmp_path, scenario, **QUIET)

    def test_more_than_one_grid_holds_start_another(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            await stage.answer("", attachments=[picture(tmp_path, index) for index in range(11)])

            first, second = stage.platform.posted
            assert [len(elements(stage, sent)[0]["img_list"]) for sent in (first, second)] == [9, 2]

        play(tmp_path, scenario, **QUIET)

    def test_files_go_one_by_one_and_split_the_pictures_around_them(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("都发我", private=True))
            attachments = [picture(tmp_path, 1), picture(tmp_path, 2), document(tmp_path), picture(tmp_path, 3)]

            await stage.answer("", attachments=attachments)

            assert kinds(stage) == ["interactive", "file", "image"]

        play(tmp_path, scenario, **QUIET)

    def test_with_the_switch_off_each_picture_is_its_own_message(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            await stage.answer("", attachments=[picture(tmp_path, 1), picture(tmp_path, 2)])

            assert kinds(stage) == ["image", "image"]

        play(tmp_path, scenario, enable_image_grid=False, **QUIET)

    def test_a_grid_the_platform_will_not_take_falls_back_to_single_pictures(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))
            stage.platform.card_refusals.append(ApiError(_CARD_REJECTED, "card content invalid"))

            await stage.answer("", attachments=[picture(tmp_path, 1), picture(tmp_path, 2)])

            assert kinds(stage) == ["image", "image"]

        play(tmp_path, scenario, **QUIET)

    def test_the_same_reply_delivered_again_does_not_post_the_grid_twice(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))
            attachments = [picture(tmp_path, 1), picture(tmp_path, 2)]

            await stage.answer("", attachments=attachments, event_id="reply-a")
            await stage.answer("", attachments=attachments, event_id="reply-a")

            assert kinds(stage) == ["interactive"]

        play(tmp_path, scenario, **QUIET)

    def test_a_file_that_is_missing_does_not_hold_back_the_grid(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))
            attachments = [picture(tmp_path, 1), {"path": "data/out/nowhere.png"}, picture(tmp_path, 2)]

            with pytest.raises(SendError):
                await stage.answer("", attachments=attachments)

            assert kinds(stage) == ["interactive"]

        play(tmp_path, scenario, **QUIET)


class TestTextWithPictures:
    def test_one_picture_sits_under_the_text_of_an_ordinary_message(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            family(stage.platform)
            await stage.receive(message_event("出图", at_bot=True, message_id="om_ask"))

            await stage.answer("给你", attachments=[picture(tmp_path, 1)], task_id="t-1")

            [sent] = stage.platform.posted
            assert (sent.msg_type, sent.reply_to, sent.markdown) == ("post", "om_ask", "给你")
            assert pictured(stage, sent) == [png(1)] and len(paragraphs(sent)) == 2
            journal = [request["body"] for request in stage.core.requests_to(_JOURNAL) if request["body"]["direction"] == "outbound"]
            assert [(entry["message_id"], entry["text"]) for entry in journal] == [(sent.message_id, "给你\n[图片: p1.png]")]
            landed = [(receipt["kind"], receipt["count"]) for _, receipt in stage.core.deliveries if receipt["status"] == "sent"]
            assert landed == [("message", 1), ("file", 1)]

        play(tmp_path, scenario, **QUIET)

    def test_several_pictures_are_laid_out_under_the_text_on_one_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            await stage.answer("给你", attachments=[picture(tmp_path, index) for index in range(3)])

            [sent] = stage.platform.posted
            said, grid = elements(stage, sent)
            assert (said["tag"], said["content"]) == ("markdown", "给你")
            assert (grid["combination_mode"], len(grid["img_list"])) == ("triple", 3)
            assert card_of(stage, sent)["config"]["summary"] == {"content": "给你"}

            await stage.receive(message_event("第二张不对", private=True, parent_id=sent.message_id))
            assert "给你" in stage.submitted["text"] and "[图片: p1.png]" in stage.submitted["text"]

        play(tmp_path, scenario, **QUIET)

    def test_with_grids_off_the_pictures_are_stacked_in_an_ordinary_message(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            await stage.answer("给你", attachments=[picture(tmp_path, 1), picture(tmp_path, 2)])

            [sent] = stage.platform.posted
            assert sent.msg_type == "post" and pictured(stage, sent) == [png(1), png(2)]

        play(tmp_path, scenario, enable_image_grid=False, **QUIET)

    def test_the_pictures_follow_the_last_of_several_parts(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            await stage.answer("画好了[SPLIT]给你", attachments=[picture(tmp_path, 1)])

            first, second = stage.platform.posted
            assert (first.markdown, pictured(stage, first)) == ("画好了", [])
            assert (second.markdown, pictured(stage, second)) == ("给你", [png(1)])

        play(tmp_path, scenario, **QUIET)

    def test_files_and_pictures_past_one_group_go_out_after_it(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("都发我", private=True))
            attachments = [document(tmp_path), *(picture(tmp_path, index) for index in range(11))]

            await stage.answer("给你", attachments=attachments)

            together, file, rest = stage.platform.posted
            assert (together.msg_type, file.msg_type, rest.msg_type) == ("interactive", "file", "interactive")
            assert [len(elements(stage, sent)[-1]["img_list"]) for sent in (together, rest)] == [9, 2]

        play(tmp_path, scenario, **QUIET)

    def test_a_chart_and_a_picture_share_the_card(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("营收怎么样", private=True))

            await stage.answer(f"看：\n{fence()}", attachments=[picture(tmp_path, 1)])

            [sent] = stage.platform.posted
            said, chart, shown = elements(stage, sent)
            assert (said["tag"], chart["tag"]) == ("markdown", "chart")
            [key] = stage.platform.uploads
            assert shown["content"] == f"![图片]({key})"

        play(tmp_path, scenario, **QUIET)

    def test_with_the_switch_off_text_and_picture_go_out_apart(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            await stage.answer("给你", attachments=[picture(tmp_path, 1)])

            assert kinds(stage) == ["post", "image"]

        play(tmp_path, scenario, enable_text_with_images=False, **QUIET)

    def test_a_picture_that_does_not_upload_never_holds_back_the_text(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))
            stage.platform.upload_faults.extend([HttpFailed("timed out", sent=False)] * 2)

            with pytest.raises(SendError):
                await stage.answer("给你", attachments=[picture(tmp_path, 1)], event_id="reply-a")
            assert kinds(stage) == ["post"]

            # 重投时字已经单独发过，只补图。
            await stage.answer("给你", attachments=[picture(tmp_path, 1)], event_id="reply-a")
            assert kinds(stage) == ["post", "image"] and stage.platform.posted[0].markdown == "给你"

        play(tmp_path, scenario, **QUIET)

    def test_a_card_the_platform_will_not_take_sends_them_apart(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))
            stage.platform.card_refusals.extend([ApiError(_CARD_REJECTED, "card content invalid")] * 2)

            await stage.answer("给你", attachments=[picture(tmp_path, 1), picture(tmp_path, 2)])

            assert kinds(stage) == ["post", "image", "image"]

        play(tmp_path, scenario, **QUIET)

    def test_a_message_that_only_has_to_wait_is_not_split_up(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))
            stage.platform.faults.append(ApiError(_RATE_LIMITED, "too many requests"))

            with pytest.raises(SendError) as failure:
                await stage.answer("给你", attachments=[picture(tmp_path, 1)])
            assert failure.value.retryable and stage.platform.posted == []

            await stage.answer("给你", attachments=[picture(tmp_path, 1)])
            [sent] = stage.platform.posted
            assert pictured(stage, sent) == [png(1)]

        play(tmp_path, scenario, **QUIET)

    def test_text_that_fills_the_message_leaves_no_room_for_the_picture(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("写长一点", private=True))

            await stage.answer("字" * 20000, attachments=[picture(tmp_path, 1)])

            assert kinds(stage) == ["post", "image"]

        play(tmp_path, scenario, message_limit=40000, **QUIET)

    @pytest.mark.parametrize("count", [1, 2])
    def test_the_same_reply_delivered_again_is_not_posted_twice(self, tmp_path: Path, count: int) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))
            attachments = [picture(tmp_path, index) for index in range(count)]

            await stage.answer("给你", attachments=attachments, event_id="reply-a")
            await stage.answer("给你", attachments=attachments, event_id="reply-a")

            assert len(stage.platform.posted) == 1

        play(tmp_path, scenario, **QUIET)

    def test_a_missing_file_holds_back_neither_text_nor_picture(self, tmp_path: Path) -> None:
        async def scenario(stage: Stage) -> None:
            await stage.receive(message_event("出图", private=True))

            with pytest.raises(SendError):
                await stage.answer("给你", attachments=[{"path": "data/out/nowhere.png"}, picture(tmp_path, 1)])

            [sent] = stage.platform.posted
            assert sent.markdown == "给你" and pictured(stage, sent) == [png(1)]

        play(tmp_path, scenario, **QUIET)

    def test_what_a_command_answers_comes_with_its_pictures(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        async def scenario(stage: Stage) -> None:
            async def matches(*_: Any) -> bool:
                return True

            async def handle(*_: Any) -> dict[str, Any]:
                return {"text": "版本 1，共 2 页。", "attachments": [picture(tmp_path, 1), picture(tmp_path, 2)]}

            monkeypatch.setattr(stage.adapter.features, "matches_command", matches)
            monkeypatch.setattr(stage.adapter.features, "handle_command", handle)

            await stage.receive(message_event("/资料 预览 1", private=True))

            [sent] = stage.platform.posted
            assert [item["tag"] for item in elements(stage, sent)] == ["markdown", "img_combination"]

        play(tmp_path, scenario, **QUIET)
