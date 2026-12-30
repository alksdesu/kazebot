"""飞书长连接的协议逻辑：地址与握手的失败分类、分片重组、心跳、应答、断线重连。网络用替身。"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import sys
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters.feishu.frame import (  # noqa: E402
    CONTROL,
    DATA,
    HEADER_ELAPSED,
    HEADER_MESSAGE_ID,
    HEADER_SEQ,
    HEADER_SUM,
    HEADER_TRACE_ID,
    HEADER_TYPE,
    TYPE_CARD,
    TYPE_EVENT,
    TYPE_PING,
    TYPE_PONG,
    Frame,
    FrameError,
    decode,
    encode,
)
from adapters.feishu.long_connection import (  # noqa: E402
    ConnectFailed,
    ConnectRefused,
    LinkSettings,
    LongConnection,
    Reassembler,
    SocketClosed,
    handshake_error,
    parse_endpoint,
)

_SERVICE_ID = 42
_PING_INTERVAL = 30
_RECONNECT_INTERVAL = 7
_RECONNECT_JITTER = 4
_FOREIGN_FIELDS = bytes([0x78, 0x01])


def _endpoint(**config: Any) -> dict[str, Any]:
    return {
        "code": 0,
        "data": {
            "URL": f"wss://example.invalid/ws?device_id=conn-1&service_id={_SERVICE_ID}",
            "ClientConfig": {
                "PingInterval": _PING_INTERVAL,
                "ReconnectInterval": _RECONNECT_INTERVAL,
                "ReconnectNonce": _RECONNECT_JITTER,
                "ReconnectCount": -1,
                **config,
            },
        },
    }


def _event(payload: bytes, *, message_id: str = "m-1", total: int = 1, index: int = 0, kind: str = TYPE_EVENT) -> Frame:
    return Frame(
        method=DATA,
        service=_SERVICE_ID,
        seq_id=9,
        log_id=3,
        headers=(
            (HEADER_TYPE, kind),
            (HEADER_MESSAGE_ID, message_id),
            (HEADER_SUM, str(total)),
            (HEADER_SEQ, str(index)),
            (HEADER_TRACE_ID, "t-1"),
        ),
        payload=payload,
        unknown=_FOREIGN_FIELDS,
    )


class _Socket:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[Frame] = []
        self.closed = False

    async def receive(self) -> bytes:
        item = await self.incoming.get()
        if isinstance(item, Exception):
            raise item
        return item

    async def send(self, data: bytes) -> None:
        self.sent.append(decode(data))

    async def close(self) -> None:
        self.closed = True

    def deliver(self, frame: Frame) -> None:
        self.incoming.put_nowait(encode(frame))

    def replies(self) -> list[Frame]:
        return [frame for frame in self.sent if frame.method == DATA]


class _Transport:
    """按顺序给出取地址的结果，用完以后一直挂着不返回。"""

    def __init__(self, *responses: Any) -> None:
        self._responses = list(responses)
        self.sockets: list[_Socket] = []
        self.fetches = 0

    async def fetch_endpoint(self) -> Any:
        self.fetches += 1
        if not self._responses:
            await asyncio.Future()
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def open(self, url: str) -> _Socket:
        socket = _Socket()
        self.sockets.append(socket)
        return socket


class _Naps:
    """替身 sleep：指定时长的那几种一直挂着（心跳间隔），其余记下时长立刻醒。"""

    def __init__(self, *held: float) -> None:
        self.taken: list[float] = []
        self._held = set(held)

    async def __call__(self, seconds: float) -> None:
        self.taken.append(seconds)
        if seconds in self._held:
            await asyncio.Future()
        await asyncio.sleep(0)


async def _until(condition: Callable[[], Any]) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 2.0
    while not condition():
        if loop.time() > deadline:
            raise AssertionError("condition was never met")
        await asyncio.sleep(0.001)


@contextlib.asynccontextmanager
async def _running(connection: LongConnection) -> AsyncIterator["asyncio.Task[None]"]:
    task = asyncio.create_task(connection.run())
    try:
        yield task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


class _Link:
    """一条接在替身网络上的长连接，记下处理函数收到的事件。"""

    def __init__(self, *responses: Any, answer: Any = None, **options: Any) -> None:
        self.seen: list[Any] = []
        self.answer = answer
        self.transport = _Transport(*(responses or (_endpoint(),)))
        self.naps = _Naps(_PING_INTERVAL)
        self.connection = LongConnection(
            self.transport, self._handle, sleep=self.naps, jitter=lambda: 0.5, **options,
        )

    async def _handle(self, envelope: Any) -> Any:
        self.seen.append(envelope)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    async def socket(self, index: int = 0) -> _Socket:
        await _until(lambda: len(self.transport.sockets) > index)
        return self.transport.sockets[index]


def test_endpoint_is_parsed_with_its_ids_and_settings() -> None:
    endpoint = parse_endpoint(_endpoint())

    assert endpoint.url.startswith("wss://example.invalid/ws?")
    assert (endpoint.service_id, endpoint.connection_id) == (_SERVICE_ID, "conn-1")
    assert endpoint.settings["PingInterval"] == _PING_INTERVAL


@pytest.mark.parametrize("code", [1, 1000040343])
def test_busy_endpoint_can_be_retried(code: int) -> None:
    with pytest.raises(ConnectFailed):
        parse_endpoint({"code": code, "msg": "system busy"})


@pytest.mark.parametrize("code", [1000040344, 1000040350, 403, 10014])
def test_rejected_endpoint_is_final_and_keeps_the_code(code: int) -> None:
    with pytest.raises(ConnectRefused) as raised:
        parse_endpoint({"code": code, "msg": "app secret invalid"})

    assert raised.value.code == code
    assert "app secret invalid" in str(raised.value)


@pytest.mark.parametrize(
    "response",
    [
        pytest.param("oops", id="not-an-object"),
        pytest.param({"msg": "no code"}, id="no-code"),
        pytest.param({"code": 0}, id="no-data"),
        pytest.param({"code": 0, "data": {"URL": "https://example.invalid/?service_id=1"}}, id="not-websocket"),
        pytest.param({"code": 0, "data": {"URL": "wss://example.invalid/ws?device_id=x"}}, id="no-service-id"),
        pytest.param({"code": 0, "data": {"URL": "wss://example.invalid/ws?service_id=abc"}}, id="bad-service-id"),
    ],
)
def test_endpoint_without_a_usable_address_can_be_retried(response: Any) -> None:
    with pytest.raises(ConnectFailed):
        parse_endpoint(response)


@pytest.mark.parametrize(
    ("status", "auth_code", "expected"),
    [
        ("403", None, ConnectRefused),
        ("514", "1000040350", ConnectRefused),
        ("514", "1000040343", ConnectFailed),
        ("514", None, ConnectFailed),
        ("500", None, ConnectFailed),
        (None, None, ConnectFailed),
    ],
)
def test_handshake_rejection_is_final_only_when_retrying_cannot_help(status: Any, auth_code: Any, expected: type) -> None:
    assert type(handshake_error(status, "denied", auth_code)) is expected


def test_link_settings_take_server_values_and_ignore_nonsense() -> None:
    settings = LinkSettings().updated(
        {"PingInterval": 30, "ReconnectInterval": "soon", "ReconnectNonce": 0, "ReconnectCount": 3},
    )

    assert settings == LinkSettings(ping_interval=30, reconnect_interval=120, reconnect_jitter=0, reconnect_limit=3)
    assert settings.updated({"PingInterval": 0, "ReconnectInterval": -5, "ReconnectCount": True}) == settings
    assert settings.updated("not a mapping") == settings


def test_single_part_payload_passes_straight_through() -> None:
    assert Reassembler().add("m", 1, 0, b"whole") == b"whole"


def test_parts_are_joined_in_order_whatever_the_arrival_order() -> None:
    fragments = Reassembler()

    assert fragments.add("m", 3, 2, b"C") is None
    assert fragments.add("m", 3, 0, b"A") is None
    assert fragments.add("m", 3, 1, b"B") == b"ABC"
    assert fragments.add("m", 3, 0, b"A") is None


def test_stale_parts_are_forgotten() -> None:
    now = [100.0]
    fragments = Reassembler(ttl=5.0, clock=lambda: now[0])

    assert fragments.add("m", 2, 0, b"A") is None
    now[0] += 5.1

    assert fragments.add("m", 2, 1, b"B") is None


def test_part_index_outside_the_declared_total_is_rejected() -> None:
    with pytest.raises(FrameError):
        Reassembler().add("m", 2, 2, b"x")


def test_ping_goes_out_on_connect_with_the_service_id() -> None:
    async def scenario() -> None:
        link = _Link()
        async with _running(link.connection):
            socket = await link.socket()
            await _until(lambda: socket.sent)

            ping = socket.sent[0]
            assert (ping.method, ping.service, ping.headers) == (CONTROL, _SERVICE_ID, ((HEADER_TYPE, TYPE_PING),))
            assert link.connection.connected
            assert link.connection.connection_id == "conn-1"

    asyncio.run(scenario())


def test_pong_settings_replace_the_current_ones() -> None:
    async def scenario() -> None:
        link = _Link()
        async with _running(link.connection):
            socket = await link.socket()
            socket.deliver(Frame(method=CONTROL, headers=((HEADER_TYPE, TYPE_PONG),), payload=b'{"PingInterval": 45}'))
            await _until(lambda: link.connection.settings.ping_interval == 45)

            assert link.connection.settings.reconnect_interval == _RECONNECT_INTERVAL

    asyncio.run(scenario())


def test_event_is_handled_and_acknowledged_on_the_same_frame() -> None:
    async def scenario() -> None:
        link = _Link()
        incoming = _event('{"header":{"event_id":"e-1"},"event":{"名字":"值"}}'.encode("utf-8"))
        async with _running(link.connection):
            socket = await link.socket()
            socket.deliver(incoming)
            await _until(socket.replies)

            reply = socket.replies()[0]
            assert link.seen == [{"header": {"event_id": "e-1"}, "event": {"名字": "值"}}]
            assert json.loads(reply.payload or b"") == {"code": 200}
            assert reply.headers[:-1] == incoming.headers
            assert reply.headers[-1][0] == HEADER_ELAPSED and reply.headers[-1][1].isdigit()
            assert (reply.seq_id, reply.log_id, reply.service, reply.unknown) == (9, 3, _SERVICE_ID, _FOREIGN_FIELDS)

    asyncio.run(scenario())


def test_callback_answer_travels_back_base64_encoded() -> None:
    async def scenario() -> None:
        answer = {"toast": {"type": "success", "content": "已处理"}}
        link = _Link(answer=answer)
        async with _running(link.connection):
            socket = await link.socket()
            socket.deliver(_event(b"{}"))
            await _until(socket.replies)

            reply = json.loads(socket.replies()[0].payload or b"")
            assert reply["code"] == 200
            assert json.loads(base64.b64decode(reply["data"])) == answer

    asyncio.run(scenario())


def test_handler_failure_is_reported_so_the_event_comes_again() -> None:
    async def scenario() -> None:
        link = _Link(answer=RuntimeError("boom"))
        async with _running(link.connection):
            socket = await link.socket()
            socket.deliver(_event(b"{}"))
            await _until(socket.replies)

            assert json.loads(socket.replies()[0].payload or b"") == {"code": 500}

    asyncio.run(scenario())


def test_handler_overrunning_the_reply_budget_is_reported_as_failure() -> None:
    async def scenario() -> None:
        async def slow(envelope: Any) -> None:
            await asyncio.sleep(5)

        transport = _Transport(_endpoint())
        connection = LongConnection(transport, slow, reply_budget=0.01, sleep=_Naps(_PING_INTERVAL))
        async with _running(connection):
            await _until(lambda: transport.sockets)
            socket = transport.sockets[0]
            socket.deliver(_event(b"{}"))
            await _until(socket.replies)

            assert json.loads(socket.replies()[0].payload or b"") == {"code": 500}

    asyncio.run(scenario())


def test_fragments_reach_the_handler_once_as_one_payload() -> None:
    async def scenario() -> None:
        link = _Link()
        async with _running(link.connection):
            socket = await link.socket()
            socket.deliver(_event(b'"tail"}', total=2, index=1))
            socket.deliver(_event(b'{"part":', total=2, index=0))
            await _until(socket.replies)

            assert link.seen == [{"part": "tail"}]
            assert len(socket.replies()) == 1

    asyncio.run(scenario())


def test_card_frames_are_left_unanswered() -> None:
    async def scenario() -> None:
        link = _Link()
        async with _running(link.connection):
            socket = await link.socket()
            socket.deliver(_event(b'{"legacy":true}', kind=TYPE_CARD))
            socket.deliver(_event(b'{"after":true}', message_id="m-2"))
            await _until(socket.replies)

            assert link.seen == [{"after": True}]
            assert [reply.header(HEADER_MESSAGE_ID) for reply in socket.replies()] == ["m-2"]

    asyncio.run(scenario())


def test_undecodable_frame_does_not_break_the_connection() -> None:
    async def scenario() -> None:
        link = _Link()
        async with _running(link.connection):
            socket = await link.socket()
            socket.incoming.put_nowait(b"\xff\xff\xff")
            socket.deliver(_event(b'{"ok":true}'))
            await _until(socket.replies)

            assert link.seen == [{"ok": True}]
            assert link.transport.fetches == 1

    asyncio.run(scenario())


def test_reconnects_with_a_fresh_address_after_the_socket_closes() -> None:
    async def scenario() -> None:
        link = _Link(_endpoint(), _endpoint())
        async with _running(link.connection):
            first = await link.socket()
            first.incoming.put_nowait(SocketClosed("gone"))
            second = await link.socket(1)
            await _until(lambda: second.sent)

            assert first.closed
            assert link.transport.fetches == 2
            assert link.naps.taken.count(0.5 * _RECONNECT_JITTER) == 1
            assert link.connection.connected

    asyncio.run(scenario())


def test_failed_attempts_wait_then_give_up_at_the_server_limit() -> None:
    async def scenario() -> None:
        link = _Link(_endpoint(ReconnectCount=1), ConnectFailed("down"), ConnectFailed("still down"))
        async with _running(link.connection) as task:
            socket = await link.socket()
            socket.incoming.put_nowait(SocketClosed("gone"))

            with pytest.raises(ConnectFailed, match="still down"):
                await asyncio.wait_for(asyncio.shield(task), 2.0)

            assert link.transport.fetches == 3
            assert link.naps.taken == [_PING_INTERVAL, 0.5 * _RECONNECT_JITTER, _RECONNECT_INTERVAL]
            assert not link.connection.connected

    asyncio.run(scenario())


def test_refusal_ends_the_connection_without_another_attempt() -> None:
    async def scenario() -> None:
        link = _Link({"code": 1000040350, "msg": "too many connections"})

        with pytest.raises(ConnectRefused) as raised:
            await asyncio.wait_for(link.connection.run(), 2.0)

        assert raised.value.code == 1000040350
        assert link.transport.fetches == 1

    asyncio.run(scenario())


def test_silence_is_treated_as_a_dead_connection() -> None:
    async def scenario() -> None:
        quick_ping = 0.01
        transport = _Transport(_endpoint(PingInterval=quick_ping, ReconnectNonce=0), _endpoint())
        connection = LongConnection(
            transport, _ignore, silence_grace=0.01, sleep=_Naps(quick_ping, _PING_INTERVAL),
        )
        async with _running(connection):
            await _until(lambda: len(transport.sockets) == 2)

            assert transport.sockets[0].closed
            assert transport.fetches == 2

    asyncio.run(scenario())


async def _ignore(envelope: Any) -> None:
    return None
