"""群协作的回复策略：判断给出的意愿落成哪种回应，过一遍每分钟上限，记下决定。

功能网关按用到的那两样认：coordinator.allow_response 和 decision。
"""
from __future__ import annotations

from typing import Any, Collection, Mapping

ACTION_IGNORE = "ignore"
ACTION_REACT = "react"
ACTION_SHORT_REPLY = "short_reply"
ACTION_REPLY = "reply"
ACTION_TASK = "task"
# 几条并成一轮时取分量最重的那种。
_BY_WEIGHT = (ACTION_TASK, ACTION_REPLY, ACTION_SHORT_REPLY)
_CONTINUED_REASON = "同一用户正在补充当前请求"
_REACTION_UNDELIVERED_REASON = "表态未送达，改为短答"


def settings_of(metadata: Mapping[str, Any]) -> Mapping[str, Any]:
    return (metadata.get("policy") or {}).get("settings") or {}


def enabled(metadata: Mapping[str, Any]) -> bool:
    return bool(settings_of(metadata).get("response_policy_enabled"))


def response_action(verdict: Any, *, direct: bool, reactions: Collection[str]) -> str:
    """判断落成哪种回应。reactions 是眼下贴得出去的表态，一个都贴不了给空的。

    直接找它的不会被晾着：没判出来、判成不理的，都当成要办的事。
    """
    if not verdict.decided:
        return ACTION_TASK if direct else ACTION_IGNORE
    action = getattr(verdict, "action", ACTION_REPLY) if verdict.agreed else ACTION_IGNORE
    if action == ACTION_IGNORE and direct:
        return ACTION_TASK
    if action == ACTION_REACT and getattr(verdict, "reaction_id", "") not in reactions:
        return ACTION_SHORT_REPLY
    return action


def merged_action(first: str, second: str) -> str:
    """两条并成一轮之后按哪种回应。"""
    actions = {first or ACTION_REPLY, second or ACTION_REPLY}
    return next((action for action in _BY_WEIGHT if action in actions), ACTION_SHORT_REPLY)


def budget_allows(features: Any, metadata: Mapping[str, Any], *, presence_active: bool, direct: bool) -> bool:
    """每分钟回应上限放不放行。开了在场的群由主动回复密度管着，两道限额不叠。"""
    if presence_active:
        return True
    return features.coordinator.allow_response(
        metadata["actor"]["scope"], metadata["policy"]["settings"], direct=direct,
    )


async def settle(
    features: Any,
    bot: Any,
    source: Any,
    verdict: Any,
    metadata: Mapping[str, Any],
    *,
    reactions: Collection[str],
    presence_active: bool,
    density_blocked: bool = False,
) -> str:
    """这一条最后怎么回应，定下来并记进决定记录。"""
    direct = bool(metadata.get("direct"))
    action = response_action(verdict, direct=direct, reactions=reactions)
    # 表态不算开口说话，主动回复满了也照样能贴。
    if density_blocked and action not in (ACTION_IGNORE, ACTION_REACT):
        action = ACTION_IGNORE
    within_budget = action == ACTION_IGNORE or budget_allows(
        features, metadata, presence_active=presence_active, direct=direct,
    )
    if not within_budget:
        action = ACTION_IGNORE
    await features.decision(bot, source, action, verdict.reason)
    return action


async def reaction_undelivered(features: Any, bot: Any, source: Any) -> str:
    """定了只贴表态却没贴上：改成短短回一句，返回改成的那种回应。"""
    await features.decision(bot, source, ACTION_SHORT_REPLY, _REACTION_UNDELIVERED_REASON)
    return ACTION_SHORT_REPLY


async def continued(features: Any, bot: Any, source: Any, waiting_hints: Mapping[str, Any]) -> str:
    """同一个人在补充还没交出去的那条：跟着那条的回应走，不另判一遍。"""
    action = str(waiting_hints.get("response_action") or ACTION_TASK)
    await features.decision(bot, source, action, _CONTINUED_REASON)
    return action
