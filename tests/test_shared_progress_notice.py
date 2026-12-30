"""长搜索的进度提示：开工一条，久等一条，答案上路就不再说。记账落在这一轮的平台数据上。"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters._shared import progress_notice  # noqa: E402
from engine.tool_step import tool_batch_progress, tool_result_progress  # noqa: E402

_SEARCHING = tool_batch_progress("chat.orchestrator", ["web_search"], 1)
_READING = tool_result_progress("chat.orchestrator", "read_file", "已读取 tools/web_search.py")


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """提示模块看到的时间，改列表里那一格就是拨表。"""
    now = [1000.0]
    monkeypatch.setattr(progress_notice.time, "time", lambda: now[0])
    return now


class TestIsItSearching:
    def test_a_search_tool_being_run_counts(self) -> None:
        assert progress_notice.mentions_search(_SEARCHING)

    def test_a_file_that_merely_has_search_in_its_name_does_not(self) -> None:
        assert not progress_notice.mentions_search(_READING)

    def test_only_the_latest_record_says_what_is_happening_now(self) -> None:
        assert progress_notice.searching([_READING, _SEARCHING])
        assert not progress_notice.searching([_SEARCHING, _READING])
        assert not progress_notice.searching([])


class TestWhatIsDue:
    def test_the_first_notice_goes_out_at_once(self, clock: list[float]) -> None:
        notice = progress_notice.due_search_notice({})

        assert notice is not None
        assert (notice.stage, notice.text) == (progress_notice.STAGE_FIRST, progress_notice.FIRST_NOTICE)

    def test_it_is_not_repeated_while_the_wait_is_still_short(self, clock: list[float]) -> None:
        turn: dict[str, Any] = {}
        progress_notice.due_search_notice(turn)
        clock[0] += progress_notice.STILL_RUNNING_DELAY_SEC - 1

        assert progress_notice.due_search_notice(turn) is None

    def test_a_long_wait_gets_one_more_and_then_nothing(self, clock: list[float]) -> None:
        turn: dict[str, Any] = {}
        first = progress_notice.due_search_notice(turn)
        clock[0] += progress_notice.STILL_RUNNING_DELAY_SEC + 5

        still = progress_notice.due_search_notice(turn)

        assert still is not None and still.stage == progress_notice.STAGE_STILL and "25 秒" in still.text
        # 同一轮的两条用同一个请求标识：防重键靠它认出重发。
        assert still.request == first.request
        clock[0] += 600
        assert progress_notice.due_search_notice(turn) is None

    def test_nothing_is_said_once_the_answer_is_on_its_way(self, clock: list[float]) -> None:
        assert progress_notice.due_search_notice({progress_notice.FINAL_REPLY_SENT: True}) is None

    def test_an_interjection_nobody_asked_for_gets_no_notice(self, clock: list[float]) -> None:
        turn: dict[str, Any] = {}

        assert progress_notice.due_search_notice(turn, ambient=True) is None
        assert turn == {}


class TestANewMessageTakingOverTheTurn:
    def test_the_count_starts_over(self, clock: list[float]) -> None:
        turn: dict[str, Any] = {"target": "kept"}
        first = progress_notice.due_search_notice(turn)
        turn[progress_notice.FINAL_REPLY_SENT] = True

        progress_notice.reset(turn)

        assert turn == {"target": "kept"}
        again = progress_notice.due_search_notice(turn)
        assert again is not None and again.stage == progress_notice.STAGE_FIRST and again.request != first.request
