"""飞书适配器测试用的假平台：接口调用层换成记录请求的替身，事件按平台的格式现造。不碰网络。"""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping

import pytest

from _fake_clonoth import FakeClonoth
from adapters._shared.features import FEATURES_CONFIG_ENV
from adapters.feishu import events
from adapters.feishu.adapter import FeishuAdapter
from adapters.feishu.api import FEISHU_BASE_URL, ApiError, Download, HttpFailed
from adapters.feishu.config import FeishuSettings
from adapters.feishu.scopes import NEEDS
from clonoth_sdk.state import TriggerInfo
from clonoth_sdk.task_activity import TaskActivity
from clonoth_sdk.types import DeliveryContext, IntentVerdict
from platforms.builtin import FEISHU

APP_ID = "cli_testapp"
BOT_OPEN_ID = "ou_bot"
BOT_NAME = "咪啪"
TENANT = "tenant-home"
ALICE = "ou_alice"
BOB = "ou_bob"
ROOM = "oc_room"

# 排进 FakeFeishu.faults 的两种故障：平台收下了消息，但应答丢了，或者一直不应答。
LOST_REPLY = "lost_reply"
NO_REPLY = "no_reply"
_OPEN_ID_BLOCKED = 230101
_SEQUENCE_NOT_INCREASING = 300317

# 开发机上可能设着这些改文件位置、给密钥的变量，不清掉的话测试会去读写那边的真文件。
_ENV_OVERRIDES = (
    FEATURES_CONFIG_ENV,
    FEISHU.config_env,
    FEISHU.profiles_env,
    *FEISHU.state_env.values(),
    *(name for secret in FEISHU.secrets for name in (secret.env, secret.file_env)),
)

_MESSAGE = re.compile(r"^/open-apis/im/v1/messages/(?P<id>[^/]+)$")
_REPLY = re.compile(r"^/open-apis/im/v1/messages/(?P<id>[^/]+)/reply$")
_REACTIONS = re.compile(r"^/open-apis/im/v1/messages/(?P<id>[^/]+)/reactions$")
_REACTION = re.compile(r"^/open-apis/im/v1/messages/(?P<id>[^/]+)/reactions/(?P<reaction>[^/]+)$")
_RESOURCE = re.compile(r"^/open-apis/im/v1/messages/(?P<id>[^/]+)/resources/(?P<key>[^/]+)$")
_CHAT = re.compile(r"^/open-apis/im/v1/chats/(?P<id>[^/]+)$")
_MEMBERS = re.compile(r"^/open-apis/im/v1/chats/(?P<id>[^/]+)/members$")
_CARD = re.compile(r"^/open-apis/cardkit/v1/cards/(?P<id>[^/]+)$")
_CARD_TEXT = re.compile(r"^/open-apis/cardkit/v1/cards/(?P<id>[^/]+)/elements/(?P<element>[^/]+)/content$")
_CARD_ELEMENT = re.compile(r"^/open-apis/cardkit/v1/cards/(?P<id>[^/]+)/elements/(?P<element>[^/]+)$")
_CARD_SETTINGS = re.compile(r"^/open-apis/cardkit/v1/cards/(?P<id>[^/]+)/settings$")


def private_chat_of(open_id: str) -> str:
    """一个人和机器人的单聊会话。"""
    return f"oc_p2p_{open_id}"


@dataclass(frozen=True)
class Posted:
    """机器人发到平台上的一条消息。引用回复的收件人由被回复的那条决定，平台不认识那条时是空的。"""

    message_id: str
    msg_type: str
    content: dict[str, Any]
    receive_id: str = ""
    receive_id_type: str = ""
    reply_to: str = ""
    uuid: str = ""

    @property
    def markdown(self) -> str:
        """富文本消息里那段 Markdown；别的类型是空串。"""
        if self.msg_type != "post":
            return ""
        return self.content["zh_cn"]["content"][0][0]["text"]

    @property
    def card_id(self) -> str:
        """卡片消息背后的卡片实体；别的类型是空串。"""
        return self.content["data"]["card_id"] if self.msg_type == "interactive" else ""


