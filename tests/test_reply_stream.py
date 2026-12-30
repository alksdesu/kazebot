"""模型还在写的时候认出它正写给用户的那段话：流怎么读、多久报一次、supervisor 和 SDK 怎么把它转到适配器手上。"""
from __future__ import annotations

import asyncio
import json
import sys
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from clonoth_sdk.config import BotConfig  # noqa: E402
from clonoth_sdk.event_router import EventRouter  # noqa: E402
from clonoth_sdk.state import SessionState, TriggerInfo  # noqa: E402
from clonoth_sdk.types import Event  # noqa: E402
from engine.inference import reply_stream  # noqa: E402
from engine.inference.llm_call import _call_llm_with_retry  # noqa: E402
from engine.inference.reply_stream import (  # noqa: E402
    EVENT_REPLY_STREAM,
    JsonStringTap,
    ReplyStream,
    ReplyTextExtractor,
)
from engine.inference.tool_format import JsonToolFormatter  # noqa: E402
from engine.node import Node  # noqa: E402
from engine.signals import bridge  # noqa: E402
from providers.base import ProviderResponse, ToolCall  # noqa: E402
from supervisor import admin_api  # noqa: E402
from supervisor.api import create_app  # noqa: E402
from supervisor.config_store import ConfigStore  # noqa: E402
from supervisor.eventlog import EventLog  # noqa: E402
from supervisor.policy import PolicyEngine  # noqa: E402
from supervisor.state import SupervisorState  # noqa: E402

OPEN = JsonToolFormatter.CALL_OPEN_TAG
CLOSE = JsonToolFormatter.CALL_CLOSE_TAG
TEXT = ("text",)
NESTED = ("arguments", "text")
ANSWER = '第一行\n他说"好"\\路径\t😀 <<< 不是标记 [SPLIT] 第二条'
ENTRY = "entry"
_TOKEN = "reply-stream-token"


def call_block(name: str, *, ascii_only: bool = False, **arguments: Any) -> str:
    """json 方式下模型写在正文里的一次工具调用。"""
    return f"{OPEN}\n{json.dumps({'name': name, 'arguments': arguments}, ensure_ascii=ascii_only)}\n{CLOSE}\n"


def chunks(text: str, size: int) -> list[str]:
    return [text[start:start + size] for start in range(0, len(text), size)]


def read(stream: str, size: int) -> tuple[str, list[str]]:
    """按 size 一片片喂进去，返回最后认出的回答和每喂一片之后认出的样子。"""
    extractor = ReplyTextExtractor()
    seen = []
    for chunk in chunks(stream, size):
        extractor.feed_text(chunk)
        seen.append(extractor.text)
    extractor.finish()
    return extractor.text, seen


def native_delta(name: str, delta: str, *, index: int = 0) -> dict[str, Any]:
    return {"event": "tool_call_args_delta", "index": index, "id": f"call-{index}", "name": name, "delta": delta}


class TestJsonStringTap:
    def test_a_string_is_read_as_far_as_it_has_come(self) -> None:
        tap = JsonStringTap(TEXT)

        tap.feed('{"text": "写到一')

        assert tap.value(TEXT) == "写到一" and not tap.closed(TEXT)

        tap.feed('半"}')

        assert tap.value(TEXT) == "写到一半" and tap.closed(TEXT)

    @pytest.mark.parametrize("size", [1, 2, 3, 5, 400])
    def test_escapes_are_decoded_wherever_the_chunks_are_cut(self, size: int) -> None:
        original = '换行\n引号"反斜杠\\斜杠/制表\t退格\b中文 é 😀'
        tap = JsonStringTap(TEXT)

        for chunk in chunks(json.dumps({"text": original}, ensure_ascii=True), size):
            tap.feed(chunk)

        assert tap.value(TEXT) == original

    def test_half_a_surrogate_pair_is_dropped(self) -> None:
        tap = JsonStringTap(TEXT)

        tap.feed(r'{"text": "前\ud83d后\ude00尾"}')

        assert tap.value(TEXT) == "前后尾"

    def test_only_the_named_path_is_kept(self) -> None:
        tap = JsonStringTap(NESTED)

        tap.feed(json.dumps({
            "text": "外层的",
            "arguments": {"notes": [{"text": "数组里的"}], "extra": {"text": "更深的"}, "text": "要的这个"},
        }, ensure_ascii=False))

        assert tap.value(NESTED) == "要的这个"

    def test_a_value_that_spells_the_key_is_not_the_key(self) -> None:
        tap = JsonStringTap(TEXT)

        tap.feed(json.dumps({"summary": '"text": "假的"', "text": "真的"}, ensure_ascii=False))

        assert tap.value(TEXT) == "真的"


