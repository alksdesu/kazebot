"""消息、资源、表情回复、群与成员这些接口的入参和出参。只管拼请求和取字段，重试与凭证在 api 里。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Mapping
from urllib.parse import quote

from .api import TRANSFER_TIMEOUT_SEC, Download, FeishuApi, MalformedReply, Upload

_IM = "/open-apis/im/v1"
_BOT_INFO = "/open-apis/bot/v3/info"
_USER_NAMES = "/open-apis/contact/v3/users/basic_batch"

RECEIVE_CHAT = "chat_id"
RECEIVE_OPEN_ID = "open_id"

MSG_TEXT = "text"
MSG_POST = "post"
MSG_IMAGE = "image"
MSG_FILE = "file"
MSG_AUDIO = "audio"
MSG_MEDIA = "media"
MSG_STICKER = "sticker"
MSG_INTERACTIVE = "interactive"

RESOURCE_IMAGE = "image"
RESOURCE_FILE = "file"

FILE_OPUS = "opus"
FILE_MP4 = "mp4"
FILE_STREAM = "stream"
_FILE_TYPES_BY_SUFFIX = {
    "opus": FILE_OPUS, "mp4": FILE_MP4, "pdf": "pdf",
    "doc": "doc", "docx": "doc", "xls": "xls", "xlsx": "xls", "ppt": "ppt", "pptx": "ppt",
}

# 平台的去重键最长 50 个字符。
UUID_MAX_LENGTH = 50
TEXT_BODY_LIMIT_BYTES = 150 * 1024
# 富文本和卡片的请求体上限，样式标签都算在内。
RICH_BODY_LIMIT_BYTES = 30 * 1024
FILE_UPLOAD_LIMIT_BYTES = 30 * 1024 * 1024
# 回复的那条消息已经撤回或删除。
QUOTED_MESSAGE_GONE = frozenset({230011, 230110})
_LONGEST_RECEIVE_ID = "x" * 64
_NAMES_PER_CALL = 10
_MEMBERS_PER_PAGE = 100


def path_segment(value: str) -> str:
    """拼进路径的一段 ID。平台给的 ID 不含斜杠，转一道是防外面传进来的。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError("接口路径里的 ID 不能为空")
    return quote(text, safe="")


def file_type_of(file_name: str) -> str:
    """按扩展名给上传用的 file_type，不认识的一律当普通文件。"""
    suffix = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""
    return _FILE_TYPES_BY_SUFFIX.get(suffix, FILE_STREAM)


def _required(data: Mapping[str, Any], key: str) -> str:
    value = str(data.get(key) or "")
    if not value:
        raise MalformedReply(f"应答里没有 {key}")
    return value


@dataclass(frozen=True)
class BotInfo:
    open_id: str
    name: str


@dataclass(frozen=True)
class Sent:
    message_id: str
    chat_id: str


@dataclass(frozen=True)
class Member:
    open_id: str
    name: str


@dataclass(frozen=True)
class ChatInfo:
    name: str
    owner_id: str
    managers: frozenset[str]
    # 单聊、普通群还是话题群。
    mode: str
    external: bool


async def bot_info(api: FeishuApi) -> BotInfo:
    document = await api.call("GET", _BOT_INFO, flat=True)
    bot = document.get("bot")
    if not isinstance(bot, dict):
        raise MalformedReply("应答里没有 bot")
    return BotInfo(_required(bot, "open_id"), str(bot.get("app_name") or ""))