@dataclass
class FakeFeishu:
    """假的飞书开放平台。posted 是机器人发出去的消息，reactions 是现在还贴着的表态。

    faults 里排着的故障由接下来的发送请求依次吃掉：异常是平台没收下这条，LOST_REPLY 和 NO_REPLY 是收下了却没答上。
    reaction_faults 里排着的由接下来贴表态的请求吃掉；reaction_gate 有的话，贴表态要等它放行才答。
    open_id_blocked 是不让机器人按 open_id 找人的租户：发给人的消息只有发进单聊会话才收。
    card_faults 里排着的由接下来改卡片的请求吃掉；card_gate 有的话，改卡片要等它放行才答。
    card_refusals 里排着的由接下来建卡片的请求吃掉。
    recall_faults 里排着的由接下来撤回消息的请求吃掉，upload_faults 里的由接下来的上传吃掉。
    """

    posted: list[Posted] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)
    chats: dict[str, dict[str, Any]] = field(default_factory=dict)
    messages: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 合并转发的消息 ID → 装在里面的子消息。
    forwards: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    resources: dict[str, Download] = field(default_factory=dict)
    reactions: list[tuple[str, str]] = field(default_factory=list)
    reaction_faults: list[BaseException] = field(default_factory=list)
    reaction_gate: asyncio.Event | None = None
    cards: dict[str, dict[str, Any]] = field(default_factory=dict)
    # 卡片实体 ID → 流式写上去的每一版正文。
    card_writes: dict[str, list[str]] = field(default_factory=dict)
    card_faults: list[BaseException] = field(default_factory=list)
    card_refusals: list[BaseException] = field(default_factory=list)
    card_gate: asyncio.Event | None = None
    recalled: list[str] = field(default_factory=list)
    recall_faults: list[BaseException] = field(default_factory=list)
    # 上传得到的 key → 传上来的内容。
    uploads: dict[str, bytes] = field(default_factory=dict)
    upload_faults: list[BaseException] = field(default_factory=list)
    faults: list[BaseException | str] = field(default_factory=list)
    open_id_blocked: bool = False
    # 租户已经授权给应用的权限，默认该开的都开了。
    granted_scopes: set[str] = field(default_factory=lambda: {need.scope for need in NEEDS})
    # 用户的 open_id → 他和机器人的单聊会话，聊过才有。
    private_chats: dict[str, str] = field(default_factory=dict)
    # 消息 ID → 它所在会话的 (收件人, 收件人类型)。
    _places: dict[str, tuple[str, str]] = field(default_factory=dict)
    _by_uuid: dict[str, str] = field(default_factory=dict)
    # 表态 ID → (消息 ID, 表情)，撤的时候按它找。
    _placed: dict[str, tuple[str, str]] = field(default_factory=dict)
    _reactions_placed: int = 0
    _card_sequences: dict[str, int] = field(default_factory=dict)

    def hear(self, document: Mapping[str, Any]) -> None:
        """有人发了一条消息：记下它在哪个会话，之后引用回复它才知道回到哪里。"""
        event = document.get("event") or {}
        message = event.get("message") or {}
        message_id = str(message.get("message_id") or "")
        if not message_id:
            return
        chat_id = str(message.get("chat_id") or "")
        if message.get("chat_type") == "p2p":
            self.private_chats[str(event["sender"]["sender_id"]["open_id"])] = chat_id
        self._places[message_id] = (chat_id, "chat_id")

    async def _post(self, body: Mapping[str, Any], *, place: tuple[str, str], reply_to: str = "") -> dict[str, Any]:
        if place[1] == "open_id" and self.open_id_blocked:
            raise ApiError(_OPEN_ID_BLOCKED, "Sending messages to users is temporarily unavailable.")
        fault = self.faults.pop(0) if self.faults else ""
        if isinstance(fault, BaseException):
            raise fault
        uuid = str(body.get("uuid") or "")
        # 去重键相同的请求平台只收一次，再来的拿到的是头一回那条。
        message_id = self._by_uuid.get(uuid, "") if uuid else ""
        if not message_id:
            message_id = f"om_sent_{len(self.posted) + 1}"
            self.posted.append(Posted(
                message_id=message_id, msg_type=str(body["msg_type"]), content=json.loads(body["content"]),
                receive_id=place[0], receive_id_type=place[1], reply_to=reply_to, uuid=uuid,
            ))
            self._places[message_id] = place
            if uuid:
                self._by_uuid[uuid] = message_id
        if fault == LOST_REPLY:
            raise HttpFailed("no reply from the platform", sent=True)
        if fault == NO_REPLY:
            await asyncio.Event().wait()
        # 按 open_id 发成功，平台就开出了这个人的单聊会话。
        chat_id = place[0] if place[1] == "chat_id" else self.private_chats.setdefault(place[0], private_chat_of(place[0]))
        return {"message_id": message_id, "chat_id": chat_id}

    async def _react(self, message_id: str, emoji_type: str) -> dict[str, Any]:
        if self.reaction_faults:
            raise self.reaction_faults.pop(0)
        if self.reaction_gate is not None:
            await self.reaction_gate.wait()
        self._reactions_placed += 1
        reaction_id = f"reaction_{self._reactions_placed}"
        self._placed[reaction_id] = (message_id, emoji_type)
        self.reactions.append((message_id, emoji_type))
        return {"reaction_id": reaction_id}

    async def _change_card(self, card_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        """改一张卡片之前平台做的检查，过了才给出那张卡片。序号不比上一次大的不收。"""
        if self.card_faults:
            raise self.card_faults.pop(0)
        if self.card_gate is not None:
            await self.card_gate.wait()
        sequence = int(body["sequence"])
        if sequence <= self._card_sequences.get(card_id, 0):
            raise ApiError(_SEQUENCE_NOT_INCREASING, "sequence number compare failed")
        self._card_sequences[card_id] = sequence
        return self.cards[card_id]

    def _recall(self, message_id: str) -> dict[str, Any]:
        if self.recall_faults:
            raise self.recall_faults.pop(0)
        self.recalled.append(message_id)
        return {}

    def _upload(self, prefix: str, content: bytes) -> str:
        if self.upload_faults:
            raise self.upload_faults.pop(0)
        key = f"{prefix}_{len(self.uploads) + 1}"
        self.uploads[key] = content
        return key

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"method": method, "path": path, **kwargs})
        body = kwargs.get("body") or {}
        params = kwargs.get("params") or {}
        if path == "/open-apis/bot/v3/info":
            return {"code": 0, "bot": {"open_id": BOT_OPEN_ID, "app_name": BOT_NAME}}
        if path == "/open-apis/application/v6/scopes":
            return {"scopes": [
                {"scope_name": name, "grant_status": 1, "scope_type": "tenant"} for name in sorted(self.granted_scopes)
            ]}
        if path == "/open-apis/im/v1/messages":
            return await self._post(body, place=(str(body["receive_id"]), str(params["receive_id_type"])))
        if (found := _REPLY.match(path)) is not None:
            return await self._post(body, place=self._places.get(found["id"], ("", "")), reply_to=found["id"])
        if (found := _REACTIONS.match(path)) is not None:
            return await self._react(found["id"], body["reaction_type"]["emoji_type"])
        if (found := _REACTION.match(path)) is not None:
            self.reactions.remove(self._placed.pop(found["reaction"]))
            return {}
        if method == "DELETE" and (found := _MESSAGE.match(path)) is not None:
            return self._recall(found["id"])
        if (found := _MESSAGE.match(path)) is not None:
            item = self.messages.get(found["id"])
            return {"items": [item, *self.forwards.get(found["id"], [])] if item is not None else []}
        if (found := _MEMBERS.match(path)) is not None:
            members = self.chats.get(found["id"], {}).get("members", {})
            return {"items": [{"member_id": key, "name": name} for key, name in members.items()], "has_more": False}
        if (found := _CHAT.match(path)) is not None:
            chat = self.chats.get(found["id"], {})
            return {
                "name": chat.get("name", ""), "owner_id": chat.get("owner", ""),
                "user_manager_id_list": list(chat.get("managers", ())), "chat_mode": "group",
            }
        if path == "/open-apis/contact/v3/users/basic_batch":
            return {"users": [
                {"user_id": open_id, "name": self.names[open_id]} for open_id in body["user_ids"] if open_id in self.names
            ]}
        if path == "/open-apis/im/v1/images":
            return {"image_key": self._upload("img", kwargs["upload"].content)}
        if path == "/open-apis/im/v1/files":
            return {"file_key": self._upload("file", kwargs["upload"].content)}
        if path == "/open-apis/cardkit/v1/cards":
            if self.card_refusals:
                raise self.card_refusals.pop(0)
            card_id = f"card_{len(self.cards) + 1}"
            self.cards[card_id] = json.loads(body["data"])
            return {"card_id": card_id}
        if (found := _CARD.match(path)) is not None:
            await self._change_card(found["id"], body)
            self.cards[found["id"]] = json.loads(body["card"]["data"])
            return {}
        if (found := _CARD_TEXT.match(path)) is not None:
            card = await self._change_card(found["id"], body)
            [element] = [item for item in card["body"]["elements"] if item.get("element_id") == found["element"]]
            element["content"] = body["content"]
            self.card_writes.setdefault(found["id"], []).append(body["content"])
            return {}
        if (found := _CARD_ELEMENT.match(path)) is not None:
            card = await self._change_card(found["id"], body)
            elements = card["body"]["elements"]
            [position] = [index for index, item in enumerate(elements) if item.get("element_id") == found["element"]]
            elements[position] = json.loads(body["element"])
            return {}
        if (found := _CARD_SETTINGS.match(path)) is not None:
            card = await self._change_card(found["id"], body)
            card.setdefault("config", {}).update(json.loads(body["settings"])["config"])
            return {}
        raise AssertionError(f"假平台没有这个接口：{method} {path}")

    async def download(self, path: str, **kwargs: Any) -> Download:
        self.calls.append({"method": "GET", "path": path, **kwargs})
        found = _RESOURCE.match(path)
        assert found is not None, path
        return self.resources[found["key"]]

    def person_of(self, posted: Posted) -> str:
        """这条消息是发给哪个人的：按 open_id 发和发进他的单聊会话都算。发进群里的给空串。"""
        if posted.receive_id_type == "open_id":
            return posted.receive_id
        return next((open_id for open_id, chat_id in self.private_chats.items() if chat_id == posted.receive_id), "")

    def sent_to(self, receive_id: str) -> list[Posted]:
        """送到这个群或这个人手上的消息。"""
        return [posted for posted in self.posted if receive_id in (posted.receive_id, self.person_of(posted))]

    @property
    def standing(self) -> list[Posted]:
        """发出去之后没有被撤回、现在还在聊天里的消息。"""
        return [posted for posted in self.posted if posted.message_id not in self.recalled]


