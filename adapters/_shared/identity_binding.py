"""跨渠道认人的自助指令：在一个渠道的私聊里要一个一次性码，到另一个渠道的私聊里交回来。各平台的适配器共用。"""
from __future__ import annotations

import re
from typing import Any

from adapters._shared.feature_failures import user_failure

COMMAND = "/绑定身份"
HELP = "把你在另一个渠道上的身份认成同一个人（只能私聊）"
_COMMAND_RE = re.compile(r"^[/／](?:绑定身份|身份绑定|bind)(?:\s+(?P<code>\S.*))?$", re.IGNORECASE)
_PRIVATE_ONLY = f"认人要在私聊里做：码发在群里，全群的人都看得见。私聊我发 {COMMAND}。"
_UNVERIFIED = "现在认不出你是谁（比如匿名身份），没法认人。"
_FAILED = "认人这一步没做成，过一会儿再试。"
_LINKED = (
    "认好了：以后你在这两个渠道上找我，我都知道是同一个人，记得的事两边通用，聊天记录还是各放各的。"
    "要解除的话找管理员。"
)


def parse(text: Any) -> str | None:
    """不是这条指令给 None；是的话给后面跟的码，没跟码是空串。"""
    match = _COMMAND_RE.match(str(text or "").strip())
    return None if match is None else (match.group("code") or "").strip()


def _issued_text(issued: Any) -> str:
    code = str(issued["code"])
    minutes = max(1, int(issued["expires_in"]) // 60)
    return (
        f"你的认人码是 {code}，{minutes} 分钟内有效，只能用一次。\n"
        f"到另一个渠道私聊我，发：{COMMAND} {code}\n"
        "别把它给别人：谁把这个码交给我，我就把谁认成你。"
    )


async def handle(client: Any, *, text: Any, alias: str, conversation_key: str, is_private: bool) -> str | None:
    """处理认人指令，返回要回给用户的话；不是这条指令返回 None。

    alias 是发指令的人的匿名别名，认不出人时传空串；conversation_key 是这次私聊的稳定会话键。
    """
    code = parse(text)
    if code is None:
        return None
    if not is_private:
        return _PRIVATE_ONLY
    if not alias:
        return _UNVERIFIED
    try:
        if not code:
            return _issued_text(await client.issue_identity_code(alias=alias, conversation_key=conversation_key))
        await client.redeem_identity_code(alias=alias, conversation_key=conversation_key, code=code)
    except Exception as error:
        return user_failure(error, _FAILED)
    return _LINKED
