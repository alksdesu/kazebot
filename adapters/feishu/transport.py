"""长连接和服务端接口的网络收发，用 aiohttp 实现。"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping

import aiohttp

from .api import REQUEST_TIMEOUT_SEC, HttpFailed, HttpReply, Upload
from .long_connection import ConnectFailed, SocketClosed, handshake_error

ENDPOINT_PATH = "/callback/ws/endpoint"
_HANDSHAKE_STATUS = "handshake-status"
_HANDSHAKE_MESSAGE = "handshake-msg"
_HANDSHAKE_AUTH_CODE = "handshake-autherrcode"
_CONNECT_TIMEOUT_SEC = 15.0
_CLOSED_TYPES = frozenset({aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED})


class _Socket:
    def __init__(self, websocket: aiohttp.ClientWebSocketResponse) -> None:
        self._websocket = websocket

    async def receive(self) -> bytes:
        while True:
            message = await self._websocket.receive()
            if message.type == aiohttp.WSMsgType.BINARY:
                return message.data
            if message.type in _CLOSED_TYPES:
                raise SocketClosed(f"对端关闭了连接（{self._websocket.close_code}）")
            if message.type == aiohttp.WSMsgType.ERROR:
                raise SocketClosed(f"连接出错：{self._websocket.exception()!r}")

    async def send(self, data: bytes) -> None:
        try:
            await self._websocket.send_bytes(data)
        except (ConnectionError, aiohttp.ClientError) as error:
            raise SocketClosed(f"发送失败：{error!r}") from error

    async def close(self) -> None:
        await self._websocket.close()


class AiohttpTransport:
    def __init__(self, session: aiohttp.ClientSession, *, base_url: str, app_id: str, app_secret: str) -> None:
        self._session = session
        self._endpoint_url = base_url.rstrip("/") + ENDPOINT_PATH
        self._credentials = {"AppID": app_id, "AppSecret": app_secret}

    async def fetch_endpoint(self) -> Any:
        try:
            async with self._session.post(
                self._endpoint_url,
                json=self._credentials,
                headers={"locale": "zh"},
                timeout=aiohttp.ClientTimeout(total=_CONNECT_TIMEOUT_SEC),
            ) as response:
                if response.status != 200:
                    raise ConnectFailed(f"取连接地址返回 HTTP {response.status}")
                # 出错时网关回的不一定带 JSON 的 Content-Type。
                return await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            raise ConnectFailed(f"取连接地址失败：{type(error).__name__}") from error

    async def open(self, url: str) -> _Socket:
        try:
            websocket = await asyncio.wait_for(self._session.ws_connect(url), _CONNECT_TIMEOUT_SEC)
        except aiohttp.WSServerHandshakeError as error:
            headers = error.headers or {}
            raise handshake_error(
                headers.get(_HANDSHAKE_STATUS), headers.get(_HANDSHAKE_MESSAGE), headers.get(_HANDSHAKE_AUTH_CODE),
            ) from error
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise ConnectFailed(f"握手失败：{type(error).__name__}") from error
        return _Socket(websocket)


def _query(params: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    """查询参数摊成一对一对的：列表值重复同一个键，布尔值按 JSON 的写法。"""
    pairs: list[tuple[str, str]] = []
    for key, value in (params or {}).items():
        for item in value if isinstance(value, (list, tuple)) else (value,):
            pairs.append((key, str(item).lower() if isinstance(item, bool) else str(item)))
    return pairs


_JSON_HEADERS = {"Content-Type": "application/json; charset=utf-8"}


def _json_bytes(body: Any) -> bytes | None:
    """请求体按 UTF-8 原样发：转成 \\uXXXX 的话一个汉字占六个字节，富文本 30 KB 的上限只够装五千字。"""
    return None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")


def _form(upload: Upload) -> aiohttp.FormData:
    form = aiohttp.FormData()
    for name, value in upload.fields.items():
        form.add_field(name, value)
    form.add_field(upload.file_field, upload.content, filename=upload.file_name, content_type="application/octet-stream")
    return form


class AiohttpHttp:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        upload: Upload | None = None,
        timeout: float = REQUEST_TIMEOUT_SEC,
    ) -> HttpReply:
        try:
            async with self._session.request(
                method,
                url,
                headers={**headers, **({} if upload is not None or body is None else _JSON_HEADERS)},
                params=_query(params),
                data=_form(upload) if upload is not None else _json_bytes(body),
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                return HttpReply(response.status, dict(response.headers), await response.read())
        except aiohttp.ClientConnectorError as error:
            raise HttpFailed(f"连不上飞书：{type(error).__name__}", sent=False) from error
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            # 请求可能已经被平台收下，只是应答没回来。
            raise HttpFailed(f"没等到飞书的应答：{type(error).__name__}", sent=True) from error
