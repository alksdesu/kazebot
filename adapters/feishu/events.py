"""长连接推来的事件：认信封、去重，把收消息事件整理成适配器用的形状。"""
from __future__ import annotations

import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Mapping

SCHEMA = "2.0"

EVENT_MESSAGE = "im.message.receive_v1"
EVENT_MESSAGE_RECALLED = "im.message.recalled_v1"
EVENT_REACTION_ADDED = "im.message.reaction.created_v1"
EVENT_REACTION_REMOVED = "im.message.reaction.deleted_v1"
EVENT_BOT_ADDED = "im.chat.member.bot.added_v1"
EVENT_BOT_REMOVED = "im.chat.member.bot.deleted_v1"
EVENT_USER_ADDED = "im.chat.member.user.added_v1"
EVENT_CHAT_UPDATED = "im.chat.updated_v1"
EVENT_CHAT_DISBANDED = "im.chat.disbanded_v1"
EVENT_P2P_ENTERED = "im.chat.access_event.bot_p2p_chat_entered_v1"
CALLBACK_CARD_ACTION = "card.action.trigger"

CHAT_GROUP = "group"
CHAT_P2P = "p2p"
SENDER_BOT = "bot"
# 查消息接口里应用自己发的消息这么标。
SENDER_APP = "app"
MENTION_BOT = "bot"

# 平台最晚在 6 小时后还会重推一次没应答上的事件。
_SEEN_TTL_SEC = 7 * 3600.0
_SEEN_CAPACITY = 20000


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _millis(value: Any) -> float:
    """毫秒时间戳的字符串换成秒，读不出来给 0。"""
    try:
        return int(str(value).strip()) / 1000.0
    except (TypeError, ValueError):
        return 0.0


@dataclass(frozen=True)
class Event:
    id: str
    type: str
    created_at: float
    app_id: str
    tenant_key: str
    body: Mapping[str, Any]


def parse_event(document: Any) -> Event | None:
    """2.0 版本的事件信封。1.0 的事件、认不出类型的都给 None：同一件事两个版本都处理会做两遍。"""
    envelope = _mapping(document)
    header = _mapping(envelope.get("header"))
    kind = _text(header.get("event_type"))
    if envelope.get("schema") != SCHEMA or not kind:
        return None
    return Event(
        id=_text(header.get("event_id")),
        type=kind,
        created_at=_millis(header.get("create_time")),
        app_id=_text(header.get("app_id")),
        tenant_key=_text(header.get("tenant_key")),
        body=_mapping(envelope.get("event")),
    )


def dedupe_key(event: Event) -> str:
    """认「这件事处理过没有」用的键。收消息按 message_id 认：同一条消息重推时 event_id 不保证相同。"""
    if event.type == EVENT_MESSAGE:
        message_id = _text(_mapping(event.body.get("message")).get("message_id"))
        if message_id:
            return f"message:{message_id}"
    return f"event:{event.id}" if event.id else ""


