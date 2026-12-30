"""审批卡片的渲染与反查、引用快捷审批的入口、审批命令与回执的措辞、免审授权的回执与收回。"""
from __future__ import annotations

import re
from typing import Any, Dict, Mapping, Optional
from nonebot.adapters.onebot.v11 import Bot, Event
from adapters._shared import approval_receipts, approvals
from platforms.builtin import QQ_NAPCAT
from platforms.ids import normalize_id, same_id
from ..live_config import live
from ..segments import normalize_message_id

from . import common, identity, message_text, permissions, routing, sending, state


_book_decision = approvals.book_decision
_timed_out = approvals.timed_out


_STATUS_LABELS = approval_receipts.STATUS_LABELS
_decision_not_effective_notice = approval_receipts.not_effective_notice


# 卡片标题同时是“这条消息确实是审批卡片”的唯一证据，改文案要连反查一起改。
_APPROVAL_SUMMARY_HEADER = "【Clonoth 审批请求】"


_APPROVAL_CARD_ID_RE = re.compile(r"ID:\s*([0-9a-fA-F][0-9a-fA-F-]{7,})")


_APPROVAL_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


_APPROVAL_REPLY_UNRESOLVED_HINT = approval_receipts.REPLY_UNRESOLVED_HINT
_GRANT_DURATION_HINT = approval_receipts.GRANT_DURATION_HINT
_REVOKE_HINT = approval_receipts.REVOKE_HINT


# 卡片发给发起这条请求的管理员本人时多这一句：永久授权只有他能拿到。
_PERMANENT_CARD_HINT = "这条是你自己发起的：回「同意 永久」，以后你发起的操作都不再审批，直到私聊发 /审批 收回。"


_GRANT_NOTE_TEXT = approval_receipts.GRANT_NOTE_TEXT
_PERMANENT_FALLBACK_TEXT = approval_receipts.PERMANENT_FALLBACK_TEXT


def _settled_approval_notice(approval_id: str) -> str:
    """引用/决策一条已处理审批时的回执文案。"""
    info = state._adapter.approvals.settled.get(approval_id) or {}
    return approval_receipts.settled_notice(approval_id, info, admin=str(info.get("admin_id") or ""))


def _extract_approval_id_from_text(text: str) -> str:
    """从被引用的审批卡片文本中提取 approval_id 候选；脱钩 pending，取不到返回空串。"""
    if not text:
        return ""
    m = _APPROVAL_CARD_ID_RE.search(text)
    if m:
        return m.group(1)
    m = _APPROVAL_UUID_RE.search(text)
    if m:
        return m.group(0)
    for aid in state._adapter.approvals.known_ids():
        if aid and aid in text:
            return aid
    return ""


async def _resolve_approval_target_by_quoted_text(bot: Bot, reply_message_id: Any) -> approvals.ApprovalReplyTarget:
    """get_msg 拉被引用消息，确认是 bot 自己发出的审批卡片后再取 approval_id。"""
    if reply_message_id is None:
        return approvals.ApprovalReplyTarget()
    try:
        reply_obj = await message_text._get_reply_message(bot, reply_message_id)
    except Exception:
        reply_obj = None
    if not isinstance(reply_obj, dict):
        return approvals.ApprovalReplyTarget()
    text = message_text._message_to_text_generic(message_text._payload_message(reply_obj))
    if _APPROVAL_SUMMARY_HEADER not in text:
        return approvals.ApprovalReplyTarget()
    sender = reply_obj.get("sender")
    sender_id = sender.get("user_id") if isinstance(sender, dict) else None
    if sender_id is None or normalize_message_id(sender_id) != normalize_message_id(getattr(bot, "self_id", None)):
        return approvals.ApprovalReplyTarget()
    return state._adapter.approvals.target_for(_extract_approval_id_from_text(text))


async def _resolve_approval_reply_target(bot: Bot, event: Event) -> approvals.ApprovalReplyTarget:
    """引用快捷审批的唯一入口：先 map 反查，再 get_msg 卡片校验，最后按 opt-in 唯一回退。"""
    book = state._adapter.approvals
    book.prune_expired()
    has_reply, reply_message_id = message_text._event_reply_reference(event)
    if not has_reply:
        return approvals.ApprovalReplyTarget()
    user_id = getattr(event, "user_id", None)
    target = book.resolve_card(reply_message_id, user_id)
    if target.matched():
        return target
    if permissions._can("approval", event):
        target = await _resolve_approval_target_by_quoted_text(bot, reply_message_id)
        if target.matched():
            return target
        if live.approval_reply_unique_fallback:
            only_id = book.unique_pending_for(user_id)
            if only_id:
                return approvals.ApprovalReplyTarget(approval_id=only_id, from_card=True)
    return approvals.ApprovalReplyTarget()