class TestCallsWrittenInTheText:
    @pytest.mark.parametrize("size", [1, 2, 3, 7, 50, 10_000])
    @pytest.mark.parametrize("ascii_only", [True, False])
    def test_the_reply_is_read_wherever_the_chunks_are_cut(self, size: int, ascii_only: bool) -> None:
        stream = "先想一想。\n" + call_block(
            "finish", ascii_only=ascii_only, summary='s "text": "x', text=ANSWER, attachment_paths=["a"],
        )

        text, seen = read(stream, size)

        assert text == ANSWER
        # 流式卡片只有新一版以旧一版开头时才逐字出，认错再改口的就没有这个效果。
        assert all(ANSWER.startswith(step) for step in seen)

    def test_prose_outside_a_call_never_reaches_the_user(self) -> None:
        text, _ = read("我直接说了，没有调用工具。", 4)

        assert text == ""

    @pytest.mark.parametrize("name", ["reply", "execute_command", "finish_later", "fin"])
    def test_other_tools_are_not_the_reply(self, name: str) -> None:
        text, _ = read(call_block(name, text="不是给用户的定稿"), 3)

        assert text == ""

    def test_asking_the_user_counts_as_the_reply(self) -> None:
        text, _ = read(call_block("ask", text="你要哪一种？"), 3)

        assert text == "你要哪一种？"

    def test_a_name_written_after_the_arguments_is_still_recognised(self) -> None:
        late = f'{OPEN}{json.dumps({"arguments": {"text": "名字写在后面"}, "name": "finish"}, ensure_ascii=False)}{CLOSE}'

        text, seen = read(late, 4)

        assert text == "名字写在后面"
        assert set(seen) <= {"", "名字写在后面"}

    def test_the_finish_is_picked_out_from_the_calls_around_it(self) -> None:
        stream = call_block("reply", text="稍等，我查一下") + "中间一句旁白\n" + call_block("finish", text="查到了")

        text, _ = read(stream, 5)

        assert text == "查到了"

    def test_a_stream_that_ends_inside_the_closing_marker_keeps_the_reply(self) -> None:
        whole = call_block("finish", text="话说完了")
        cut = whole[:whole.index(CLOSE) + 6]

        text, _ = read(cut, 3)

        assert text == "话说完了"


class TestNativeCalls:
    def test_argument_deltas_build_up_the_reply(self) -> None:
        extractor = ReplyTextExtractor()
        seen = []

        for piece in chunks(json.dumps({"summary": "x", "text": ANSWER}, ensure_ascii=False), 5):
            extractor.feed_tool_delta(native_delta("finish", piece))
            seen.append(extractor.text)

        assert extractor.text == ANSWER
        assert all(ANSWER.startswith(step) for step in seen)

    def test_arguments_given_whole_arrive_at_once(self) -> None:
        extractor = ReplyTextExtractor()

        extractor.feed_tool_delta(native_delta("ask", json.dumps({"text": "一次给全"}, ensure_ascii=False)))

        assert extractor.text == "一次给全"

    def test_another_tools_arguments_are_ignored(self) -> None:
        extractor = ReplyTextExtractor()

        extractor.feed_tool_delta(native_delta("save_memory", '{"text": "记一下"}'))
        extractor.feed_tool_delta({**native_delta("finish", '{"text": "开始"}'), "event": "tool_call_start"})

        assert extractor.text == ""

    def test_calls_are_told_apart_by_their_index(self) -> None:
        extractor = ReplyTextExtractor()

        extractor.feed_tool_delta(native_delta("save_memory", '{"text": "记', index=0))
        extractor.feed_tool_delta(native_delta("finish", '{"text": "答', index=1))
        extractor.feed_tool_delta(native_delta("save_memory", '一下"}', index=0))
        extractor.feed_tool_delta(native_delta("finish", '完了"}', index=1))

        assert extractor.text == "答完了"

    def test_deltas_that_come_before_the_name_are_not_lost(self) -> None:
        extractor = ReplyTextExtractor()

        extractor.feed_tool_delta(native_delta("", '{"text": "开头'))
        assert extractor.text == ""

        extractor.feed_tool_delta(native_delta("finish", '和后面"}'))

        assert extractor.text == "开头和后面"


