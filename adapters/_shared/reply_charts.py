"""回复里的图表：模型在 chart 代码块里写数据，这里读成各渠道都能画的样子。写得不对的原样留作代码块，字不会丢。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

KIND_LINE = "line"
KIND_AREA = "area"
KIND_BAR = "bar"
KIND_PIE = "pie"
KIND_RING = "ring"
# 一个圆只画得了一组数。
ROUND_KINDS = frozenset({KIND_PIE, KIND_RING})
KINDS = (KIND_LINE, KIND_AREA, KIND_BAR, KIND_PIE, KIND_RING)

LABELS_MAX = 60
SERIES_MAX = 8
_TITLE_CHARS = 60
_NAME_CHARS = 40

_FENCE = re.compile(r"^```chart[ \t]*\n(.*?)\n```[ \t]*$", re.MULTILINE | re.DOTALL)
_FENCE_OPENS = re.compile(r"^```chart[ \t]*$", re.MULTILINE)
_FENCE_CLOSES = re.compile(r"^```[ \t]*$", re.MULTILINE)


@dataclass(frozen=True)
class Series:
    name: str
    values: tuple[float | int, ...]


@dataclass(frozen=True)
class Chart:
    """一张图表的数据。每组 values 和 labels 一样长。"""

    kind: str
    title: str
    labels: tuple[str, ...]
    series: tuple[Series, ...]

    @property
    def caption(self) -> str:
        """留档和预览里代替这张图的那句话，数据不留。"""
        return f"[图表：{self.title}]" if self.title else "[图表]"


def _text(value: Any, limit: int) -> str | None:
    """标签和名字：字符串和数字都认，空的、超长的不认。"""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    text = str(value).strip()
    return text if text and len(text) <= limit else None


def _number(value: Any) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # 无穷和非数写不进 JSON。
    return value if value == value and abs(value) != float("inf") else None


def _series(raw: Any, width: int) -> tuple[Series, ...] | None:
    if not isinstance(raw, list) or not 0 < len(raw) <= SERIES_MAX:
        return None
    rows: list[Series] = []
    for index, entry in enumerate(raw, start=1):
        values = entry.get("values") if isinstance(entry, Mapping) else None
        if not isinstance(values, list) or len(values) != width:
            return None
        numbers = [_number(value) for value in values]
        name = _text(entry.get("name", f"系列 {index}"), _NAME_CHARS)
        if name is None or any(number is None for number in numbers):
            return None
        rows.append(Series(name, tuple(number for number in numbers if number is not None)))
    # 重名的两组数会叠成一组。
    return tuple(rows) if len({row.name for row in rows}) == len(rows) else None


def parse_chart(source: str) -> Chart | None:
    """一个 chart 代码块里的内容读成图表；读不成给 None。"""
    try:
        raw = json.loads(source)
    except ValueError:
        return None
    if not isinstance(raw, Mapping) or raw.get("type") not in KINDS:
        return None
    kind = str(raw["type"])
    labels_raw = raw.get("labels")
    if not isinstance(labels_raw, list) or not 0 < len(labels_raw) <= LABELS_MAX:
        return None
    labels = [_text(label, _NAME_CHARS) for label in labels_raw]
    series = _series(raw.get("series"), len(labels))
    title = _text(raw["title"], _TITLE_CHARS) if raw.get("title") else ""
    if series is None or title is None or any(label is None for label in labels):
        return None
    # 负数没有对应的扇形。
    if kind in ROUND_KINDS and (len(series) != 1 or any(value < 0 for value in series[0].values)):
        return None
    return Chart(kind, title, tuple(label for label in labels if label is not None), series)


def split(markdown: str, *, room: int) -> list[str | Chart]:
    """正文按图表切开，文字和图表按原来的顺序排。读不成的、超出 room 张的留在文字里。"""
    pieces: list[str | Chart] = []
    kept = ""
    position = 0
    charts = 0
    for match in _FENCE.finditer(markdown):
        chart = parse_chart(match.group(1)) if charts < room else None
        if chart is None:
            continue
        kept += markdown[position:match.start()]
        if kept.strip():
            pieces.append(kept.strip())
        pieces.append(chart)
        kept, position, charts = "", match.end(), charts + 1
    kept += markdown[position:]
    if kept.strip():
        pieces.append(kept.strip())
    return pieces


def has_chart(markdown: str, *, room: int) -> bool:
    return any(isinstance(piece, Chart) for piece in split(markdown, room=room))


def plain(markdown: str, *, room: int) -> str:
    """留档时的样子：图表换成一句话。"""
    return "\n\n".join(
        piece.caption if isinstance(piece, Chart) else piece for piece in split(markdown, room=room)
    )


def _hide_unfinished(markdown: str, placeholder: str) -> str:
    """末尾开了头还没收尾的那一块换成占位。"""
    opened = None
    for opened in _FENCE_OPENS.finditer(markdown):
        pass
    if opened is None or _FENCE_CLOSES.search(markdown, opened.end()):
        return markdown
    return f"{markdown[:opened.start()]}{placeholder}"


def preview(markdown: str, *, room: int, placeholder: str) -> str:
    """正写着的回答显示成什么：图表那块先用 placeholder 占个位，免得一串数据在屏幕上滚。"""
    return _hide_unfinished("\n\n".join(
        placeholder if isinstance(piece, Chart) else piece for piece in split(markdown, room=room)
    ), placeholder)