class SeenEvents:
    """处理过的事件。平台至少投递一次，处理成功了也可能再收到一份。"""

    def __init__(
        self, *, ttl: float = _SEEN_TTL_SEC, capacity: int = _SEEN_CAPACITY,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl
        self._capacity = capacity
        self._clock = clock
        self._seen: OrderedDict[str, float] = OrderedDict()

    def first_time(self, key: str) -> bool:
        """头一回见返回真并记下。没有键的事件认不出重复，每次都算头一回。"""
        if not key:
            return True
        now = self._clock()
        while self._seen and next(iter(self._seen.values())) <= now - self._ttl:
            self._seen.popitem(last=False)
        if key in self._seen:
            return False
        if len(self._seen) >= self._capacity:
            self._seen.popitem(last=False)
        self._seen[key] = now
        return True


@dataclass(frozen=True)
class Mention:
    # 正文里的占位符，@_user_1 这种。
    key: str
    open_id: str
    name: str
    is_bot: bool


@dataclass(frozen=True)
class IncomingMessage:
    message_id: str
    chat_id: str
    is_group: bool
    message_type: str
    content: Mapping[str, Any]
    mentions: tuple[Mention, ...]
    sender_id: str
    sender_is_bot: bool
    # 发送者不在应用所在的租户里：查不到通讯录信息，也不能主动找他单聊。
    external: bool
    parent_id: str
    root_id: str
    thread_id: str
    sent_at: float
    # 合并转发里的子消息才有：装着它的那条合并转发。
    upper_message_id: str = ""


def _mention(raw: Any) -> Mention | None:
    item = _mapping(raw)
    key = _text(item.get("key"))
    open_id = _text(_mapping(item.get("id")).get("open_id"))
    if not key or not open_id:
        return None
    return Mention(key, open_id, _text(item.get("name")), _text(item.get("mentioned_type")) == MENTION_BOT)


def _content(raw: Any) -> Mapping[str, Any]:
    """content 是 JSON 字符串，要再解析一次。合并转发的是一句固定的话，不是 JSON。"""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {"text": raw}
    return parsed if isinstance(parsed, dict) else {}


def incoming_message(event: Event) -> IncomingMessage | None:
    """收消息事件里的那条消息。缺了消息、会话或发送者的认不出是谁在哪说的，给 None。"""
    message = _mapping(event.body.get("message"))
    sender = _mapping(event.body.get("sender"))
    message_id = _text(message.get("message_id"))
    chat_id = _text(message.get("chat_id"))
    sender_id = _text(_mapping(sender.get("sender_id")).get("open_id"))
    if not message_id or not chat_id or not sender_id:
        return None
    mentions = message.get("mentions")
    sender_tenant = _text(sender.get("tenant_key"))
    return IncomingMessage(
        message_id=message_id,
        chat_id=chat_id,
        is_group=_text(message.get("chat_type")) != CHAT_P2P,
        message_type=_text(message.get("message_type")),
        content=_content(message.get("content")),
        mentions=tuple(filter(None, map(_mention, mentions if isinstance(mentions, list) else ()))),
        sender_id=sender_id,
        sender_is_bot=_text(sender.get("sender_type")) == SENDER_BOT,
        external=bool(sender_tenant and event.tenant_key and sender_tenant != event.tenant_key),
        parent_id=_text(message.get("parent_id")),
        root_id=_text(message.get("root_id")),
        thread_id=_text(message.get("thread_id")),
        sent_at=_millis(message.get("create_time")) or event.created_at,
    )


@dataclass(frozen=True)
class CardClick:
    """卡片上的一次点击：按钮带回来的值，和点的人。"""

    value: Mapping[str, Any]
    operator: str

    @property
    def action(self) -> str:
        """按钮自己报的类别，回调靠它分给各家。"""
        return _text(self.value.get("action"))


def card_click(event: Event) -> CardClick:
    return CardClick(
        value=_mapping(_mapping(event.body.get("action")).get("value")),
        operator=_text(_mapping(event.body.get("operator")).get("open_id")),
    )


@dataclass(frozen=True)
class JoinedMember:
    open_id: str
    name: str


def joined_members(event: Event) -> tuple[str, tuple[JoinedMember, ...]]:
    """进群事件里的群和新来的人。一次拉进来好几个时是一个事件。"""
    users = event.body.get("users")
    members = (
        JoinedMember(_text(_mapping(user.get("user_id")).get("open_id")), _text(user.get("name")))
        for user in map(_mapping, users if isinstance(users, list) else ())
    )
    return _text(event.body.get("chat_id")), tuple(member for member in members if member.open_id)


def _fetched_mention(raw: Any) -> Mention | None:
    # 查消息接口给的提及是平铺的：id 直接是字符串，也不标对方是不是机器人。
    item = _mapping(raw)
    key = _text(item.get("key"))
    open_id = _text(item.get("id"))
    if not key or not open_id:
        return None
    return Mention(key, open_id, _text(item.get("name")), False)


def fetched_message(item: Any) -> IncomingMessage | None:
    """查消息接口返回的一条，读成和事件里一样的结构。应用发的消息 sender_id 是 App ID，不是 open_id。"""
    message = _mapping(item)
    sender = _mapping(message.get("sender"))
    message_id = _text(message.get("message_id"))
    if not message_id or message.get("deleted") is True:
        return None
    mentions = message.get("mentions")
    return IncomingMessage(
        message_id=message_id,
        chat_id=_text(message.get("chat_id")),
        is_group=True,
        message_type=_text(message.get("msg_type")),
        content=_content(_mapping(message.get("body")).get("content")),
        mentions=tuple(filter(None, map(_fetched_mention, mentions if isinstance(mentions, list) else ()))),
        sender_id=_text(sender.get("id")),
        sender_is_bot=_text(sender.get("sender_type")) == SENDER_APP,
        external=False,
        parent_id=_text(message.get("parent_id")),
        root_id=_text(message.get("root_id")),
        thread_id=_text(message.get("thread_id")),
        sent_at=_millis(message.get("create_time")),
        upper_message_id=_text(message.get("upper_message_id")),
    )