class _Recorded:
    """记下发给 supervisor 的事件的替身。"""

    task_id = "task-1"

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def emit_event(self, event_type: str, payload: dict[str, Any]) -> bool:
        self.events.append((event_type, dict(payload)))
        return True

    @property
    def reported(self) -> list[str]:
        return [payload["text"] for event_type, payload in self.events if event_type == EVENT_REPLY_STREAM]


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """由测试拨的钟：now[0] 是现在。"""
    now = [100.0]
    monkeypatch.setattr(reply_stream.time, "monotonic", lambda: now[0])
    return now


class TestReporting:
    def test_each_report_carries_the_whole_reply_so_far(self, clock: list[float]) -> None:
        async def scenario() -> _Recorded:
            rctx = _Recorded()
            stream = ReplyStream(rctx, ENTRY, request_id="request-1")
            await stream.on_text(f'{OPEN}{{"name": "finish", "arguments": {{"text": "你')
            clock[0] += 1
            await stream.on_text('好"}}')
            return rctx

        rctx = asyncio.run(scenario())

        assert rctx.reported == ["你", "你好"]
        assert rctx.events[-1] == (EVENT_REPLY_STREAM, {
            "node_id": ENTRY, "task_id": "task-1", "llm_request_id": "request-1", "text": "你好",
        })

    def test_reports_are_spaced_out_and_the_last_one_is_never_lost(self, clock: list[float]) -> None:
        async def scenario() -> _Recorded:
            rctx = _Recorded()
            stream = ReplyStream(rctx, ENTRY)
            await stream.on_text(f'{OPEN}{{"name": "finish", "arguments": {{"text": "一')
            for character in "二三四五":
                await stream.on_text(character)
            assert rctx.reported == ["一"]
            await stream.close()
            return rctx

        assert asyncio.run(scenario()).reported == ["一", "一二三四五"]

    def test_native_deltas_are_reported_the_same_way(self, clock: list[float]) -> None:
        async def scenario() -> _Recorded:
            rctx = _Recorded()
            stream = ReplyStream(rctx, ENTRY)
            await stream.on_tool_delta(native_delta("finish", '{"text": "原生'))
            clock[0] += 1
            await stream.on_tool_delta(native_delta("finish", '的"}'))
            return rctx

        assert asyncio.run(scenario()).reported == ["原生", "原生的"]

    def test_a_response_with_nothing_for_the_user_reports_nothing(self, clock: list[float]) -> None:
        async def scenario() -> _Recorded:
            rctx = _Recorded()
            stream = ReplyStream(rctx, ENTRY)
            await stream.on_text("想了想，" + call_block("execute_command", command="ls"))
            await stream.close()
            return rctx

        assert asyncio.run(scenario()).events == []

    def test_a_reader_that_breaks_never_breaks_the_answer(
        self, clock: list[float], monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def broken(self: ReplyTextExtractor, chunk: str) -> None:
            raise RuntimeError("reader broke")

        monkeypatch.setattr(ReplyTextExtractor, "feed_text", broken)

        async def scenario() -> _Recorded:
            rctx = _Recorded()
            stream = ReplyStream(rctx, ENTRY)
            await stream.on_text("第一片")
            await stream.on_text("第二片")
            await stream.close()
            return rctx

        assert asyncio.run(scenario()).events == []


class _StreamingProvider:
    """按片吐正文、再吐工具调用增量的假渠道。"""

    name = "test"
    model = "test"

    def __init__(
        self, pieces: list[str], deltas: list[dict[str, Any]] | None = None, calls: list[ToolCall] | None = None,
    ) -> None:
        self._pieces = pieces
        self._deltas = deltas or []
        self._calls = calls or []

    async def chat_stream(
        self, *, messages: Any, tools: Any = None, on_text: Any = None, on_thinking: Any = None,
        on_tool_delta: Any = None,
    ) -> ProviderResponse:
        for piece in self._pieces:
            await on_text(piece)
        for delta in self._deltas:
            await on_tool_delta(delta)
        return ProviderResponse(ok=True, text="".join(self._pieces), tool_calls=list(self._calls))


def _streamed(tmp_path: Path, provider: _StreamingProvider) -> list[tuple[str, dict[str, Any]]]:
    """让一次流式的模型请求跑完，返回它发给 supervisor 的全部事件。"""
    emit = AsyncMock(return_value=True)
    state = SimpleNamespace(
        messages=[{"role": "user", "content": "hello"}], formatter=None, provider=provider,
        node=Node(id=ENTRY, type="ai"), openai_tools=None, use_stream=True,
        retry_max=0, retry_initial_delay=0, retry_backoff=1, retry_max_delay=0,
        preempt_after_step=False, preempt_inject_info=None,
        rctx=SimpleNamespace(
            workspace_root=tmp_path, task_id="task-1", begin_llm_request=lambda: "request-1", emit_event=emit,
            check_cancelled=AsyncMock(return_value=False),
            check_preempted=AsyncMock(return_value={"preempted": False}),
        ),
    )
    response = asyncio.run(_call_llm_with_retry(state, 0))
    assert response.ok
    return [(call.args[0], call.args[1]) for call in emit.call_args_list]


class TestInTheModelCall:
    def test_a_streamed_request_reports_the_reply_it_is_writing(self, tmp_path: Path) -> None:
        stream = "先想一想。" + call_block("finish", text="这是给用户的回答")

        events = _streamed(tmp_path, _StreamingProvider(chunks(stream, 6)))

        reports = [payload for event_type, payload in events if event_type == EVENT_REPLY_STREAM]
        assert reports[-1] == {
            "node_id": ENTRY, "task_id": "task-1", "llm_request_id": "request-1", "text": "这是给用户的回答",
        }
        assert all("这是给用户的回答".startswith(report["text"]) for report in reports)

    def test_native_tool_deltas_are_read_as_well(self, tmp_path: Path) -> None:
        arguments = {"text": "原生方式的回答"}
        deltas = [native_delta("finish", piece) for piece in chunks(json.dumps(arguments), 7)]

        events = _streamed(tmp_path, _StreamingProvider([], deltas, [ToolCall("call-0", "finish", arguments)]))

        reports = [payload["text"] for event_type, payload in events if event_type == EVENT_REPLY_STREAM]
        assert reports[-1] == "原生方式的回答"

    def test_a_request_that_only_calls_tools_reports_nothing(self, tmp_path: Path) -> None:
        events = _streamed(tmp_path, _StreamingProvider(chunks(call_block("execute_command", command="ls"), 6)))

        assert EVENT_REPLY_STREAM not in [event_type for event_type, _ in events]


class TestAtTheSupervisor:
    def test_the_event_is_broadcast_but_never_written_to_the_log(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("CLONOTH_ADMIN_TOKEN", _TOKEN)
        monkeypatch.setattr(admin_api, "_admin_token", "")
        monkeypatch.setattr(admin_api, "_auth_failures", OrderedDict())
        state = SupervisorState(
            workspace_root=tmp_path,
            eventlog=EventLog(tmp_path / "data" / "events.jsonl", run_id="reply-stream"),
            policy=PolicyEngine(workspace_root=tmp_path),
        )
        app = create_app(
            state=state, process_manager=None,
            config_store=ConfigStore(path=tmp_path / "config" / "models.yaml", workspace_root=tmp_path),
        )
        session_id = state.get_or_create_session(channel="test", conversation_key="test:reply-stream")
        body = {"type": EVENT_REPLY_STREAM, "payload": {"node_id": ENTRY, "text": "写到一半"}}

        async def post() -> tuple[httpx.Response, dict[str, Any]]:
            queue = state.eventlog.subscribe(session_id)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver",
                headers={"Authorization": f"Bearer {_TOKEN}"},
            ) as client:
                answer = await client.post(f"/v1/sessions/{session_id}/events", json=body)
            return answer, await asyncio.wait_for(queue.get(), timeout=2)

        answer, broadcast = asyncio.run(post())

        assert answer.status_code == 200
        assert broadcast["type"] == EVENT_REPLY_STREAM and broadcast["payload"]["text"] == "写到一半"
        assert EVENT_REPLY_STREAM not in [event.get("type") for event in state.eventlog.iter_persisted_events()]

    def test_the_signal_log_leaves_it_out_by_default(self) -> None:
        assert EVENT_REPLY_STREAM in bridge.DEFAULT_BRIDGE_EXCLUDE_PATTERNS


class _Showing:
    """实现了 show_reply_draft 的适配器。"""

    def __init__(self) -> None:
        self.shown: list[tuple[int, str]] = []

    async def show_reply_draft(self, trigger: TriggerInfo, text: str) -> None:
        self.shown.append((trigger.inbound_seq, text))


def _routed(tmp_path: Path, callbacks: Any, *payloads: dict[str, Any]) -> None:
    """登记一条序号为 1 的触发，再把几个 reply_stream 事件交给事件路由。"""
    state = SessionState()
    state.register_trigger(TriggerInfo(inbound_seq=1, conversation_key="tg_group:abc", session_id="session", is_dm=False))
    router = EventRouter(SimpleNamespace(), state, callbacks, BotConfig(
        base_url="http://local", workspace_root=tmp_path, conversation_key_prefix="tg_group", entry_node_id=ENTRY,
    ))

    async def run() -> None:
        for seq, payload in enumerate(payloads, start=1):
            await router._receive(Event.from_dict(Event(
                seq=seq, event_id=f"event-{seq}", ts="", run_id="run", session_id="session",
                component="shell", type=EVENT_REPLY_STREAM, payload=payload,
            ).to_dict()))

    try:
        asyncio.run(run())
    finally:
        router._outbound_store.close()


class TestAtTheAdapter:
    def test_the_entry_nodes_reply_is_shown_to_the_adapter(self, tmp_path: Path) -> None:
        callbacks = _Showing()

        _routed(
            tmp_path, callbacks,
            {"node_id": ENTRY, "source_inbound_seq": 1, "text": "你"},
            {"node_id": ENTRY, "source_inbound_seq": 1, "text": "你好"},
        )

        assert callbacks.shown == [(1, "你"), (1, "你好")]

    @pytest.mark.parametrize("payload", [
        {"node_id": "child.worker", "source_inbound_seq": 1, "text": "子节点交给上游的结果"},
        {"node_id": ENTRY, "source_inbound_seq": 7, "text": "那一轮已经结束了"},
        {"node_id": ENTRY, "text": "不知道是哪一轮的"},
    ])
    def test_what_is_not_this_turns_reply_is_not_shown(self, tmp_path: Path, payload: dict[str, Any]) -> None:
        callbacks = _Showing()

        _routed(tmp_path, callbacks, payload)

        assert callbacks.shown == []

    def test_an_adapter_without_the_callback_is_left_alone(self, tmp_path: Path) -> None:
        _routed(tmp_path, SimpleNamespace(), {"node_id": ENTRY, "source_inbound_seq": 1, "text": "你好"})
