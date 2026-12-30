"""模型还在写的时候，认出它正写给用户的那段话，按节奏报给 supervisor。

回答在 finish 或 ask 调用的 text 参数里：json 方式下这次调用夹在正文流中间，原生方式下是工具参数的增量。
"""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any, Callable, Mapping

from .tool_format import JsonToolFormatter

if TYPE_CHECKING:
    from ..context import RunContext

logger = logging.getLogger(__name__)

EVENT_REPLY_STREAM = "reply_stream"
# 结束这一轮、把 text 交给用户的两个动作。reply 是中途的一句，另有投递，不算。
REPLY_TOOLS = frozenset({"finish", "ask"})
_ARGS_DELTA = "tool_call_args_delta"
_OPEN_TAG = JsonToolFormatter.CALL_OPEN_TAG
_CLOSE_TAG = JsonToolFormatter.CALL_CLOSE_TAG
# json 方式一次调用的形状：{"name": ..., "arguments": {"text": ...}}；原生方式流的只有 arguments 那一层。
_CALL_NAME = ("name",)
_CALL_TEXT = ("arguments", "text")
_ARGUMENTS_TEXT = ("text",)
_MIN_INTERVAL_SEC = 0.3
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}
_HIGH_SURROGATES = range(0xD800, 0xDC00)
_LOW_SURROGATES = range(0xDC00, 0xE000)


class _Frame:
    __slots__ = ("is_object", "key", "awaiting_key")

    def __init__(self, is_object: bool) -> None:
        self.is_object = is_object
        self.key = ""
        self.awaiting_key = is_object


class JsonStringTap:
    """流着喂进来的一个 JSON 值里，点名的那几条路径上的字符串各写到哪了。

    路径是一路走下来的对象键。别的字符串边读边扔，所以喂多长的调用都只占回答那么大的地方。
    """

    def __init__(self, *paths: tuple[str, ...]) -> None:
        self._values: dict[tuple[str, ...], list[str]] = {path: [] for path in paths}
        self._closed: set[tuple[str, ...]] = set()
        self._frames: list[_Frame] = []
        self._in_string = False
        self._is_key = False
        self._path: tuple[str, ...] = ()
        self._sink: list[str] | None = None
        self._escaped = False
        self._code_unit: str | None = None
        self._high_surrogate = 0

    def feed(self, chunk: str) -> None:
        for char in chunk:
            if self._in_string:
                self._inside(char)
            else:
                self._between(char)

    def value(self, path: tuple[str, ...]) -> str:
        """这条路径上的字符串已经读到的部分，转义都解开了。"""
        return "".join(self._values[path])

    def closed(self, path: tuple[str, ...]) -> bool:
        """这条路径上的字符串是不是已经读到了收尾的引号。"""
        return path in self._closed

    def _between(self, char: str) -> None:
        top = self._frames[-1] if self._frames else None
        if char == '"':
            self._in_string = True
            self._is_key = top is not None and top.is_object and top.awaiting_key
            self._path = tuple(frame.key for frame in self._frames if frame.is_object)
            self._sink = [] if self._is_key else self._values.get(self._path)
        elif char in "{[":
            self._frames.append(_Frame(char == "{"))
        elif char in "}]":
            if top is not None:
                self._frames.pop()
        elif top is not None and top.is_object:
            if char == ",":
                top.awaiting_key = True
            elif char == ":":
                top.awaiting_key = False

    def _inside(self, char: str) -> None:
        if self._code_unit is not None:
            self._code_unit += char
            if len(self._code_unit) == 4:
                code_unit, self._code_unit = self._code_unit, None
                self._decoded(code_unit)
        elif self._escaped:
            self._escaped = False
            if char == "u":
                self._code_unit = ""
            else:
                self._keep(_ESCAPES.get(char, char))
        elif char == "\\":
            self._escaped = True
        elif char == '"':
            self._close()
        else:
            self._keep(char)

    def _decoded(self, code_unit: str) -> None:
        try:
            code = int(code_unit, 16)
        except ValueError:
            return
        if code in _HIGH_SURROGATES:
            self._high_surrogate = code
        elif code in _LOW_SURROGATES and self._high_surrogate:
            high, self._high_surrogate = self._high_surrogate, 0
            self._keep(chr(0x10000 + ((high - 0xD800) << 10) + (code - 0xDC00)))
        elif code not in _LOW_SURROGATES:
            self._keep(chr(code))

    def _keep(self, text: str) -> None:
        # 高代理后面没跟低代理：那半个字符拼不出来，丢掉。
        self._high_surrogate = 0
        if self._sink is not None:
            self._sink.append(text)

    def _close(self) -> None:
        self._in_string = False
        self._high_surrogate = 0
        if self._is_key:
            self._frames[-1].key = "".join(self._sink or ())
        elif self._sink is not None:
            self._closed.add(self._path)
        self._sink = None


