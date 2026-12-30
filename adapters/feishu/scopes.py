"""应用要开的权限：缺哪一项会怎样，现在开了哪些。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Collection

from .api import FeishuApi

_GRANTED_PATH = "/open-apis/application/v6/scopes"
_GRANTED = 1
# 机器人用应用身份调接口，只在用户身份下开的权限帮不上它。
_AS_APP = "tenant"


@dataclass(frozen=True)
class Need:
    # 建议开的那一个，报缺时说的也是它。
    scope: str
    lacking: str
    # 开了这里面任何一个也算数。
    also: tuple[str, ...] = ()

    def met_by(self, granted: Collection[str]) -> bool:
        return self.scope in granted or any(name in granted for name in self.also)


NEEDS: tuple[Need, ...] = (
    Need("im:message.p2p_msg:readonly", "私聊它没反应", ("im:message.p2p_msg",)),
    Need(
        "im:message.group_at_msg:readonly", "群里 @ 它没反应",
        (
            "im:message.group_at_msg", "im:message.group_at_msg.include_bot:readonly",
            "im:message.group_msg", "im:message.group_msg:readonly", "im:message.group_msg.include_bot:read",
        ),
    ),
    Need(
        "im:message.group_msg", "群里只有 @ 才叫得动它，也看不到 @ 之前大家聊了什么",
        ("im:message.group_msg:readonly", "im:message.group_msg.include_bot:read"),
    ),
    Need("im:message:send_as_bot", "一个字都发不出去", ("im:message", "im:message:send")),
    Need("im:message:readonly", "引用和合并转发的内容看不到，图片文件收不下来", ("im:message",)),
    Need("im:resource", "发不了图片和文件", ("im:resource:upload",)),
    Need("im:message.reactions:write_only", "贴不了表情", ("im:message",)),
    Need(
        "im:chat:readonly", "群主群管的身份带不给模型，控制台里群只显示 ID",
        ("im:chat", "im:chat:read", "im:chat.group_info:readonly"),
    ),
    Need(
        "im:chat.members:read", "群里的人只能靠通讯录权限查名字，有人进群也收不到通知、发不出欢迎语",
        ("im:chat", "im:chat:readonly", "im:chat.group_info:readonly"),
    ),
    Need("im:chat.members:bot_access", "被移出群之后，那个群的缓存要等过期才清", ("im:chat", "im:chat:readonly")),
    Need("cardkit:card:write", "审批卡片发不出去，需要审批的操作一律被拒"),
    Need("contact:user.basic_profile:readonly", "私聊的人和转发记录里的人没有名字"),
)


async def granted(api: FeishuApi) -> frozenset[str]:
    """租户已经授权给应用的权限。申请了还没随版本发布的不算。"""
    listed = (await api.call("GET", _GRANTED_PATH)).get("scopes")
    return frozenset(
        str(item.get("scope_name") or "")
        for item in (listed if isinstance(listed, list) else ())
        if isinstance(item, dict)
        and item.get("grant_status") == _GRANTED
        and item.get("scope_type", _AS_APP) == _AS_APP
    ) - {""}


def lacking(granted: Collection[str]) -> dict[str, str]:
    """还没着落的那几项：建议开的权限 → 少了会怎样。"""
    return {need.scope: need.lacking for need in NEEDS if not need.met_by(granted)}