class Clonoth(FakeClonoth):
    """假的核心，多出接话意愿判断、跨渠道认人和收回授权：verdict 是它下一次给的判断，其余都只记下请求。"""

    def __init__(self) -> None:
        super().__init__()
        self.verdict = IntentVerdict(agreed=True, decided=True, reason="在接话")
        self.judged: list[dict[str, Any]] = []
        self.identity: list[dict[str, Any]] = []
        self.revocations: list[dict[str, Any]] = []
        # 下一次收回授权时算作被收回的那几条。
        self.revoked: list[Any] = []

    async def judge_reply_intent(self, **kwargs: Any) -> IntentVerdict:
        self.judged.append(dict(kwargs))
        return self.verdict

    async def issue_identity_code(self, **kwargs: Any) -> dict[str, Any]:
        self.identity.append({"action": "issue", **kwargs})
        return {"code": "K7M2Q9", "expires_in": 600}

    async def redeem_identity_code(self, **kwargs: Any) -> dict[str, Any]:
        self.identity.append({"action": "redeem", **kwargs})
        return {}

    async def revoke_approval_grants(self, **kwargs: Any) -> list[Any]:
        self.revocations.append(dict(kwargs))
        return list(self.revoked)


def isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in filter(None, _ENV_OVERRIDES):
        monkeypatch.delenv(name, raising=False)


