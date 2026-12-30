"""长连接的协议逻辑：取地址、心跳、分片重组、应答、断线重连。网络收发由 Transport 提供。"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import time
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Mapping, Protocol
from urllib.parse import parse_qs, urlsplit

from .frame import (
    CONTROL,
    DATA,
    HEADER_ELAPSED,
    HEADER_MESSAGE_ID,
    HEADER_SEQ,
    HEADER_SUM,
    HEADER_TRACE_ID,
    HEADER_TYPE,
    TYPE_EVENT,
    TYPE_PING,
    TYPE_PONG,
    Frame,
    FrameError,
    decode,
    encode,
)

logger = logging.getLogger(__name__)

_ENDPOINT_OK = 0
_ENDPOINT_RETRYABLE = frozenset({1, 1000040343})
_HANDSHAKE_FORBIDDEN = 403
_HANDSHAKE_AUTH_FAILED = 514
_CONNECTION_LIMIT_REACHED = 1000040350
_QUERY_SERVICE_ID = "service_id"
_QUERY_CONNECTION_ID = "device_id"

_REPLY_OK = 200
_REPLY_FAILED = 500
_FRAGMENT_TTL_SEC = 5.0
# 连续这么多个心跳周期一帧都没收到，就当连接已经半开。
_SILENT_PINGS = 2


class ConnectFailed(Exception):
    """这次没连上，隔一会儿再试可能成功。"""


class ConnectRefused(Exception):
    """平台明确拒绝了连接，照原样再试也不会成功。"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{message}（{code}）" if message else str(code))
        self.code = code


