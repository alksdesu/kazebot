"""飞书进程的装配：问机器人是谁这一步不拦长连接，权限隔多久核一次，各个任务收场时进程以什么码退出。接口用替身。"""
from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_TESTS = Path(__file__).resolve().parent
for _path in (_ROOT, _TESTS):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from _feishu_harness import (  # noqa: E402
    ALICE,
    BOB,
    BOT_NAME,
    BOT_OPEN_ID,
    Clonoth,
    FakeFeishu,
    isolate,
    message_event,
    settings_for,
)
from adapters.feishu import runner  # noqa: E402
from adapters.feishu.adapter import FeishuAdapter  # noqa: E402
from adapters.feishu.api import ApiError, HttpFailed, MalformedReply  # noqa: E402
from adapters.feishu.long_connection import ConnectFailed, ConnectRefused  # noqa: E402
from platforms import live as platform_live  # noqa: E402
from workspace import CONFIG_ERROR_EXIT_CODE  # noqa: E402

_BOT_INFO = "/open-apis/bot/v3/info"
_GRANTED_SCOPES = "/open-apis/application/v6/scopes"
_NOT_ACTIVATED = 230006
_CARDS = "cardkit:card:write"
_NO_CARDS = {_CARDS: "审批卡片发不出去，需要审批的操作一律被拒"}
_SOON, _SELDOM = runner._SCOPES_PENDING_SEC[0], runner._SCOPES_PENDING_SEC[-1]


@pytest.fixture(autouse=True)
def _own_files_only(monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch)


@dataclass
class _Unready(FakeFeishu):
    """还问不出机器人是谁的应用：排着的失败吃完之前，每次问都落空。"""

    refusals: list[BaseException] = field(default_factory=list)

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == _BOT_INFO and self.refusals:
            raise self.refusals.pop(0)
        return await super().call(method, path, **kwargs)


@dataclass
class _ScopesUnreadable(FakeFeishu):
    """查权限会落空的平台：排着的失败由接下来的查询依次吃掉。"""

    scope_faults: list[BaseException] = field(default_factory=list)

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        if path == _GRANTED_SCOPES and self.scope_faults:
            raise self.scope_faults.pop(0)
        return await super().call(method, path, **kwargs)


class _Enough(Exception):
    """看够了，让一直转的任务停下。"""


def _unknown_bot(workspace: Path, platform: FakeFeishu, core: Clonoth | None = None) -> FeishuAdapter:
    return FeishuAdapter(settings_for(workspace), api=platform, client=core or Clonoth())  # type: ignore[arg-type]


async def _settle() -> None:
    """让排着的任务都往前走到下一个等待点。"""
    for _ in range(20):
        await asyncio.sleep(0)


class TestWatchingScopes:
    def _watch(
        self, workspace: Path, platform: FakeFeishu, rounds: int, between: Callable[[int], None] = lambda _round: None,
    ) -> list[tuple[float, dict[str, str]]]:
        """看着转 rounds 轮：每轮记下它打算等多久、这时状态里缺什么。between 在两轮之间改平台。"""
        seen: list[tuple[float, dict[str, str]]] = []

        async def scenario() -> None:
            adapter = _unknown_bot(workspace, platform)

            async def nap(seconds: float) -> None:
                seen.append((seconds, dict(adapter.missing_scopes)))
                if len(seen) == rounds:
                    raise _Enough
                between(len(seen))

            with pytest.raises(_Enough):
                await runner._watch_scopes(adapter, sleep=nap)
            await adapter.close()

        asyncio.run(scenario())
        return seen

    def test_an_app_with_everything_granted_is_looked_at_only_now_and_then(self, tmp_path: Path) -> None:
        assert self._watch(tmp_path, FakeFeishu(), 1) == [(runner._SCOPES_SETTLED_SEC, {})]

    def test_what_is_missing_is_kept_for_the_console_until_it_is_granted(self, tmp_path: Path) -> None:
        platform = FakeFeishu()
        platform.granted_scopes.discard(_CARDS)

        seen = self._watch(tmp_path, platform, 2, lambda _round: platform.granted_scopes.add(_CARDS))

        assert seen == [(_SOON, _NO_CARDS), (runner._SCOPES_SETTLED_SEC, {})]

    def test_a_scope_left_off_for_good_is_asked_about_less_and_less(self, tmp_path: Path) -> None:
        platform = FakeFeishu()
        platform.granted_scopes.discard(_CARDS)

        seen = self._watch(tmp_path, platform, len(runner._SCOPES_PENDING_SEC) + 2)

        waits = [seconds for seconds, _missing in seen]
        assert waits == [*runner._SCOPES_PENDING_SEC, _SELDOM, _SELDOM]
        assert waits == sorted(waits) and _SOON < _SELDOM < runner._SCOPES_SETTLED_SEC
        assert all(missing == _NO_CARDS for _seconds, missing in seen)

    def test_any_change_in_what_is_missing_brings_the_quick_checks_back(self, tmp_path: Path) -> None:
        platform = FakeFeishu()
        platform.granted_scopes -= {_CARDS, "im:resource"}
        patient = len(runner._SCOPES_PENDING_SEC)

        def grant_one_late(round_number: int) -> None:
            if round_number == patient:
                platform.granted_scopes.add("im:resource")

        seen = self._watch(tmp_path, platform, patient + 2, grant_one_late)

        assert seen[patient - 1][0] == _SELDOM
        assert seen[patient:] == [(_SOON, _NO_CARDS), (_SOON, _NO_CARDS)]

    def test_a_check_that_fails_keeps_the_last_answer_and_tries_again_soon(self, tmp_path: Path) -> None:
        platform = _ScopesUnreadable()
        platform.granted_scopes.discard(_CARDS)

        def break_the_next_check(_round: int) -> None:
            platform.scope_faults.append(HttpFailed("no route", sent=False))
            platform.granted_scopes.add(_CARDS)

        seen = self._watch(tmp_path, platform, 2, break_the_next_check)

        assert seen == [(_SOON, _NO_CARDS), (_SOON, _NO_CARDS)]

    def test_an_app_that_cannot_be_asked_yet_reports_nothing_missing(self, tmp_path: Path) -> None:
        platform = _ScopesUnreadable(scope_faults=[ApiError(212100, "app not install")])

        assert self._watch(tmp_path, platform, 1) == [(_SOON, {})]