def settings_for(workspace: Path) -> FeishuSettings:
    return FeishuSettings(
        workspace=workspace, supervisor_url="http://clonoth.test", app_id=APP_ID, app_secret="secret",
        base_url=FEISHU_BASE_URL, entry_node_id="feishu.orchestrator",
    )


def new_adapter(workspace: Path, platform: FakeFeishu, client: Clonoth) -> FeishuAdapter:
    adapter = FeishuAdapter(settings_for(workspace), api=platform, client=client)  # type: ignore[arg-type]
    adapter.identify(BOT_OPEN_ID, BOT_NAME)
    return adapter


def configure(adapter: FeishuAdapter, **values: Any) -> None:
    """按键名改热载配置，写进这个工作区的 config/feishu.yaml。"""
    adapter.config.save(adapter.config.document_from(values, adapter.config.raw_document()))


def mention(index: int, open_id: str, name: str) -> dict[str, Any]:
    kind = "bot" if open_id == BOT_OPEN_ID else "user"
    return {"key": f"@_user_{index}", "id": {"open_id": open_id}, "mentioned_type": kind, "name": name}


_sequence = iter(range(1, 1_000_000))


def message_event(
    text: str = "",
    *,
    sender: str = ALICE,
    chat_id: str = ROOM,
    private: bool = False,
    at_bot: bool = False,
    mentions: list[dict[str, Any]] | None = None,
    message_id: str = "",
    message_type: str = "text",
    content: Mapping[str, Any] | None = None,
    sender_type: str = "user",
    **message: Any,
) -> dict[str, Any]:
    """一条收消息事件。at_bot 在正文前加一个 @ 机器人的占位符，和平台给的一样。"""
    number = next(_sequence)
    listed = list(mentions or [])
    body = text
    if at_bot:
        listed.insert(0, mention(99, BOT_OPEN_ID, BOT_NAME))
        body = f"@_user_99 {text}"
    payload = dict(content) if content is not None else {"text": body}
    return {
        "schema": "2.0",
        "header": {
            "event_id": f"ev-{number}", "event_type": events.EVENT_MESSAGE, "create_time": "1700000000000",
            "app_id": APP_ID, "tenant_key": TENANT,
        },
        "event": {
            "sender": {"sender_id": {"open_id": sender}, "sender_type": sender_type, "tenant_key": TENANT},
            "message": {
                "message_id": message_id or f"om_in_{number}",
                "chat_id": private_chat_of(sender) if private else chat_id,
                "chat_type": "p2p" if private else "group",
                "message_type": message_type,
                "content": json.dumps(payload, ensure_ascii=False),
                "mentions": listed,
                "create_time": "1700000000000",
                **message,
            },
        },
    }


