"""发送目标：一个群或一个人。真实会话键、防重键里的目标身份、接口的收件地址都从这里出。"""
from __future__ import annotations

from typing import Any, Callable, Mapping

from adapters._shared.send_guard import SendContractError
from platforms.builtin import FEISHU
from platforms.descriptor import CHANNEL_GROUP, CHANNEL_PRIVATE
from platforms.ids import normalize_id

from . import im

TARGET_CHAT = "chat"
TARGET_USER = "user"
# 目标上带着它，回复里的 @全体成员 才真的提及全体。
MENTION_EVERYONE = "_mention_everyone"


def _channel(kind: str) -> str:
    return next(channel.name for channel in FEISHU.channels if channel.kind == kind)


GROUP_CHANNEL = _channel(CHANNEL_GROUP)
PRIVATE_CHANNEL = _channel(CHANNEL_PRIVATE)

_CHANNEL_OF = {TARGET_CHAT: GROUP_CHANNEL, TARGET_USER: PRIVATE_CHANNEL}
_TARGET_OF = {channel: kind for kind, channel in _CHANNEL_OF.items()}
_KIND_OF = {TARGET_CHAT: CHANNEL_GROUP, TARGET_USER: CHANNEL_PRIVATE}


def real_key(target_kind: str, raw_id: str) -> str:
    return f"{_CHANNEL_OF[target_kind]}:{raw_id}"


def new_target(target_kind: str, raw_id: str, *, conversation_key: str, reply_to: str = "") -> dict[str, Any]:
    return {"kind": target_kind, "id": raw_id, "conversation_key": conversation_key, "reply_to": reply_to}


def target_from_real_key(real: str, *, conversation_key: str) -> dict[str, Any] | None:
    """路由表里记的真实会话键还原成发送目标；认不出的给 None。"""
    channel, _, raw_id = real.partition(":")
    kind = _TARGET_OF.get(channel)
    identity = normalize_id(raw_id, FEISHU.id_shape)
    return new_target(kind, identity, conversation_key=conversation_key) if kind and identity else None


def _kind(target: Mapping[str, Any]) -> str:
    kind = str(target.get("kind") or "")
    if kind not in _CHANNEL_OF:
        raise SendContractError(f"认不出的飞书发送目标：{dict(target)!r}")
    return kind


def target_id(target: Mapping[str, Any]) -> str:
    identity = normalize_id(target.get("id"), FEISHU.id_shape)
    if not identity:
        raise SendContractError(f"飞书发送目标的 ID 不合法：{target.get('id')!r}")
    return identity


def target_identity(target: Mapping[str, Any]) -> str:
    """防重键和发送计划里认目标用的写法。"""
    return f"{_kind(target)}:{target_id(target)}"


def conversation_kind(target: Mapping[str, Any]) -> str:
    return _KIND_OF[_kind(target)]


def destination(target: Mapping[str, Any]) -> tuple[str, str]:
    """投递回执里的去向：发到哪类会话、平台上的哪个 ID。"""
    return conversation_kind(target), target_id(target)


def is_chat(target: Mapping[str, Any]) -> bool:
    return _kind(target) == TARGET_CHAT


def address(target: Mapping[str, Any], private_chat: Callable[[str], str]) -> tuple[str, str]:
    """接口的收件人和收件人类型。有的租户不让按 open_id 找人，发给人的有单聊会话就发进会话。"""
    identity = target_id(target)
    if is_chat(target):
        return identity, im.RECEIVE_CHAT
    chat_id = private_chat(identity)
    return (chat_id, im.RECEIVE_CHAT) if chat_id else (identity, im.RECEIVE_OPEN_ID)


def may_mention_everyone(target: Mapping[str, Any]) -> bool:
    return target.get(MENTION_EVERYONE) is True
