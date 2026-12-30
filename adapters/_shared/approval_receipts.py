"""审批决定之后回给管理员的话：同意、拒绝、没生效、查不到，以及免审授权的交代和收回。各平台共用一套说法。"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, Mapping

from clonoth_sdk.types import (
    APPROVAL_ALLOWED,
    APPROVAL_DENIED,
    APPROVAL_EXPIRED,
    APPROVAL_MISSING,
    APPROVAL_PENDING,
    GRANT_NOTE_DISABLED,
    GRANT_NOTE_NO_APPROVER,
    GRANT_NOTE_NO_REQUESTER,
    GRANT_NOTE_NOT_REQUESTER,
    GRANT_NOTE_ONCE,
    GRANT_NOTE_PERMANENT_DISABLED,
    GRANT_NOTE_PERMANENT_NOT_ADMIN,
    ApprovalDecision,
)

from .approvals import (
    DECISION_ALLOW,
    DECISION_DENY,
    DECISION_EXPIRED,
    LOOKUP_AMBIGUOUS,
    LOOKUP_NO_TOKEN,
    ApprovalLookup,
)
from .inbound_text import CST

STATUS_LABELS: Mapping[str, str] = MappingProxyType({
    APPROVAL_ALLOWED: "已同意",
    APPROVAL_DENIED: "已拒绝",
    APPROVAL_EXPIRED: "已失效",
    APPROVAL_PENDING: "仍待处理",
    APPROVAL_MISSING: "审批不存在",
})

# 引用了审批卡片但反查不出可决策目标时的回执：区别于“这就是一句普通聊天”。
REPLY_UNRESOLVED_HINT = (
    "这条审批已不在待处理列表（可能已被处理或已超时）。"
    "要处理其它审批请手动发送：/审批 同意 <ID>。"
)

GRANT_DURATION_HINT = (
    "时长写法不对，这条审批没有处理。时长跟在审批 ID 后面，只认整数加单位："
    "30m、2h、1d、45分钟、2小时；只批这一次写「单次」，一直免审到收回写「永久」。\n"
    "例：/审批 同意 <ID> 2h"
)

REVOKE_HINT = "提前收回：私聊发送 /审批 收回"
AMBIGUOUS_TARGET_HINT = (
    "这条私聊有待审批，但无法安全确定目标。请引用审批卡片回复，"
    "或发送：/审批 同意 <ID>（后面可以加时长，如 2h）。"
)
# 总命令表里的两行：(写法, 说明)。
DECIDE_HELP = (
    "/审批 同意 <ID> [时长]",
    "处理审批；时长如 2h、30分钟、单次，自己发起的请求同意后这段时间免审，写「永久」就一直免审到收回（只能私聊）",
)
REVOKE_HELP = ("/审批 收回", "收回你名下生效中的免审授权（只能私聊）")

GRANT_NOTE_TEXT: Mapping[str, str] = MappingProxyType({
    GRANT_NOTE_ONCE: "只同意了这一次，没有生成授权。",
    GRANT_NOTE_DISABLED: "只同意了这一次：策略的默认时长是 0，不带时长不授权；要授权就带上时长，例如「同意 30m」。",
    GRANT_NOTE_NOT_REQUESTER: "这条请求不是你发起的，只同意了这一次，没有生成授权。",
    GRANT_NOTE_NO_REQUESTER: "查不到这条请求是谁发起的，只同意了这一次，没有生成授权。",
    GRANT_NOTE_NO_APPROVER: "认不出审批人的身份，只同意了这一次，没有生成授权。",
    GRANT_NOTE_PERMANENT_NOT_ADMIN: "永久授权只给管理员名单里的人，只同意了这一次，没有生成授权。",
    GRANT_NOTE_PERMANENT_DISABLED: "策略关掉了永久授权，只同意了这一次，没有生成授权。",
})

# 要了永久、退成限时授权时补的一句，{minutes} 是实际给的时长。
PERMANENT_FALLBACK_TEXT: Mapping[str, str] = MappingProxyType({
    GRANT_NOTE_PERMANENT_NOT_ADMIN: "永久授权只给管理员名单里的人，这次按上限 {minutes}授权。",
    GRANT_NOTE_PERMANENT_DISABLED: "策略关掉了永久授权，这次按上限 {minutes}授权。",
})

_DAYS_LIKE_ID_RE = re.compile(r"([0-9]+)[dD]")
_SETTLED_LABELS: Mapping[str, str] = MappingProxyType({DECISION_ALLOW: "已同意", DECISION_DENY: "已拒绝"})


def minutes_text(minutes: int) -> str:
    if minutes and minutes % 1440 == 0:
        return f"{minutes // 1440} 天"
    if minutes and minutes % 60 == 0:
        return f"{minutes // 60} 小时"
    return f"{minutes} 分钟"


def local_time(moment: datetime) -> str:
    return moment.astimezone(CST).strftime("%Y-%m-%d %H:%M")


def not_effective_notice(approval_id: str, status: str) -> str:
    """这次决定没有生效时的回执：别处已经定案、已超时，或 supervisor 上查无此审批。"""
    label = STATUS_LABELS.get(status) or status or "未知"
    return f"该审批已被处理，当前状态：{label}（{approval_id}）"


def settled_notice(approval_id: str, info: Mapping[str, Any] | None, *, admin: str = "") -> str:
    """决定一条已经处理过的审批时的回执。admin 是处理它的管理员怎么称呼，不是人处理的就不提。"""
    record = info or {}
    decision = str(record.get("decision") or "")
    if decision == DECISION_EXPIRED:
        label = "已超时失效" if record.get("timed_out") else "已失效"
    else:
        label = _SETTLED_LABELS.get(decision, "已处理")
    by = f"，由管理员 {admin}" if admin else ""
    return f"该审批已被处理：{approval_id}（{label}{by}）。"


def lookup_failure(lookup: ApprovalLookup, *, decision: str = "") -> str:
    """按 ID 没查到待审批时的回执。查到的是已处理的那条时由 settled_notice 答。"""
    if lookup.outcome == LOOKUP_NO_TOKEN:
        return "缺少审批 ID。"
    if lookup.outcome == LOOKUP_AMBIGUOUS:
        return f"审批 ID 前缀不唯一：{lookup.token}"
    days = _DAYS_LIKE_ID_RE.fullmatch(lookup.token)
    if days and decision == DECISION_ALLOW:
        # 「1d」「300d」既像 ID 前缀又像时长，按 ID 查过了；查不到就把时长该怎么写说清楚。
        return (
            f"没有找到待审批 ID：{lookup.token}。要带时长就写在 ID 后面：/审批 同意 <ID> {lookup.token}；"
            f"不指定 ID 时把单位写成「天」，例如「同意 {days[1]}天」。"
        )
    return f"没有找到待审批 ID：{lookup.token}"


def grant_receipt(
    result: ApprovalDecision, requested_minutes: int | None, requested_permanent: bool = False,
) -> str:
    """同意之后授权的交代：生成了就写到期时间（或永久）和怎么收回，没生成、没按要的给就说为什么。"""
    grant = result.grant
    if grant is not None and grant.permanent:
        lines = ["已授权：以后你发起的操作都不再审批，敏感操作也一样，直到收回；移出管理员名单后自动失效。"]
        if not requested_permanent:
            lines.append("你原有的是永久授权，照旧有效。")
        lines.append(REVOKE_HINT)
        return "\n".join(lines)
    if grant is None or grant.until is None:
        return GRANT_NOTE_TEXT.get(result.grant_note, "")
    lines = [f"已授权到 {local_time(grant.until)}：这段时间里你发起的操作免审批，敏感操作也一样。"]
    fallback = PERMANENT_FALLBACK_TEXT.get(result.grant_note) if requested_permanent else None
    if fallback:
        lines.append(fallback.format(minutes=minutes_text(grant.minutes)))
    elif requested_minutes is not None and grant.minutes < requested_minutes:
        lines.append(f"要的时长超过了上限，按上限 {minutes_text(grant.minutes)}授权。")
    if grant.issued_at is not None and grant.until > grant.issued_at + timedelta(minutes=grant.minutes):
        lines.append("你原有的授权到期更晚，到期时间沿用原来的。")
    lines.append(REVOKE_HINT)
    return "\n".join(lines)


def decision_receipt(
    approval_id: str,
    decision: str,
    operation: Any,
    result: ApprovalDecision,
    requested_minutes: int | None,
    requested_permanent: bool = False,
) -> str:
    lines = [
        f"已{('同意' if decision == DECISION_ALLOW else '拒绝')}审批：{approval_id}",
        f"操作：{operation or 'unknown'}",
    ]
    if decision == DECISION_ALLOW:
        grant_text = grant_receipt(result, requested_minutes, requested_permanent)
        if grant_text:
            lines.append(grant_text)
    return "\n".join(lines)


def revoke_receipt(count: int) -> str:
    if count:
        return f"已收回你名下 {count} 条生效中的授权，之后你发起的操作照常审批。"
    return "你名下没有生效中的授权。"
