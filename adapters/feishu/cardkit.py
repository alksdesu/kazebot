"""卡片实体：建卡、按序修改、流式写正文，以及拼卡片用的组件、回答卡和审批卡的结构。"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping, Sequence

from .api import FeishuApi, MalformedReply
from .im import path_segment

_CARDS = "/open-apis/cardkit/v1/cards"
_SCHEMA = "2.0"
_CARD_JSON = "card_json"

# 整张卡片的 JSON 最多这么大，超了建不出来也写不进去。
CARD_LIMIT_BYTES = 30 * 1024

ANSWER_ELEMENT = "answer"
ACTIONS_ELEMENT = "actions"
# 回调里靠它认出是哪一类按钮。
ACTION_APPROVAL = "approval"
ACTION_TASK_STOP = "task_stop"
DECISION_ALLOW = "allow"
DECISION_DENY = "deny"

TOAST_INFO = "info"
TOAST_SUCCESS = "success"
TOAST_ERROR = "error"
TOAST_WARNING = "warning"

# 默认 70 毫秒打一个字，中文回答跟不上模型出字的速度。
_PRINT_FREQUENCY_MS = 30
_PRINT_STEP = 2

# 会被当成 Markdown 语法或标签读的字符：别人写的字要原样显示，得先换成 HTML 实体。
_MARKDOWN_ESCAPES = str.maketrans({char: f"&#{ord(char)};" for char in "&<>*~[]_`\\|#!-+"})
_PANEL_ARROW = "down-small-ccm_outlined"


def _packed(value: Any) -> str:
    """嵌在请求体里的那层 JSON 要先序列化成字符串。"""
    return json.dumps(value, ensure_ascii=False)


def card_size(card: Mapping[str, Any]) -> int:
    """一张卡片的 JSON 占多少字节。汉字、引号、换行各占的不一样，要序列化了才知道。"""
    return len(_packed(card).encode("utf-8"))


def card_message_content(card_id: str) -> dict[str, Any]:
    """用卡片实体发消息时的 content。一个实体只能发送一次。"""
    return {"type": "card", "data": {"card_id": card_id}}


def escape_markdown(text: str) -> str:
    """一段字原样显示在 Markdown 组件里：里面的星号、尖括号不当语法，写了 <at> 也不会真的提及谁。"""
    return text.translate(_MARKDOWN_ESCAPES)


def icon(token: str, color: str = "") -> dict[str, Any]:
    """图标库里的一个图标。"""
    return {"tag": "standard_icon", "token": token, **({"color": color} if color else {})}


def markdown(
    content: str, *, element_id: str = "", prefix: Mapping[str, Any] | None = None, size: str = "",
) -> dict[str, Any]:
    """一段 Markdown。prefix 是行首的图标，size 取 notation 就是小一号的注脚字。"""
    element: dict[str, Any] = {"tag": "markdown", "content": content}
    if element_id:
        element["element_id"] = element_id
    if prefix is not None:
        element["icon"] = dict(prefix)
    if size:
        element["text_size"] = size
    return element


def divider() -> dict[str, Any]:
    return {"tag": "hr"}


def panel(title: str, elements: Sequence[Mapping[str, Any]], *, expanded: bool) -> dict[str, Any]:
    """能收起来的一块，title 按 Markdown 显示。"""
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {
            "title": {"tag": "markdown", "content": title},
            "vertical_align": "center",
            "icon": {**icon(_PANEL_ARROW), "size": "16px 16px"},
            "icon_position": "right",
            "icon_expanded_angle": -180,
        },
        "border": {"color": "grey", "corner_radius": "5px"},
        "vertical_spacing": "4px",
        "padding": "4px 8px 8px 8px",
        "elements": [dict(element) for element in elements],
    }


def chart(spec: Mapping[str, Any]) -> dict[str, Any]:
    """一张图表，spec 是 VChart 的图表定义。"""
    return {"tag": "chart", "chart_spec": dict(spec)}


def picture(image_key: str) -> dict[str, Any]:
    """单独一张图。"""
    return markdown(f"![图片]({image_key})")


def image_grid(mode: str, image_keys: Sequence[str]) -> dict[str, Any]:
    """几张图拼成一组，mode 是平台的拼法。"""
    return {
        "tag": "img_combination",
        "combination_mode": mode,
        "img_list": [{"img_key": key} for key in image_keys],
    }


def callback_button(
    label: str, value: Mapping[str, Any], *, style: str = "default", size: str = "", disabled: bool = False,
) -> dict[str, Any]:
    """点了回调给应用的按钮，value 原样带回来。"""
    button: dict[str, Any] = {
        "tag": "button",
        "type": style,
        "text": {"tag": "plain_text", "content": label},
        "behaviors": [{"type": "callback", "value": dict(value)}],
    }
    if size:
        button["size"] = size
    if disabled:
        button["disabled"] = True
    return button


def columns(*cells: tuple[str, Sequence[Mapping[str, Any]]], element_id: str = "") -> dict[str, Any]:
    """横着排的几栏，每栏是 (宽度, 组件)：宽度取 weighted 占满剩下的，auto 按内容。"""
    return {
        "tag": "column_set",
        **({"element_id": element_id} if element_id else {}),
        "columns": [
            {
                "tag": "column", "width": width, "vertical_align": "center",
                **({"weight": 1} if width == "weighted" else {}),
                "elements": [dict(element) for element in elements],
            }
            for width, elements in cells
        ],
    }


def card(
    elements: Sequence[Mapping[str, Any]], *, streaming: bool = False, summary: str = "",
    header: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """一张卡片的外壳。summary 是会话列表里的那行预览。"""
    config: dict[str, Any] = {"streaming_mode": streaming, "update_multi": True, "width_mode": "fill"}
    if streaming:
        config["streaming_config"] = {
            "print_frequency_ms": {"default": _PRINT_FREQUENCY_MS},
            "print_step": {"default": _PRINT_STEP},
            # 新内容到了就把上一批没打完的立刻显示出来，不然模型出字快时越积越多。
            "print_strategy": "fast",
        }
    if summary or streaming:
        # 流式时摘要留空，会话列表里显示平台默认的「生成中」。
        config["summary"] = {"content": summary}
    shell: dict[str, Any] = {"schema": _SCHEMA, "config": config}
    if header is not None:
        shell["header"] = dict(header)
    shell["body"] = {"elements": [dict(element) for element in elements]}
    return shell


def answer_element(content: str) -> dict[str, Any]:
    """流式写答案的那个文本组件。"""
    return markdown(content, element_id=ANSWER_ELEMENT)


def answer_card(*, content: str = "", streaming: bool = False, summary: str = "") -> dict[str, Any]:
    """承载一条回答的卡片：没有标题栏，只有一段 Markdown，看起来接近普通消息气泡。"""
    return card([answer_element(content)], streaming=streaming, summary=summary)


def streaming_settings(*, streaming: bool, summary: str = "") -> dict[str, Any]:
    """开关流式用的配置。关的时候把摘要换成正文开头，会话列表里就不再停在「生成中」。"""
    return {"config": {"streaming_mode": streaming, "summary": {"content": summary}}}


def _button(label: str, style: str, approval_id: str, decision: str) -> dict[str, Any]:
    return callback_button(
        label, {"action": ACTION_APPROVAL, "approval_id": approval_id, "decision": decision}, style=style,
    )


def _approval_card(title: str, template: str, detail: str, *tail: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": _SCHEMA,
        "config": {"update_multi": True, "summary": {"content": title}},
        "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
        "body": {"elements": [{"tag": "markdown", "content": detail}, *tail]},
    }


def approval_card(*, approval_id: str, title: str, detail: str, note: str = "") -> dict[str, Any]:
    """等人点「同意」或「拒绝」的审批卡，note 是按钮下面的一行小字。点击者有没有资格由回调那头校验：卡片谁都点得到。"""
    buttons = {
        "tag": "column_set",
        "element_id": ACTIONS_ELEMENT,
        "columns": [
            {"tag": "column", "elements": [_button("同意", "primary", approval_id, DECISION_ALLOW)]},
            {"tag": "column", "elements": [_button("拒绝", "danger", approval_id, DECISION_DENY)]},
        ],
    }
    footnote = [{"tag": "markdown", "content": note, "text_size": "notation"}] if note else []
    return _approval_card(title, "orange", detail, buttons, *footnote)


def settled_approval_card(*, title: str, detail: str, outcome: str, allowed: bool) -> dict[str, Any]:
    """处理完的审批卡：按钮换成结果，不能再点。"""
    result = {"tag": "markdown", "element_id": ACTIONS_ELEMENT, "content": outcome}
    return _approval_card(title, "green" if allowed else "grey", detail, result)


def callback_reply(*, toast: str = "", kind: str = TOAST_INFO, card: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """卡片回调的应答：给点击的人一条轻提示，或者把整张卡片换掉；什么都不做就是空对象。"""
    reply: dict[str, Any] = {}
    if toast:
        reply["toast"] = {"type": kind, "content": toast}
    if card is not None:
        reply["card"] = {"type": "raw", "data": dict(card)}
    return reply


async def create_card(api: FeishuApi, card: Mapping[str, Any]) -> str:
    data = await api.call("POST", _CARDS, body={"type": _CARD_JSON, "data": _packed(card)})
    card_id = str(data.get("card_id") or "")
    if not card_id:
        raise MalformedReply("应答里没有 card_id")
    return card_id


class CardSession:
    """一张卡片实体上的修改。序号必须严格递增，同一张卡片的修改排成一队，一个发完再发下一个。"""

    def __init__(self, api: FeishuApi, card_id: str) -> None:
        self._api = api
        self._path = f"{_CARDS}/{path_segment(card_id)}"
        self._lock = asyncio.Lock()
        self._sequence = 0
        self.card_id = card_id

    async def _change(self, method: str, suffix: str, body: dict[str, Any]) -> None:
        async with self._lock:
            # 失败了序号也不退回：请求可能已经被平台收下，退回去重用就是重复的序号。
            self._sequence += 1
            await self._api.call(method, self._path + suffix, body={**body, "sequence": self._sequence})

    async def write_text(self, element_id: str, content: str) -> None:
        """流式写一个文本组件，传到目前为止的全部文字。新文字以旧文字开头时多出来的部分才有打字效果。"""
        await self._change("PUT", f"/elements/{path_segment(element_id)}/content", {"content": content})

    async def update_settings(self, settings: Mapping[str, Any]) -> None:
        await self._change("PATCH", "/settings", {"settings": _packed(settings)})

    async def replace(self, card: Mapping[str, Any]) -> None:
        await self._change("PUT", "", {"card": {"type": _CARD_JSON, "data": _packed(card)}})

    async def replace_element(self, element_id: str, element: Mapping[str, Any]) -> None:
        await self._change("PUT", f"/elements/{path_segment(element_id)}", {"element": _packed(element)})