class SocketClosed(Exception):
    """连接已经断开，收发都不再可能。"""


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _positive(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _non_negative(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number >= 0 else None


def _whole(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


_SETTING_SOURCES: Mapping[str, tuple[str, Callable[[Any], Any]]] = {
    "ping_interval": ("PingInterval", _positive),
    "reconnect_interval": ("ReconnectInterval", _positive),
    "reconnect_jitter": ("ReconnectNonce", _non_negative),
    "reconnect_limit": ("ReconnectCount", _whole),
}


@dataclass(frozen=True)
class LinkSettings:
    """心跳与重连的节奏，单位秒。本地值只在服务端没给时用。"""

    ping_interval: float = 120.0
    reconnect_interval: float = 120.0
    reconnect_jitter: float = 30.0
    # 负数不设上限。
    reconnect_limit: int = -1

    def updated(self, raw: Any) -> "LinkSettings":
        """服务端下发的参数盖过现有值；没给的、读不懂的保持原样。"""
        if not isinstance(raw, Mapping):
            return self
        accepted = {
            name: value
            for name, (key, accept) in _SETTING_SOURCES.items()
            if (value := accept(raw.get(key))) is not None
        }
        return replace(self, **accepted)


@dataclass(frozen=True)
class Endpoint:
    url: str
    service_id: int
    connection_id: str
    settings: Any = None


def parse_endpoint(response: Any) -> Endpoint:
    """取地址接口的响应。失败按能不能重试分成 ConnectFailed 和 ConnectRefused。"""
    if not isinstance(response, Mapping):
        raise ConnectFailed("取连接地址的响应不是对象")
    code = _whole(response.get("code"))
    message = str(response.get("msg") or "")
    if code is None:
        raise ConnectFailed("取连接地址的响应里没有 code")
    if code in _ENDPOINT_RETRYABLE:
        raise ConnectFailed(f"取连接地址失败：{message or code}")
    if code != _ENDPOINT_OK:
        raise ConnectRefused(code, message)
    data = response.get("data")
    url = str(data.get("URL") or "") if isinstance(data, Mapping) else ""
    parts = urlsplit(url)
    if parts.scheme not in ("ws", "wss") or not parts.netloc:
        raise ConnectFailed("取连接地址的响应里没有可用的地址")
    query = parse_qs(parts.query)
    try:
        service_id = int(query[_QUERY_SERVICE_ID][0])
    except (KeyError, ValueError) as error:
        raise ConnectFailed("连接地址里没有 service_id") from error
    return Endpoint(
        url=url,
        service_id=service_id,
        connection_id=query.get(_QUERY_CONNECTION_ID, [""])[0],
        settings=data.get("ClientConfig"),
    )


def _as_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def handshake_error(status: Any, message: Any, auth_code: Any) -> Exception:
    """握手被拒时响应头里的状态、说明和鉴权细分码，换成对应的异常。"""
    code = _as_int(status)
    text = str(message or "").strip()
    limit_reached = code == _HANDSHAKE_AUTH_FAILED and _as_int(auth_code) == _CONNECTION_LIMIT_REACHED
    if code is not None and (code == _HANDSHAKE_FORBIDDEN or limit_reached):
        return ConnectRefused(code, text)
    return ConnectFailed(f"握手被拒：{text or code or '没有说明'}")


class Reassembler:
    """把分片到达的载荷攒齐。没攒齐的只留一小会儿：对端不会单独补发某一片。"""

    def __init__(self, *, ttl: float = _FRAGMENT_TTL_SEC, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl
        self._clock = clock
        self._pending: dict[str, tuple[float, list[bytes | None]]] = {}

    def add(self, message_id: str, total: int, index: int, part: bytes) -> bytes | None:
        now = self._clock()
        self._pending = {key: entry for key, entry in self._pending.items() if entry[0] > now}
        if total <= 1:
            return part
        if not 0 <= index < total:
            raise FrameError(f"分片序号 {index} 不在 0 到 {total - 1} 之间")
        _, parts = self._pending.get(message_id, (0.0, []))
        if len(parts) != total:
            parts = [None] * total
        parts[index] = part
        if any(piece is None for piece in parts):
            self._pending[message_id] = (now + self._ttl, parts)
            return None
        self._pending.pop(message_id, None)
        return b"".join(piece for piece in parts if piece is not None)


class Socket(Protocol):
    async def receive(self) -> bytes:
        """下一条二进制消息。连接断开时抛 SocketClosed。"""

    async def send(self, data: bytes) -> None:
        """发一条二进制消息。连接断开时抛 SocketClosed。"""

    async def close(self) -> None: ...


class Transport(Protocol):
    async def fetch_endpoint(self) -> Any:
        """取地址接口的响应体。网络不通或状态码不对时抛 ConnectFailed。"""

    async def open(self, url: str) -> Socket:
        """握手。被拒时抛 handshake_error 给出的异常，网络不通时抛 ConnectFailed。"""


# 入参是事件的整个信封；返回 None 表示只确认收到，返回对象则作为回调的应答内容带回去。
EventHandler = Callable[[Mapping[str, Any]], Awaitable[Any]]
_Send = Callable[[Frame], Awaitable[None]]


class LongConnection:
    def __init__(
        self,
        transport: Transport,
        handler: EventHandler,
        *,
        reply_budget: float = 2.5,
        silence_grace: float = 10.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._transport = transport
        self._handler = handler
        # 平台等应答只等 3 秒，超过就重推；留出网络往返的余量。
        self._reply_budget = reply_budget
        self._silence_grace = silence_grace
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter
        self._settings = LinkSettings()
        self._connected = False
        self._connection_id = ""

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def connection_id(self) -> str:
        return self._connection_id

    @property
    def settings(self) -> LinkSettings:
        return self._settings

    async def run(self) -> None:
        """一直连着收；断了按服务端给的节奏重连。被平台拒绝或重连次数用完时抛出。"""
        failures = 0
        while True:
            try:
                endpoint = parse_endpoint(await self._transport.fetch_endpoint())
                self._settings = self._settings.updated(endpoint.settings)
                socket = await self._transport.open(endpoint.url)
            except ConnectFailed as error:
                failures += 1
                if 0 <= self._settings.reconnect_limit < failures:
                    raise
                logger.warning("feishu long connection attempt %d failed: %s", failures, error)
                await self._sleep(self._settings.reconnect_interval)
                continue
            failures = 0
            self._connected = True
            self._connection_id = endpoint.connection_id
            logger.info("feishu long connection established: connection=%s", self._connection_id)
            try:
                reason = await self._serve(socket, endpoint.service_id)
            finally:
                self._connected = False
                self._connection_id = ""
                await _close_quietly(socket)
            logger.warning("feishu long connection lost: %s", reason)
            # 服务端重启时所有客户端同时断开，错开回来的时刻。
            await self._sleep(self._jitter() * self._settings.reconnect_jitter)

    async def _serve(self, socket: Socket, service_id: int) -> str:
        """收到连接断开为止，返回断开的原因。"""
        send_lock = asyncio.Lock()

        async def send(frame: Frame) -> None:
            async with send_lock:
                await socket.send(encode(frame))

        fragments = Reassembler(clock=self._clock)
        workers: set[asyncio.Task[None]] = set()
        pinger = asyncio.create_task(self._ping_forever(send, service_id))
        try:
            while True:
                silence = self._settings.ping_interval * _SILENT_PINGS + self._silence_grace
                try:
                    data = await asyncio.wait_for(socket.receive(), silence)
                except asyncio.TimeoutError:
                    return f"{silence:.0f} 秒没有收到任何帧"
                except SocketClosed as error:
                    return str(error) or "连接关闭"
                try:
                    frame = decode(data)
                except FrameError as error:
                    logger.warning("feishu long connection dropped an undecodable frame: %s", error)
                    continue
                if frame.method == CONTROL:
                    self._on_control(frame)
                elif frame.method == DATA:
                    payload = self._complete_payload(frame, fragments)
                    if payload is not None:
                        worker = asyncio.create_task(self._dispatch(send, frame, payload))
                        workers.add(worker)
                        worker.add_done_callback(workers.discard)
        finally:
            running = (pinger, *workers)
            for task in running:
                task.cancel()
            for outcome in await asyncio.gather(*running, return_exceptions=True):
                if isinstance(outcome, Exception):
                    logger.error("feishu long connection task failed", exc_info=outcome)

    async def _ping_forever(self, send: _Send, service_id: int) -> None:
        ping = Frame(method=CONTROL, service=service_id, headers=((HEADER_TYPE, TYPE_PING),))
        while True:
            try:
                await send(ping)
            except SocketClosed:
                return
            await self._sleep(self._settings.ping_interval)

    def _on_control(self, frame: Frame) -> None:
        if frame.header(HEADER_TYPE) != TYPE_PONG or not frame.payload:
            return
        try:
            self._settings = self._settings.updated(json.loads(frame.payload))
        except ValueError:
            logger.warning("feishu long connection got a pong with unreadable settings")

    def _complete_payload(self, frame: Frame, fragments: Reassembler) -> bytes | None:
        kind = frame.header(HEADER_TYPE)
        if kind != TYPE_EVENT:
            logger.debug("feishu long connection ignored a %r data frame", kind)
            return None
        try:
            total = int(frame.header(HEADER_SUM) or 1)
            index = int(frame.header(HEADER_SEQ) or 0)
            return fragments.add(frame.header(HEADER_MESSAGE_ID), total, index, frame.payload or b"")
        except ValueError as error:
            logger.warning("feishu long connection dropped a malformed fragment: %s", error)
            return None

    async def _dispatch(self, send: _Send, frame: Frame, payload: bytes) -> None:
        started = self._clock()
        reply: dict[str, Any] = {"code": _REPLY_OK}
        try:
            result = await asyncio.wait_for(self._handler(json.loads(payload)), self._reply_budget)
            if result is not None:
                body = json.dumps(result, ensure_ascii=False).encode("utf-8")
                reply["data"] = base64.b64encode(body).decode("ascii")
        except Exception:
            logger.exception(
                "feishu event handler failed: message_id=%s trace_id=%s",
                frame.header(HEADER_MESSAGE_ID), frame.header(HEADER_TRACE_ID),
            )
            reply = {"code": _REPLY_FAILED}
        elapsed_ms = int((self._clock() - started) * 1000)
        answer = replace(
            frame,
            headers=frame.headers + ((HEADER_ELAPSED, str(elapsed_ms)),),
            payload=json.dumps(reply).encode("utf-8"),
        )
        try:
            await send(answer)
        except SocketClosed:
            logger.warning(
                "feishu event reply was not delivered, expect a redelivery: message_id=%s",
                frame.header(HEADER_MESSAGE_ID),
            )


async def _close_quietly(socket: Socket) -> None:
    try:
        await socket.close()
    except Exception:
        logger.debug("closing the feishu long connection failed", exc_info=True)