def card_action(operator: str, value: Mapping[str, Any]) -> dict[str, Any]:
    number = next(_sequence)
    return {
        "schema": "2.0",
        "header": {
            "event_id": f"cb-{number}", "event_type": events.CALLBACK_CARD_ACTION, "create_time": "1700000000000000",
            "app_id": APP_ID, "tenant_key": TENANT,
        },
        "event": {
            "operator": {"open_id": operator, "tenant_key": TENANT},
            "action": {"tag": "button", "value": dict(value)},
            "host": "im_message",
            "context": {"open_message_id": "om_card", "open_chat_id": "oc_p2p"},
        },
    }


@dataclass
class Stage:
    """一个跑着的适配器，连同它两头的替身。"""

    adapter: FeishuAdapter
    platform: FakeFeishu
    core: Clonoth

    async def receive(self, document: Mapping[str, Any]) -> Any:
        """把一个事件交给适配器，等它在后台处理完，返回它当场给平台的应答。"""
        self.platform.hear(document)
        reply = await self.adapter.handle_event(document)
        await self.adapter.drained()
        return reply

    @property
    def submitted(self) -> dict[str, Any]:
        """最近一次交给核心的那条。"""
        return self.core.submissions[-1]

    def trigger(self, inbound_seq: int = 0) -> TriggerInfo:
        """一次提交登记下的触发，不给序号就是最近那次。"""
        trigger = self.adapter.session_state.get_trigger(inbound_seq or len(self.core.submissions))
        assert trigger is not None
        return trigger

    async def answer(
        self, text: str, *, attachments: list[dict[str, Any]] | None = None, inbound_seq: int = 0,
        event_id: str = "", **context: Any,
    ) -> None:
        """核心对一次提交给出最终回复。event_id 相同就是同一个事件的重放。"""
        trigger = self.trigger(inbound_seq)
        identity = event_id or f"reply-{trigger.inbound_seq}"
        await self.adapter.callbacks.send_reply(trigger, text, attachments or [], delivery_context=DeliveryContext(
            event_id=identity, idempotency_key=identity, source_inbound_seq=trigger.inbound_seq,
            conversation_key=trigger.conversation_key, **context,
        ))
        await self.adapter.drained()

    async def does(self, activity: TaskActivity, *, inbound_seq: int = 0) -> None:
        """核心报来：一次提交的任务里出了一个动静。不等平台那头显示出来。"""
        await self.adapter.callbacks.show_task_activity(self.trigger(inbound_seq), activity)

    async def writes(self, text: str, *, inbound_seq: int = 0) -> None:
        """核心报来：模型对一次提交的回答写到 text 了。不等平台那头显示出来。"""
        await self.adapter.callbacks.show_reply_draft(self.trigger(inbound_seq), text)


