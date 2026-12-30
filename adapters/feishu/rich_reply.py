"""回复里的图表在飞书上怎么画：读出来的数据换成卡片的图表组件。"""
from __future__ import annotations

from types import MappingProxyType
from typing import Any

from adapters._shared import reply_charts
from adapters._shared.reply_charts import KIND_BAR, KIND_RING, ROUND_KINDS, Chart

from . import cardkit

# 平台建议一张卡片里的图表不超过这么多，多出来的留作代码块。
CHARTS_PER_CARD = 5

_RING_HOLE = 0.5
_PENDING_NOTE = "<font color='grey'>（图表，写完就显示）</font>"
_LEGEND = MappingProxyType({"visible": True, "orient": "bottom"})


def _round_spec(chart: Chart) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "type": "pie",
        "data": {"values": [
            {"label": label, "value": value} for label, value in zip(chart.labels, chart.series[0].values)
        ]},
        "categoryField": "label",
        "valueField": "value",
        "outerRadius": 0.9,
        "label": {"visible": True},
        "legends": dict(_LEGEND),
    }
    if chart.kind == KIND_RING:
        spec["innerRadius"] = _RING_HOLE
    return spec


def _axis_spec(chart: Chart) -> dict[str, Any]:
    grouped = len(chart.series) > 1
    spec: dict[str, Any] = {
        "type": chart.kind,
        "data": {"values": [
            {"label": label, "series": row.name, "value": value}
            for row in chart.series for label, value in zip(chart.labels, row.values)
        ]},
        # 柱状图几组数并排摆，横轴要按「标签、组」两层分。
        "xField": ["label", "series"] if grouped and chart.kind == KIND_BAR else "label",
        "yField": "value",
    }
    if grouped:
        spec["seriesField"] = "series"
        spec["legends"] = dict(_LEGEND)
    return spec


def chart_spec(chart: Chart) -> dict[str, Any]:
    """VChart 的图表定义。"""
    spec = _round_spec(chart) if chart.kind in ROUND_KINDS else _axis_spec(chart)
    if chart.title:
        spec["title"] = {"text": chart.title}
    return spec


def has_chart(markdown: str) -> bool:
    return reply_charts.has_chart(markdown, room=CHARTS_PER_CARD)


def elements(markdown: str) -> list[dict[str, Any]]:
    """一段正文在卡片里的组件：文字是 Markdown，图表是图表。"""
    return [
        cardkit.chart(chart_spec(piece)) if isinstance(piece, Chart) else cardkit.markdown(piece)
        for piece in reply_charts.split(markdown, room=CHARTS_PER_CARD)
    ]


def plain(markdown: str) -> str:
    return reply_charts.plain(markdown, room=CHARTS_PER_CARD)


def preview(markdown: str) -> str:
    return reply_charts.preview(markdown, room=CHARTS_PER_CARD, placeholder=_PENDING_NOTE)