def _held_back(data: str, tag: str) -> int:
    """data 的结尾有多长可能是 tag 的开头：标记会被切在两片之间，这一截要等下一片来了才认得出。"""
    for size in range(min(len(tag) - 1, len(data)), 0, -1):
        if tag.startswith(data[-size:]):
            return size
    return 0


class ReplyTextExtractor:
    """一次模型请求里，写给用户的那段话到目前为止的样子。"""

    def __init__(self) -> None:
        self._pending = ""
        self._call: JsonStringTap | None = None
        self._native: dict[Any, JsonStringTap] = {}
        self.text = ""

    def feed_text(self, chunk: str) -> None:
        """正文流的一片。调用块之外的自由正文送不到用户手上，不算。"""
        data, self._pending = self._pending + chunk, ""
        while data:
            tag = _OPEN_TAG if self._call is None else _CLOSE_TAG
            found = data.find(tag)
            body = data if found < 0 else data[:found]
            if found < 0:
                held = _held_back(data, tag)
                body, self._pending = data[:len(data) - held], data[len(data) - held:]
            data = "" if found < 0 else data[found + len(tag):]
            if self._call is not None:
                self._read_call(body)
            if found >= 0:
                self._call = JsonStringTap(_CALL_NAME, _CALL_TEXT) if self._call is None else None

    def feed_tool_delta(self, payload: Mapping[str, Any]) -> None:
        """原生工具调用的一个增量事件。"""
        if payload.get("event") != _ARGS_DELTA:
            return
        index = payload.get("index")
        tap = self._native.get(index)
        if tap is None:
            tap = self._native[index] = JsonStringTap(_ARGUMENTS_TEXT)
        # 有的中转头几片不带名字：参数先照收，认出是哪个工具了才算数。
        tap.feed(str(payload.get("delta") or ""))
        if payload.get("name") in REPLY_TOOLS:
            self.text = tap.value(_ARGUMENTS_TEXT)

    def finish(self) -> None:
        """流到头了：扣着等下一片的那一截不会再有下文，它就是正文。"""
        held, self._pending = self._pending, ""
        if held and self._call is not None:
            self._read_call(held)

    def _read_call(self, body: str) -> None:
        tap = self._call
        tap.feed(body)
        # 名字读完整了才认：读到一半的 finish 也可能是别的工具名的开头。
        if tap.closed(_CALL_NAME) and tap.value(_CALL_NAME) in REPLY_TOOLS:
            self.text = tap.value(_CALL_TEXT)


class ReplyStream:
    """把回答写到哪了报给 supervisor。报的是到目前为止的全文：丢一次、乱一次序，下一次就补上了。"""

    def __init__(self, rctx: "RunContext", node_id: str, *, request_id: str = "") -> None:
        self._rctx = rctx
        self._node_id = node_id
        self._request_id = request_id
        self._extractor = ReplyTextExtractor()
        self._reported = ""
        self._last_report = 0.0
        self._broken = False

    async def on_text(self, chunk: str) -> None:
        self._read(self._extractor.feed_text, chunk)
        await self._report()

    async def on_tool_delta(self, payload: Mapping[str, Any]) -> None:
        self._read(self._extractor.feed_tool_delta, payload)
        await self._report()

    async def close(self) -> None:
        """这次请求的流到头了：没赶上节奏的最后一截补报出去。"""
        self._read(lambda _: self._extractor.finish(), None)
        await self._report(force=True)

    def _read(self, feed: Callable[[Any], None], data: Any) -> None:
        if self._broken:
            return
        try:
            feed(data)
        except Exception:
            # 抠字只为了提前显示：出了岔子就不显示，回答本身照常走完。
            self._broken = True
            logger.warning("reply stream extraction failed, this reply is not shown while written", exc_info=True)

    async def _report(self, *, force: bool = False) -> None:
        text = self._extractor.text
        now = time.monotonic()
        if text == self._reported or (not force and now - self._last_report < _MIN_INTERVAL_SEC):
            return
        self._reported, self._last_report = text, now
        await self._rctx.emit_event(EVENT_REPLY_STREAM, {
            "node_id": self._node_id,
            "task_id": self._rctx.task_id,
            "llm_request_id": self._request_id,
            "text": text,
        })
