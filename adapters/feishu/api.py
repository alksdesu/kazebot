"""飞书服务端接口的调用：凭证缓存、成败判断、限频与失效凭证的重试。网络收发由 Http 提供。"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Protocol

logger = logging.getLogger(__name__)

FEISHU_BASE_URL = "https://open.feishu.cn"
LARK_BASE_URL = "https://open.larksuite.com"

_TOKEN_PATH = "/open-apis/auth/v3/tenant_access_token/internal"
# 凭证剩余不足半小时平台才肯换新的，留的余量得比这短。
_TOKEN_MARGIN_SEC = 300.0
_TOKEN_FALLBACK_TTL_SEC = 600.0

_OK = 0
_TOKEN_INVALID = 99991663
# 21001 官方的错误码表里没有：平台策略不给这个应用发凭证，哪个接口都调不了。
_APP_BLOCKED = 21001
_RATE_LIMITED = 99991400
_TARGET_THROTTLED = 230020
_IN_FLIGHT = frozenset({230049, 231015})
_PLATFORM_FAULT = frozenset({1500, 1663, 2200})
_TARGET_GONE = frozenset({230002, 234004, 232009})
# 230101 官方的错误码表里没有：租户不让机器人按 open_id 找没聊过的人。
_USER_UNREACHABLE = frozenset({230013, 230053, 230029, 230101})
_SPEECH_DENIED = frozenset({230018, 230035, 230038})
_MISCONFIGURED = frozenset({230006, 234007, 230027, 234009, 99991672, 99991401, 99991403})
_CONTENT_BLOCKED = frozenset({230022, 230028})

_HTTP_TOO_MANY = 429
_HEADER_RATE_RESET = "x-ogw-ratelimit-reset"
_HEADER_LOG_ID = "x-tt-logid"
_HEADER_CONTENT_TYPE = "content-type"
_HEADER_DISPOSITION = "content-disposition"

_MAX_ATTEMPTS = 4
# 平台要等得比这还久，就把限频如实报给调用方，不占着一条回复的发送位干等。
_MAX_RATE_WAIT_SEC = 20.0
_DEFAULT_RATE_WAIT_SEC = 1.0
# 用户和群维度的限速窗口是一秒，响应里不给要等多久。
_TARGET_WAIT_SEC = 1.1
_IN_FLIGHT_WAIT_SEC = 0.5
_BACKOFF_BASE_SEC = 0.5

REQUEST_TIMEOUT_SEC = 15.0
TRANSFER_TIMEOUT_SEC = 120.0

FAULT_RETRY = "retry"
FAULT_TARGET_GONE = "target_gone"
FAULT_USER_UNREACHABLE = "user_unreachable"
FAULT_SPEECH_DENIED = "speech_denied"
FAULT_MISCONFIGURED = "misconfigured"
FAULT_APP_BLOCKED = "app_blocked"
FAULT_CONTENT_BLOCKED = "content_blocked"
FAULT_REJECTED = "rejected"


def fault_of(code: int) -> str:
    """这个错误码属于哪一类：再试有没有用、该怪目标还是怪配置。认不出的都算请求本身不成立。"""
    if code in {_RATE_LIMITED, _TARGET_THROTTLED} or code in _IN_FLIGHT or code in _PLATFORM_FAULT:
        return FAULT_RETRY
    if code in _TARGET_GONE:
        return FAULT_TARGET_GONE
    if code in _USER_UNREACHABLE:
        return FAULT_USER_UNREACHABLE
    if code in _SPEECH_DENIED:
        return FAULT_SPEECH_DENIED
    if code in _MISCONFIGURED:
        return FAULT_MISCONFIGURED
    if code == _APP_BLOCKED:
        return FAULT_APP_BLOCKED
    if code in _CONTENT_BLOCKED:
        return FAULT_CONTENT_BLOCKED
    return FAULT_REJECTED


class ApiError(Exception):
    """平台明确答了失败。code 是业务错误码，log_id 是找官方排查的凭据。"""

    def __init__(self, code: int, message: str, *, status: int = 0, log_id: str = "", retry_after: float | None = None) -> None:
        super().__init__(f"飞书接口返回 {code}：{message}" + (f"（log_id {log_id}）" if log_id else ""))
        self.code = code
        self.message = message
        self.status = status
        self.log_id = log_id
        self.retry_after = retry_after

    @property
    def fault(self) -> str:
        return fault_of(self.code)


class HttpFailed(Exception):
    """请求没有得到应答。sent 为假是肯定没到平台；为真是可能已经被收下，只是应答没回来。"""

    def __init__(self, message: str, *, sent: bool) -> None:
        super().__init__(message)
        self.sent = sent


class MalformedReply(Exception):
    """平台答了，但答的不是约定的 JSON。"""


@dataclass(frozen=True)
class Upload:
    """一次 multipart 上传：几个文本字段加一个文件。"""

    fields: Mapping[str, str]
    file_field: str
    file_name: str
    content: bytes


@dataclass(frozen=True)
class HttpReply:
    status: int
    headers: Mapping[str, str]
    body: bytes

    def header(self, name: str) -> str:
        wanted = name.lower()
        return next((str(value) for key, value in self.headers.items() if key.lower() == wanted), "")


@dataclass(frozen=True)
class Download:
    content: bytes
    content_type: str = ""
    disposition: str = ""


class Http(Protocol):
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
        """连不上、超时、连接中断抛 HttpFailed；有应答就原样返回，不看状态码。"""


def _json_object(reply: HttpReply) -> dict[str, Any]:
    try:
        parsed = json.loads(reply.body)
    except ValueError as error:
        raise MalformedReply(f"HTTP {reply.status} 的应答不是 JSON") from error
    if not isinstance(parsed, dict):
        raise MalformedReply(f"HTTP {reply.status} 的应答不是 JSON 对象")
    return parsed


def _code_of(document: Mapping[str, Any]) -> int:
    code = document.get("code")
    if isinstance(code, bool) or not isinstance(code, int):
        raise MalformedReply("应答里没有 code")
    return code


def _is_failure(reply: HttpReply) -> bool:
    """这份应答是不是平台的失败说明。下载成功时应答体是文件本身，而文件自己也可能是一段 JSON。"""
    if "json" not in reply.header(_HEADER_CONTENT_TYPE).lower():
        return False
    try:
        document = _json_object(reply)
        return _code_of(document) != _OK and "msg" in document
    except MalformedReply:
        return False


def _seconds(text: str) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return value if value >= 0 else None


def _error(document: Mapping[str, Any], reply: HttpReply, code: int) -> ApiError:
    detail = document.get("error")
    log_id = reply.header(_HEADER_LOG_ID) or str((detail.get("log_id") if isinstance(detail, dict) else "") or "")
    return ApiError(
        code,
        str(document.get("msg") or ""),
        status=reply.status,
        log_id=log_id,
        retry_after=_seconds(reply.header(_HEADER_RATE_RESET)),
    )


@dataclass
class _Issued:
    token: str
    expires_at: float


class TenantToken:
    """tenant_access_token 的缓存：快到期才重取，几个请求同时要也只取一次。"""

    def __init__(self, fetch: Callable[[], Awaitable[tuple[str, float]]], *, clock: Callable[[], float] = time.monotonic) -> None:
        self._fetch = fetch
        self._clock = clock
        self._lock = asyncio.Lock()
        self._issued: _Issued | None = None

    async def get(self) -> str:
        issued = self._issued
        if issued is not None and issued.expires_at > self._clock():
            return issued.token
        async with self._lock:
            issued = self._issued
            if issued is None or issued.expires_at <= self._clock():
                token, ttl = await self._fetch()
                issued = self._issued = _Issued(token, self._clock() + max(ttl - _TOKEN_MARGIN_SEC, 0.0))
            return issued.token

    def discard(self, token: str) -> None:
        """平台说这个凭证失效了。只丢正是它的那一个：晚到的失效通知不该把刚取的新凭证也丢掉。"""
        if self._issued is not None and self._issued.token == token:
            self._issued = None


@dataclass
class _Attempts:
    left: int = _MAX_ATTEMPTS
    reauthorized: bool = False
    failures: int = 0

    def backoff(self) -> float:
        self.failures += 1
        return _BACKOFF_BASE_SEC * (2 ** (self.failures - 1))


@dataclass(frozen=True)
class _Sent:
    reply: HttpReply
    # 这次请求带出去的凭证：平台说它失效时要丢的是它，不是此刻缓存里的那个。
    token: str


class FeishuApi:
    """带凭证调用服务端接口。成败只看应答体里的 code；该等的等、该换凭证的换，其余原样抛给调用方。"""

    def __init__(
        self,
        http: Http,
        *,
        app_id: str,
        app_secret: str,
        base_url: str = FEISHU_BASE_URL,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http
        self._credentials = {"app_id": app_id, "app_secret": app_secret}
        self._base_url = base_url.rstrip("/")
        self._sleep = sleep
        self._token = TenantToken(self._fetch_token, clock=clock)

    async def _fetch_token(self) -> tuple[str, float]:
        reply = await self._http.request(
            "POST", self._base_url + _TOKEN_PATH, headers={}, body=self._credentials,
        )
        document = _json_object(reply)
        code = _code_of(document)
        if code != _OK:
            raise _error(document, reply, code)
        token = str(document.get("tenant_access_token") or "")
        if not token:
            raise MalformedReply("取凭证的应答里没有 tenant_access_token")
        expire = document.get("expire")
        ttl = float(expire) if isinstance(expire, (int, float)) and not isinstance(expire, bool) else _TOKEN_FALLBACK_TTL_SEC
        return token, ttl

    async def call(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        upload: Upload | None = None,
        flat: bool = False,
        timeout: float = REQUEST_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        """调一个接口，返回应答的 data；flat 的接口没有 data 这一层，整个应答体给回去。失败抛 ApiError 或 HttpFailed。"""
        attempts = _Attempts()
        while True:
            sent = await self._send(attempts, method, path, params=params, body=body, upload=upload, timeout=timeout)
            document = await self._settled(attempts, sent) if sent is not None else None
            if document is None:
                continue
            if flat:
                return document
            data = document.get("data")
            return data if isinstance(data, dict) else {}

    async def download(
        self, path: str, *, params: Mapping[str, Any] | None = None, headers: Mapping[str, str] | None = None,
    ) -> Download:
        """取一份二进制资源。成功时应答体就是内容本身，失败时才是带 code 的 JSON。"""
        attempts = _Attempts()
        while True:
            sent = await self._send(
                attempts, "GET", path, params=params, extra_headers=headers, timeout=TRANSFER_TIMEOUT_SEC,
            )
            if sent is None:
                continue
            reply = sent.reply
            if 200 <= reply.status < 300 and not _is_failure(reply):
                return Download(reply.body, reply.header(_HEADER_CONTENT_TYPE), reply.header(_HEADER_DISPOSITION))
            if await self._settled(attempts, sent) is not None:
                raise MalformedReply("下载的应答是一段成功的 JSON，不是文件内容")

    async def _send(
        self,
        attempts: _Attempts,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        body: Any = None,
        upload: Upload | None = None,
        extra_headers: Mapping[str, str] | None = None,
        timeout: float,
    ) -> _Sent | None:
        """发一次。连不上、没等到应答而还有次数时退避后返回 None，让调用方再来。"""
        attempts.left -= 1
        try:
            token = await self._token.get()
            reply = await self._http.request(
                method,
                self._base_url + path,
                headers={**(extra_headers or {}), "Authorization": f"Bearer {token}"},
                params=params,
                body=body,
                upload=upload,
                timeout=timeout,
            )
        except HttpFailed:
            if attempts.left <= 0:
                raise
            await self._sleep(attempts.backoff())
            return None
        return _Sent(reply, token)

    async def _settled(self, attempts: _Attempts, sent: _Sent) -> dict[str, Any] | None:
        """看一份应答成没成。成了给应答体；该重试的等够时间后返回 None；其余抛 ApiError。"""
        reply = sent.reply
        try:
            document = _json_object(reply)
            code = _code_of(document)
        except MalformedReply:
            # 网关自己出错时答的是 HTML。
            if reply.status < 500 and reply.status != _HTTP_TOO_MANY:
                raise
            document, code = {"msg": f"HTTP {reply.status}"}, (_RATE_LIMITED if reply.status == _HTTP_TOO_MANY else -reply.status)
        if code == _OK:
            return document
        error = _error(document, reply, code)
        if code == _TOKEN_INVALID and not attempts.reauthorized:
            attempts.reauthorized = True
            # 换凭证不算一次失败的尝试。
            attempts.left += 1
            self._token.discard(sent.token)
            return None
        wait = self._retry_wait(attempts, error)
        if wait is None or attempts.left <= 0:
            raise error
        logger.info("feishu api %s, retrying in %.1fs", error.code, wait)
        await self._sleep(wait)
        return None

    def _retry_wait(self, attempts: _Attempts, error: ApiError) -> float | None:
        """这个失败要等多久再试；不该重试的给 None。"""
        if error.code == _RATE_LIMITED:
            wait = error.retry_after if error.retry_after is not None else _DEFAULT_RATE_WAIT_SEC
            return wait if wait <= _MAX_RATE_WAIT_SEC else None
        if error.code == _TARGET_THROTTLED:
            return _TARGET_WAIT_SEC
        if error.code in _IN_FLIGHT:
            return _IN_FLIGHT_WAIT_SEC
        if error.code in _PLATFORM_FAULT or error.status >= 500:
            return attempts.backoff()
        return None