def _message_body(msg_type: str, content: Mapping[str, Any], uuid: str) -> dict[str, Any]:
    if len(uuid) > UUID_MAX_LENGTH:
        raise ValueError(f"去重键超过 {UUID_MAX_LENGTH} 个字符")
    # content 是再序列化一次的字符串，直接放对象平台不认。
    body: dict[str, Any] = {"msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False)}
    if uuid:
        body["uuid"] = uuid
    return body


def body_size(msg_type: str, content: Mapping[str, Any]) -> int:
    """这条消息发出去时请求体有多少字节，收件人和去重键按最长的算。"""
    body = {"receive_id": _LONGEST_RECEIVE_ID, **_message_body(msg_type, content, "u" * UUID_MAX_LENGTH)}
    return len(json.dumps(body, ensure_ascii=False).encode("utf-8"))


def _sent(data: Mapping[str, Any]) -> Sent:
    return Sent(_required(data, "message_id"), str(data.get("chat_id") or ""))


async def send_message(
    api: FeishuApi, *, receive_id: str, receive_id_type: str, msg_type: str, content: Mapping[str, Any], uuid: str = "",
) -> Sent:
    """发一条消息。uuid 相同的请求一小时内只成功一次，超时后原样重发不会发重。"""
    data = await api.call(
        "POST", f"{_IM}/messages",
        params={"receive_id_type": receive_id_type},
        body={"receive_id": receive_id, **_message_body(msg_type, content, uuid)},
    )
    return _sent(data)


async def reply_message(
    api: FeishuApi, *, message_id: str, msg_type: str, content: Mapping[str, Any], uuid: str = "",
    in_thread: bool = False,
) -> Sent:
    """引用回复一条消息。被回复的消息在话题里时，回复默认也落在话题里。"""
    body = _message_body(msg_type, content, uuid)
    if in_thread:
        body["reply_in_thread"] = True
    return _sent(await api.call("POST", f"{_IM}/messages/{path_segment(message_id)}/reply", body=body))


async def edit_message(api: FeishuApi, *, message_id: str, msg_type: str, content: Mapping[str, Any]) -> None:
    """整体替换自己发的一条文本或富文本，一条最多改 20 次。"""
    await api.call("PUT", f"{_IM}/messages/{path_segment(message_id)}", body=_message_body(msg_type, content, ""))


async def recall_message(api: FeishuApi, message_id: str) -> None:
    await api.call("DELETE", f"{_IM}/messages/{path_segment(message_id)}")


async def get_message(api: FeishuApi, message_id: str) -> list[dict[str, Any]]:
    """一条消息的内容。合并转发的第一项是它本身，其余是子消息。"""
    data = await api.call("GET", f"{_IM}/messages/{path_segment(message_id)}")
    items = data.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


async def upload_image(api: FeishuApi, content: bytes, *, file_name: str = "image") -> str:
    data = await api.call(
        "POST", f"{_IM}/images",
        upload=Upload({"image_type": "message"}, "image", file_name, content),
        timeout=TRANSFER_TIMEOUT_SEC,
    )
    return _required(data, "image_key")


async def upload_file(
    api: FeishuApi, content: bytes, *, file_name: str, file_type: str = "", duration_ms: int = 0,
) -> str:
    """上传一个文件。file_type 要和之后发消息的类型对得上：opus 配语音，mp4 配视频。"""
    fields = {"file_type": file_type or file_type_of(file_name), "file_name": file_name}
    if duration_ms > 0:
        fields["duration"] = str(duration_ms)
    data = await api.call(
        "POST", f"{_IM}/files", upload=Upload(fields, "file", file_name, content), timeout=TRANSFER_TIMEOUT_SEC,
    )
    return _required(data, "file_key")


async def download_resource(api: FeishuApi, *, message_id: str, key: str, kind: str) -> Download:
    """取别人发来的消息里的图片或文件。表情包和合并转发子消息里的资源取不了。"""
    return await api.download(
        f"{_IM}/messages/{path_segment(message_id)}/resources/{path_segment(key)}", params={"type": kind},
    )


async def add_reaction(api: FeishuApi, *, message_id: str, emoji_type: str) -> str:
    """贴一个表情，返回取消时要用的 reaction_id。"""
    data = await api.call(
        "POST", f"{_IM}/messages/{path_segment(message_id)}/reactions",
        body={"reaction_type": {"emoji_type": emoji_type}},
    )
    return _required(data, "reaction_id")


async def remove_reaction(api: FeishuApi, *, message_id: str, reaction_id: str) -> None:
    await api.call("DELETE", f"{_IM}/messages/{path_segment(message_id)}/reactions/{path_segment(reaction_id)}")


def _id_set(raw: Any) -> frozenset[str]:
    return frozenset(str(item) for item in raw if item) if isinstance(raw, list) else frozenset()


async def chat_info(api: FeishuApi, chat_id: str) -> ChatInfo:
    data = await api.call("GET", f"{_IM}/chats/{path_segment(chat_id)}", params={"user_id_type": "open_id"})
    return ChatInfo(
        name=str(data.get("name") or ""),
        owner_id=str(data.get("owner_id") or ""),
        managers=_id_set(data.get("user_manager_id_list")),
        mode=str(data.get("chat_mode") or ""),
        external=data.get("external") is True,
    )


async def chat_members(api: FeishuApi, chat_id: str) -> list[Member]:
    """群里的全部用户成员，不含机器人。"""
    members: list[Member] = []
    params: dict[str, Any] = {"member_id_type": "open_id", "page_size": _MEMBERS_PER_PAGE}
    while True:
        data = await api.call("GET", f"{_IM}/chats/{path_segment(chat_id)}/members", params=params)
        for item in data.get("items") if isinstance(data.get("items"), list) else ():
            if isinstance(item, dict) and item.get("member_id"):
                members.append(Member(str(item["member_id"]), str(item.get("name") or "")))
        token = str(data.get("page_token") or "")
        # 一页的条数可能比 page_size 多也可能少，取没取完只看 has_more。
        if data.get("has_more") is not True or not token:
            return members
        params = {**params, "page_token": token}


async def user_names(api: FeishuApi, open_ids: Iterable[str]) -> dict[str, str]:
    """按 open_id 取名字。不在通讯录权限范围里的人、外部用户查不到，结果里就没有这一项。"""
    wanted = list(dict.fromkeys(str(item) for item in open_ids if item))
    names: dict[str, str] = {}
    for start in range(0, len(wanted), _NAMES_PER_CALL):
        data = await api.call(
            "POST", _USER_NAMES,
            params={"user_id_type": "open_id"},
            body={"user_ids": wanted[start:start + _NAMES_PER_CALL]},
        )
        for user in data.get("users") if isinstance(data.get("users"), list) else ():
            if isinstance(user, dict) and user.get("user_id") and user.get("name"):
                names[str(user["user_id"])] = str(user["name"])
    return names
