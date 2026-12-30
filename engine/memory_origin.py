"""一条记忆是在哪个渠道记下的。存的是会话通道名（qq_private 这种）；补记的旧条目只知道平台，存平台 id。"""
from __future__ import annotations

from typing import Any

from engine.memory_namespace import memory_owner_conversation_key
from platforms.descriptor import CHANNEL_GROUP, CHANNEL_PRIVATE
from platforms.registry import conversation_channel, find_platform
from platforms.wording import name_with

ORIGIN_FIELD = "origin"
# 内部任务（自动提取）替别的会话记东西时，在 task_context 里点名来源用的键。
TASK_ORIGIN_KEY = "memory_origin"
_KIND_LABELS = {CHANNEL_PRIVATE: "私聊", CHANNEL_GROUP: "群聊"}


def conversation_origin(conversation_key: Any, routed_key: Any = "", parent_key: Any = "") -> str:
    """这个会话里记下的记忆出自哪个通道。控制台、定时整理这类不在任何平台上的会话给空串。"""
    found = conversation_channel(memory_owner_conversation_key(conversation_key, routed_key, parent_key))
    return found[1].name if found is not None else ""


def task_origin(task_context: Any) -> str:
    """这个任务记下的记忆出自哪里：点了名的认点名的，否则看它跑在哪个会话里。"""
    ctx = task_context if isinstance(task_context, dict) else {}
    named = clean_origin(ctx.get(TASK_ORIGIN_KEY))
    return named or conversation_origin(
        ctx.get("conversation_key"), ctx.get("route_conversation_key"), ctx.get("parent_conversation_key"),
    )


def clean_origin(value: Any) -> str:
    """认得出平台的来源原样留着（去空白、转小写），认不出的当没有。"""
    text = str(value or "").strip().lower()
    return text if text and find_platform(text) is not None else ""


def private_origin(platform_id: Any) -> str:
    """这个平台私聊通道的名字；它没有私聊通道时退回平台 id，平台认不出给空串。"""
    platform = find_platform(platform_id)
    if platform is None:
        return ""
    channel = next((item for item in platform.channels if item.kind == CHANNEL_PRIVATE), None)
    return channel.name if channel is not None else platform.id


def origin_platform(origin: Any) -> str:
    platform = find_platform(origin)
    return platform.id if platform is not None else ""


def origin_label(origin: Any) -> str:
    """给模型看的来源说法，比如「QQ 私聊」；只知道平台时是「QQ」，认不出给空串。"""
    platform = find_platform(origin)
    if platform is None:
        return ""
    channel = platform.channel(origin)
    return name_with(platform.short_name, _KIND_LABELS.get(channel.kind, "") if channel is not None else "")
