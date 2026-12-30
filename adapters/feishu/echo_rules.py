"""飞书这一侧的复读边界：只跟纯文字，带着指向的不跟。"""
from __future__ import annotations

from adapters._shared.echo_policy import EchoRules

from .events import IncomingMessage
from .im import MSG_TEXT

# 正文里手写的 @ 语法和 @全体成员 的占位符：原样发回去，平台会当成真的 @。
FEISHU_ECHO_RULES = EchoRules(unsafe_markers=("<at ", "@_all"))


def echo_text(message: IncomingMessage) -> str:
    """这条消息能拿去跟读的原文，跟不了给空串。@ 了谁、引用了哪条的跟出去就指错人了。"""
    if message.message_type != MSG_TEXT or message.mentions or message.parent_id:
        return ""
    return str(message.content.get("text") or "").strip()
