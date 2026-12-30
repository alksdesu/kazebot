"""收到的消息内容换成给模型读的文字，顺带列出里面要另外下载的图片和文件。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .events import IncomingMessage, Mention
from .im import RESOURCE_FILE, RESOURCE_IMAGE

MEDIA_IMAGE = "image"
MEDIA_FILE = "file"
MEDIA_AUDIO = "audio"
MEDIA_VIDEO = "video"

EVERYONE_TEXT = "@全体成员"
_EVERYONE_KEY = "@_all"
# 被 @ 的人在正文里的占位符后面跟序号：@_user_1、@_user_2。
_MENTION_KEY_PREFIX = "@_user_"
# 占位符后面紧跟的那个空格一起认：摘掉 @ 机器人的时候连它一起摘，不留一个开头的空格。
_PLACEHOLDER_RE = re.compile(rf"({re.escape(_MENTION_KEY_PREFIX)}\d+|{re.escape(_EVERYONE_KEY)})( ?)")

_IMAGE_NOTE = "[图片]"
_VIDEO_NOTE = "[视频]"
_NOTES_WITHOUT_DETAIL = {
    "sticker": "[表情包]",
    "interactive": "[卡片消息]",
    "share_chat": "[分享了一个群]",
    "share_user": "[分享了一张个人名片]",
    # 里面的聊天记录要另外取，取回来之前（或者取不回来）只有这一句。
    "merge_forward": "[合并转发的聊天记录]",
}
_CALENDAR_TYPES = frozenset({"share_calendar_event", "calendar", "general_calendar"})


@dataclass(frozen=True)
class Resource:
    # 下载接口的 type 参数：图片一类，文件、语音、视频另一类。
    kind: str
    key: str
    media: str
    name: str = ""
    duration_ms: int = 0


@dataclass(frozen=True)
class Readable:
    text: str
    resources: tuple[Resource, ...] = ()
    # 被 @ 到的其他人的 open_id，按出现的先后。
    mentioned: tuple[str, ...] = ()
    mentions_bot: bool = False
    mentions_everyone: bool = False


def _str(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _named(prefix: str, name: str) -> str:
    return f"[{prefix}：{name}]" if name else f"[{prefix}]"


def _duration_ms(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0


class _Mentions:
    """正文里的 @ 占位符换成看得懂的称呼，边换边记下 @ 了谁。"""

    def __init__(self, message: IncomingMessage, bot_open_id: str, name_of: Callable[[Mention], str]) -> None:
        self._by_key = {mention.key: mention for mention in message.mentions}
        self._bot_open_id = bot_open_id
        self._name_of = name_of
        self.mentioned: list[str] = []
        self.bot = False
        self.everyone = False

    def name(self, key: str, fallback: str = "") -> str:
        """一个占位符该显示成什么。@ 机器人自己的不留字：那只是在叫它，不是话的一部分。

        mentions 里对不上的占位符，富文本自带名字时用它，否则原样留着。
        """
        if key == _EVERYONE_KEY:
            self.everyone = True
            return EVERYONE_TEXT
        mention = self._by_key.get(key)
        if mention is None:
            return f"@{fallback}" if fallback else key
        if mention.open_id == self._bot_open_id:
            self.bot = True
            return ""
        if mention.open_id not in self.mentioned:
            self.mentioned.append(mention.open_id)
        return f"@{self._name_of(mention)}"

    def expand(self, text: str) -> str:
        def shown(match: re.Match[str]) -> str:
            name = self.name(match.group(1))
            return name + match.group(2) if name else ""

        return _PLACEHOLDER_RE.sub(shown, text)


def _post_element(element: Any, mentions: _Mentions, resources: list[Resource]) -> str:
    if not isinstance(element, dict):
        return ""
    tag = element.get("tag")
    if tag in {"text", "md"}:
        return mentions.expand(_str(element.get("text")))
    if tag == "a":
        text, href = _str(element.get("text")), _str(element.get("href"))
        return f"[{text}]({href})" if text and href else text or href
    if tag == "at":
        return mentions.name(_str(element.get("user_id")), _str(element.get("user_name")))
    if tag == "img":
        key = _str(element.get("image_key"))
        if key:
            resources.append(Resource(RESOURCE_IMAGE, key, MEDIA_IMAGE))
        return _IMAGE_NOTE
    if tag == "media":
        key = _str(element.get("file_key"))
        if key:
            resources.append(Resource(RESOURCE_FILE, key, MEDIA_VIDEO))
        return _VIDEO_NOTE
    if tag == "emotion":
        return f"[{_str(element.get('emoji_type'))}]" if element.get("emoji_type") else ""
    if tag == "code_block":
        return f"```{_str(element.get('language'))}\n{_str(element.get('text'))}\n```"
    if tag == "hr":
        return "---"
    return ""


def _post(content: Mapping[str, Any], mentions: _Mentions, resources: list[Resource]) -> str:
    lines = [_str(content.get("title")).strip()]
    paragraphs = content.get("content")
    for paragraph in paragraphs if isinstance(paragraphs, list) else ():
        elements = paragraph if isinstance(paragraph, list) else ()
        lines.append("".join(_post_element(element, mentions, resources) for element in elements))
    return "\n".join(line for index, line in enumerate(lines) if line or index)


def _file_like(content: Mapping[str, Any], media: str, label: str, resources: list[Resource]) -> str:
    key, name = _str(content.get("file_key")), _str(content.get("file_name"))
    duration = _duration_ms(content.get("duration"))
    if key:
        resources.append(Resource(RESOURCE_FILE, key, media, name, duration))
    if media == MEDIA_AUDIO and duration:
        return f"[{label} {max(1, round(duration / 1000))} 秒]"
    return _named(label, name)


def _todo_summary(content: Mapping[str, Any], mentions: _Mentions) -> str:
    summary = content.get("summary")
    return _post(summary, mentions, []) if isinstance(summary, dict) else _str(summary)


def _body(message: IncomingMessage, mentions: _Mentions, resources: list[Resource]) -> str:
    kind, content = message.message_type, message.content
    if kind == "text":
        return mentions.expand(_str(content.get("text")))
    if kind == "post":
        return _post(content, mentions, resources)
    if kind == "image":
        key = _str(content.get("image_key"))
        if key:
            resources.append(Resource(RESOURCE_IMAGE, key, MEDIA_IMAGE))
        return _IMAGE_NOTE
    if kind == "file":
        return _file_like(content, MEDIA_FILE, "文件", resources)
    if kind == "audio":
        return _file_like(content, MEDIA_AUDIO, "语音", resources)
    if kind == "media":
        return _file_like(content, MEDIA_VIDEO, "视频", resources)
    if kind == "folder":
        # 文件夹只拿得到名字，接口下载不了。
        return _named("文件夹", _str(content.get("file_name")))
    if kind in _NOTES_WITHOUT_DETAIL:
        return _NOTES_WITHOUT_DETAIL[kind]
    if kind == "location":
        return _named("位置", _str(content.get("name")))
    if kind == "hongbao":
        return _named("红包", _str(content.get("text")))
    if kind in _CALENDAR_TYPES:
        return _named("日程", _str(content.get("summary")))
    if kind == "video_chat":
        return _named("视频会议", _str(content.get("topic")))
    if kind == "todo":
        return _named("任务", _todo_summary(content, mentions).strip())
    if kind == "vote":
        return _named("投票", _str(content.get("topic")))
    return _named("暂不支持的消息", kind)


def readable(message: IncomingMessage, *, bot_open_id: str, name_of: Callable[[Mention], str]) -> Readable:
    """一条消息读成文字。name_of 决定被 @ 的人怎么称呼。"""
    mentions = _Mentions(message, bot_open_id, name_of)
    resources: list[Resource] = []
    text = _body(message, mentions, resources).strip()
    return Readable(text, tuple(resources), tuple(mentions.mentioned), mentions.bot, mentions.everyone)
