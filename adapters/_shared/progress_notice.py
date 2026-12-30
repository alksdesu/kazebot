"""长搜索时给人看的进度提示：开工一条，久等一条，答案上路就闭嘴。

记账落在这一轮触发的平台数据上，那一轮结束它就跟着没了。
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any, MutableMapping, Sequence

from engine.tool_step import progress_tool_names

SEARCH_TOOLS = frozenset({"web_search", "native_search", "exa_search", "x_search"})
FIRST_NOTICE = "已收到联网搜索请求，正在检索网页资料，可能需要几秒钟……"
STILL_RUNNING_NOTICE = "还在联网搜索中（已等 {waited} 秒），我会拿到结果后马上整理回复。"
STILL_RUNNING_DELAY_SEC = 20.0
STAGE_FIRST = "first"
STAGE_STILL = "still"
# 答案开始投递时由适配器置真。
FINAL_REPLY_SENT = "_final_reply_sent"
_REQUEST = "_search_request_identity"
_FIRST_SENT = "_search_notice_sent"
_STARTED_AT = "_search_notice_started_at"
_STILL_SENT = "_search_still_notice_sent"


def mentions_search(record: str) -> bool:
    """进度记录点到的工具里有没有联网搜索。"""
    # 只认工具名：读 tools/web_search.py、查 WEB_SEARCH_PROVIDER 时搜索工具的名字只出现在摘要里，不是在搜。
    return any(name in SEARCH_TOOLS for name in progress_tool_names(record))


def searching(records: Sequence[str]) -> bool:
    """眼下是不是在搜。只看最新一条：记录是累积的，搜完之后那条还留着。"""
    return bool(records) and mentions_search(records[-1])


@dataclass(frozen=True)
class SearchNotice:
    """要发的一条提示。request 和 stage 拼成防重键：同一轮的同一条重发也只出一次。"""

    request: str
    stage: str
    text: str


def due_search_notice(turn: MutableMapping[str, Any], *, ambient: bool = False) -> SearchNotice | None:
    """这一轮现在该发哪条提示，记账后给出来；不该发给 None。一轮至多两条。"""
    # 没人叫它的插话不提示：冒出一句「已收到请求」，而没有人请求过。
    if ambient or turn.get(FINAL_REPLY_SENT):
        return None
    now = time.time()
    request = str(turn.setdefault(_REQUEST, uuid.uuid4().hex))
    if not turn.get(_FIRST_SENT):
        turn[_FIRST_SENT] = True
        turn[_STARTED_AT] = now
        return SearchNotice(request, STAGE_FIRST, FIRST_NOTICE)
    if turn.get(_STILL_SENT):
        return None
    waited = now - float(turn.get(_STARTED_AT) or now)
    if waited < STILL_RUNNING_DELAY_SEC:
        return None
    turn[_STILL_SENT] = True
    return SearchNotice(request, STAGE_STILL, STILL_RUNNING_NOTICE.format(waited=int(waited)))


def reset(turn: MutableMapping[str, Any]) -> None:
    """这一轮换成了新接进来的消息：提示从头算，上一条的账不带过来。"""
    for key in (FINAL_REPLY_SENT, _REQUEST, _FIRST_SENT, _STARTED_AT, _STILL_SENT):
        turn.pop(key, None)