class TestAskingWhoTheBotIs:
    def test_the_bot_is_known_once_the_platform_answers(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            adapter = _unknown_bot(tmp_path, FakeFeishu())

            await runner._identify(adapter)

            assert (adapter.bot_open_id, adapter.bot_name) == (BOT_OPEN_ID, BOT_NAME)
            assert adapter.identified.is_set()
            await adapter.close()

        asyncio.run(scenario())

    def test_an_app_not_published_yet_is_asked_again_and_the_reason_is_kept(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            refused = ApiError(_NOT_ACTIVATED, "Bot ability is not activated")
            adapter = _unknown_bot(tmp_path, _Unready(refusals=[refused, refused]))
            reasons: list[str] = []

            async def nap(_seconds: float) -> None:
                reasons.append(adapter.identity_blocker)
                assert not adapter.identified.is_set()

            await runner._identify(adapter, sleep=nap)

            assert len(reasons) == 2 and all("没开机器人能力" in reason for reason in reasons)
            assert str(_NOT_ACTIVATED) in reasons[0]
            # 问到了，原因就不该还挂在控制台上。
            assert adapter.identity_blocker == "" and adapter.identified.is_set()
            await adapter.close()

        asyncio.run(scenario())

    @pytest.mark.parametrize(("failure", "said"), [
        (ApiError(21001, "Access denied due to platform policy."), "不给这个应用发凭证"),
        (ApiError(99991672, "No permission"), "没开机器人能力"),
        (ApiError(10003, "invalid param"), "拒绝了查询机器人信息的请求"),
        (MalformedReply("应答里没有 bot"), "应答里没有机器人的信息"),
        (HttpFailed("timed out", sent=False), "暂时问不到机器人的信息"),
    ], ids=["blocked", "no-permission", "rejected", "no-bot", "network"])
    def test_each_kind_of_failure_is_explained(self, failure: BaseException, said: str) -> None:
        assert said in runner.identity_blocker(failure)

    def test_the_wait_between_tries_grows_and_then_holds(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            failures: list[BaseException] = [HttpFailed("timed out", sent=False) for _ in range(7)]
            adapter = _unknown_bot(tmp_path, _Unready(refusals=failures))
            waits: list[float] = []

            async def nap(seconds: float) -> None:
                waits.append(seconds)

            await runner._identify(adapter, sleep=nap)

            assert waits == [2.0, 5.0, 15.0, 30.0, 60.0, 60.0, 60.0]
            await adapter.close()

        asyncio.run(scenario())


class TestMessagesBeforeTheBotIsKnown:
    def test_they_wait_and_are_then_read_with_the_bot_recognised(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            core = Clonoth()
            adapter = _unknown_bot(tmp_path, FakeFeishu(), core)

            await adapter.handle_event(message_event("在吗", at_bot=True))
            await _settle()
            # 这时分不清 @ 的是不是它：当成没人叫它就错过了，当成叫它又可能是在叫别人。
            assert core.submissions == []

            adapter.identify(BOT_OPEN_ID, BOT_NAME)
            await adapter.drained()

            assert len(core.submissions) == 1
            assert BOT_NAME not in core.submissions[0]["request_text"]
            await adapter.close()

        asyncio.run(scenario())

    def test_they_are_handled_in_the_order_they_came(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            core = Clonoth()
            adapter = _unknown_bot(tmp_path, FakeFeishu(), core)

            await adapter.handle_event(message_event("第一句", sender=ALICE, private=True))
            await adapter.handle_event(message_event("第二句", sender=BOB, private=True))
            await _settle()
            adapter.identify(BOT_OPEN_ID, BOT_NAME)
            await adapter.drained()

            assert ["第一句" in sent["text"] for sent in core.submissions] == [True, False]
            assert "第二句" in core.submissions[1]["text"]
            await adapter.close()

        asyncio.run(scenario())

    def test_the_console_is_told_the_link_is_up_but_the_bot_is_not_known(self, tmp_path: Path) -> None:
        async def scenario() -> None:
            adapter = _unknown_bot(tmp_path, FakeFeishu())
            adapter.connected = True
            adapter.identity_blocker = "还没发布"

            state = adapter.live_payload()

            assert state[platform_live.CONNECTED] is True and state[platform_live.ONLINE] is False
            assert state[platform_live.RUNTIME]["identity_blocker"] == "还没发布"
            adapter.identify(BOT_OPEN_ID, BOT_NAME)
            assert adapter.live_payload()[platform_live.ONLINE] is True
            await adapter.close()

        asyncio.run(scenario())


Work = Callable[[], Awaitable[Any]]


async def _forever() -> None:
    await asyncio.Event().wait()


async def _raising(error: BaseException) -> None:
    raise error


async def _exit_code_of(**endings: Work) -> int:
    """起一组任务，没点名的一直跑着；返回进程会以什么码退出。"""
    names = ("stop", runner._IDENTITY, "connection", "router", "features", "publish")
    tasks = {name: asyncio.ensure_future(endings.get(name, _forever)()) for name in names}
    try:
        return await asyncio.wait_for(runner._until_one_ends(tasks), 5.0)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


async def _done() -> None:
    return None


class TestWhenATaskEnds:
    def test_knowing_the_bot_does_not_end_the_process(self) -> None:
        async def scenario() -> None:
            stop = asyncio.Event()
            tasks = {
                "stop": asyncio.ensure_future(stop.wait()),
                runner._IDENTITY: asyncio.ensure_future(_done()),
                "connection": asyncio.ensure_future(_forever()),
            }
            ending = asyncio.ensure_future(runner._until_one_ends(tasks))
            await _settle()
            assert not ending.done()

            stop.set()

            assert await asyncio.wait_for(ending, 5.0) == runner.EXIT_OK
            tasks["connection"].cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)

        asyncio.run(scenario())

    def test_a_refused_connection_is_a_configuration_error(self) -> None:
        # 凭证不对的应用连不上：以 78 退出，单元不会原地重启着刷日志。
        code = asyncio.run(_exit_code_of(connection=lambda: _raising(ConnectRefused(403, "forbidden"))))

        assert code == CONFIG_ERROR_EXIT_CODE

    def test_a_refusal_still_counts_after_the_bot_became_known(self) -> None:
        async def refused_later() -> None:
            await _settle()
            raise ConnectRefused(403, "forbidden")

        code = asyncio.run(_exit_code_of(**{runner._IDENTITY: _done, "connection": refused_later}))

        assert code == CONFIG_ERROR_EXIT_CODE

    def test_a_link_that_cannot_be_restored_asks_for_a_restart(self) -> None:
        code = asyncio.run(_exit_code_of(connection=lambda: _raising(ConnectFailed("gave up"))))

        assert code == runner.EXIT_LINK_LOST

    def test_asking_who_the_bot_is_must_not_die_quietly(self) -> None:
        # 它悄悄没了的话，排着的消息永远等不到处理。
        code = asyncio.run(_exit_code_of(**{runner._IDENTITY: lambda: _raising(RuntimeError("boom"))}))

        assert code == runner.EXIT_LINK_LOST

    def test_a_stop_signal_is_a_clean_exit(self) -> None:
        assert asyncio.run(_exit_code_of(stop=_done)) == runner.EXIT_OK
