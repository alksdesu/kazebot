"""模型的一条回复渲染成要发的几条飞书消息：分条、提及换成平台写法、按请求体上限截断。正文走富文本里的 Markdown 段。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from adapters._shared.inbound_text import compact_text
from adapters._shared.outbound import (
    EVERYONE,
    SPLIT_MARKER,
    EmojiPiece,
    MarkerGrammar,
    MentionPiece,
    Piece,
    Rendered,
    TextPiece,
    join_rendered,
    limit_parts,
    mention_as_text,
    resolve_mention,
    split_reply,
    strip_markup,
    tokenize,
)
from platforms.descriptor import ID_STRING

from .im import MSG_POST, RICH_BODY_LIMIT_BYTES, body_size

# 平台自己的提及写法：模型照着历史里的样子直接写出来也认。
MENTION_SYNTAX = r'<at user_id="([\w-]+)">[^<]*</at>'
FEISHU_MARKERS = MarkerGrammar(native_mentions=(MENTION_SYNTAX,))
TRUNCATED_NOTICE = "\n…（太长，后面的没发出来）"
_EVERYONE_ID = "all"
_SUMMARY_CHARS = 60
_TAG = re.compile(r"<[^>\n]+>")
_USER_ID_PREFIXES = ("ou_", "on_")
_POST_LANGUAGE = "zh_cn"


def mention_syntax(open_id: str) -> str:
    return f'<at user_id="{open_id}"></at>'


_POST_MENTION = re.compile(r'<at user_id="([\w-]+)"></at>')


def card_markdown(markdown: str) -> str:
    """渲染给富文本的正文换成卡片里的写法。两边的 Markdown 只有提及不一样，卡片不认 user_id 那种。"""
    return _POST_MENTION.sub(lambda match: f"<at id={match.group(1)}></at>", markdown)


def summary_line(text: str) -> str:
    """会话列表里的那行预览：正文的开头，去掉标签和样式记号。"""
    return compact_text(strip_markup(_TAG.sub("", text), FEISHU_MARKERS), _SUMMARY_CHARS)


def post_content(markdown: str, extra: Sequence[Sequence[Mapping[str, Any]]] = ()) -> dict[str, Any]:
    """一段 Markdown 包成富文本消息的内容。md 段独占一段；extra 是接在后面的段落。"""
    return {_POST_LANGUAGE: {"content": [[{"tag": "md", "text": markdown}], *map(list, extra)]}}


@dataclass(frozen=True)
class RenderedPart:
    """要发的一条：渲染好的 Markdown 正文，和模型点名要发的表情。表情到发送时才去图库挑。"""

    text: str
    emoji: tuple[str, ...] = ()

    @property
    def identity(self) -> str:
        return json.dumps([self.text, list(self.emoji)], ensure_ascii=False)


def _fits(chunks: list[Rendered], limit: int, body_limit: int) -> str | None:
    text = join_rendered(chunks, limit, suffix=TRUNCATED_NOTICE).strip()
    return text if body_size(MSG_POST, post_content(text)) <= body_limit else None


def fit_body(chunks: list[Rendered], *, max_chars: int, body_limit: int = RICH_BODY_LIMIT_BYTES) -> str:
    """拼成一条不超过字数上限、请求体也不超过字节上限的正文。

    字节数要序列化了才知道（汉字、引号、换行各占的字节不一样），放不下就二分着缩字数。
    """
    whole = sum(len(chunk.text) for chunk in chunks)
    ceiling = min(max_chars, whole) if max_chars > 0 else whole
    fitted = _fits(chunks, ceiling, body_limit)
    if fitted is not None:
        return fitted
    low, high, best = 0, ceiling, ""
    while low < high:
        middle = (low + high + 1) // 2
        candidate = _fits(chunks, middle, body_limit) if middle else ""
        if candidate is None:
            high = middle - 1
        else:
            low, best = middle, candidate
    return best


class ReplyRenderer:
    """按飞书的能力渲染模型的回复。alias_to_open_id 把模型写的别名反查成 open_id。

    mention_everyone 不给就不提及全体：谁触发的回复能 @全体成员由调用方定。
    """

    def __init__(
        self,
        *,
        alias_to_open_id: Callable[[str], str | None],
        max_parts: int = 0,
        max_chars: int = 0,
        mention_everyone: bool = False,
        stickers: bool = True,
        body_limit: int = RICH_BODY_LIMIT_BYTES,
    ) -> None:
        self._alias_to_open_id = alias_to_open_id
        self._max_parts = max_parts
        self._max_chars = max_chars
        self._mention_everyone = mention_everyone
        self._stickers = stickers
        self._body_limit = body_limit

    def render(self, text: str) -> list[RenderedPart]:
        """一条回复渲染成要发的几条；正文和表情都没有的不算一条。"""
        parts: list[RenderedPart] = []
        for part in limit_parts(split_reply(text), self._max_parts):
            pieces = tokenize(strip_markup(part, FEISHU_MARKERS, keep_markdown=True), FEISHU_MARKERS)
            chunks = [chunk for piece in pieces for chunk in self._piece(piece)]
            body = fit_body(chunks, max_chars=self._max_chars, body_limit=self._body_limit)
            # 发不了图就没有图库可找，表情标记整个丢掉。
            emoji = tuple(piece.name for piece in pieces if isinstance(piece, EmojiPiece)) if self._stickers else ()
            if body or emoji:
                parts.append(RenderedPart(body, emoji))
        return parts

    def plain(self, text: str) -> str:
        """回复按模型写的样子留档用：去掉发不出去的标记，分条标记换成空格。"""
        return strip_markup(text, FEISHU_MARKERS, keep_markdown=True).replace(SPLIT_MARKER, " ")

    def _piece(self, piece: Piece) -> list[Rendered]:
        if isinstance(piece, TextPiece):
            return [Rendered(piece.text)]
        if isinstance(piece, MentionPiece):
            return self._mention(piece)
        # 表情不进正文：图库里挑中的图另发一条。
        return []

    def _mention(self, piece: MentionPiece) -> list[Rendered]:
        if not piece.tokens:
            return [self._named(piece.platform_id, native=True)] if piece.platform_id else []
        chunks: list[Rendered] = []
        for index, token in enumerate(piece.tokens):
            if index:
                chunks.append(Rendered(" "))
            chunks.append(self._named(token))
        return chunks

    def _named(self, token: str, *, native: bool = False) -> Rendered:
        """native 是模型直接写的平台语法：里面填的常常是别名而不是 open_id，先当名字反查，查不到才当 ID 用。"""
        target = resolve_mention(token, self._alias_to_open_id, id_shape=ID_STRING)
        if target == EVERYONE:
            target = _EVERYONE_ID if self._mention_everyone else ""
        elif not target and native and token.startswith(_USER_ID_PREFIXES):
            target = token
        # 认不出的名字退回成文字：写成平台语法会被当成无效的 @，整条消息发不出去。
        return Rendered(mention_syntax(target), atomic=True) if target else Rendered(mention_as_text(token))