@contextlib.asynccontextmanager
async def staged(workspace: Path, **config: Any) -> AsyncIterator[Stage]:
    """在一个空工作区里起一个适配器，config 是开场就写进 config/feishu.yaml 的键。"""
    platform, core = FakeFeishu(), Clonoth()
    adapter = new_adapter(workspace, platform, core)
    try:
        if config:
            configure(adapter, **config)
        yield Stage(adapter, platform, core)
    finally:
        await adapter.close()


Scenario = Callable[[Stage], Awaitable[None]]


def play(workspace: Path, scenario: Scenario, **config: Any) -> None:
    """在一个空工作区里起适配器，跑完一段剧情再关掉。config 是开场的配置。"""

    async def run() -> None:
        async with staged(workspace, **config) as stage:
            await scenario(stage)

    asyncio.run(run())


def family(platform: FakeFeishu) -> None:
    """一个叫「家里」的群：爱丽丝是群主，鲍勃是成员。"""
    platform.chats[ROOM] = {"name": "家里", "owner": ALICE, "members": {ALICE: "爱丽丝", BOB: "鲍勃"}}
    platform.names.update({ALICE: "爱丽丝", BOB: "鲍勃"})


def alias(stage: Stage, open_id: str) -> str:
    return stage.adapter.aliases.user_alias(open_id)


def window(stage: Stage, chat_id: str = ROOM) -> list[str]:
    return [line.text for line in stage.adapter.history[chat_id]]


async def until(ready: Callable[[], Any]) -> None:
    """等后台的处理走到某一步，不等它整个做完。"""
    for _ in range(400):
        if ready():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("等的那一步一直没有发生")