def _approval_summary(
    approval_id: str, operation: str, details: Dict[str, Any], *, recipient: Any = None,
) -> str:
    """生成发给 QQ 管理员 recipient 的审批摘要，限制长度并避免刷屏；请求是他本人发起的，多一句永久授权的说明。"""
    lines = [
        _APPROVAL_SUMMARY_HEADER,
        f"ID: {approval_id}",
        f"操作: {operation or 'unknown'}",
    ]
    for key in ("tool_name", "path", "command", "reason", "safety_level"):
        value = details.get(key)
        if value is not None and value != "":
            lines.append(f"{key}: {str(value)[:1000]}")
    args = details.get("args") or details.get("parameters")
    if args:
        lines.append(f"参数: {str(args)[:1500]}")
    lines.extend([
        "",
        "【快捷审批】直接引用(回复)本消息，发送“同意”或“拒绝”即可。",
        "同意时可带时长，如「同意 2h」：你自己发起的请求，这段时间里免审批；不带按默认时长，「同意 单次」只批这一次。",
    ])
    if recipient is not None and _requested_by(details, recipient):
        lines.append(_PERMANENT_CARD_HINT)
    lines.extend([
        f"或手动发送：/审批 同意 {approval_id}",
        f"　　　　　/审批 拒绝 {approval_id}",
    ])
    return sending._truncate_qq_text("\n".join(lines))


def _requested_by(details: Mapping[str, Any], admin_id: Any) -> bool:
    """这条审批是不是 admin_id 以管理员身份自己发起的。按 supervisor 写进 details 的发起人认，认法和它发永久授权时一致。"""
    auth = details.get("platform_auth")
    if not isinstance(auth, Mapping) or not bool(auth.get("is_admin")):
        return False
    me = _approver(admin_id)
    if str(auth.get("platform") or "").strip().lower() != me["platform"] or not same_id(auth.get("user_id"), me["user_id"]):
        return False
    theirs, mine = normalize_id(auth.get("bot_scope")), normalize_id(me["bot_scope"])
    return not (theirs and mine) or theirs == mine


def _parse_approval_command(text: str) -> Optional[approvals.ApprovalIntent]:
    """解析管理员私聊审批命令：/审批 同意 <ID> [时长]、/同意 <ID 前缀> [时长]。

    引用审批卡片回一个词那条路径不经过这里，仍然免斜杠 —— 卡片在，指向就是唯一的。
    """
    return approvals.parse_decision_command(common._strip_command_prefix(text))


def _is_revoke_command(text: str) -> bool:
    """/审批 收回：收回自己名下生效中的免审授权。和审批命令一样要带斜杠。"""
    return approvals.parse_revoke_command(common._strip_command_prefix(text))


def _resolve_pending_approval_id(token: str, *, decision: str = "") -> tuple[Optional[str], str]:
    """允许管理员用完整 approval_id 或唯一前缀审批；命中已处理条目时告知而非误批。"""
    lookup = state._adapter.approvals.lookup(token)
    if lookup.outcome == approvals.LOOKUP_FOUND:
        return lookup.approval_id, ""
    if lookup.outcome == approvals.LOOKUP_SETTLED:
        return None, _settled_approval_notice(lookup.approval_id)
    return None, approval_receipts.lookup_failure(lookup, decision=decision)


def _approver(user_id: Any) -> Dict[str, str]:
    """提交审批决定时报给 supervisor 的审批人，认法和入站 platform_auth 一致，两边才对得上。"""
    return {
        "platform": QQ_NAPCAT.id,
        "user_id": identity._verified_user_id(user_id),
        "bot_scope": routing._active_bot_scope(),
    }


_minutes_text = approval_receipts.minutes_text
_local_time = approval_receipts.local_time
_grant_receipt = approval_receipts.grant_receipt
_decision_receipt = approval_receipts.decision_receipt
_revoke_receipt = approval_receipts.revoke_receipt


async def _revoke_own_grants(user_id: Any) -> str:
    """收回本人名下生效中的授权，返回回执。"""
    try:
        revoked = await state._adapter.client.revoke_approval_grants(identity=_approver(user_id))
    except Exception as exc:
        common.logger.exception("revoke approval grants on QQ failed: admin=%s", user_id)
        return f"收回授权失败：{exc}"
    common.logger.info("approval grants revoked on QQ: admin=%s count=%s", user_id, len(revoked))
    return _revoke_receipt(len(revoked))
