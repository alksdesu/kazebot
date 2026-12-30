"""审批：把待放行的操作做成卡片私发给管理员，按钮、引用卡片回一个词或文字指令都能作决定，定案后把卡片换成结果。"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Mapping

from adapters._shared import approval_receipts, capability
from adapters._shared.approvals import (
    DECISION_ALLOW,
    ApprovalReplyTarget,
    DECISION_DENY,
    LOOKUP_FOUND,
    LOOKUP_SETTLED,
    book_decision,
    parse_decision_command,
    parse_reply_decision,
    parse_revoke_command,
    timed_out,
)
from adapters._shared.send_guard import OutboundSendContext, SendError
from clonoth_sdk.types import APPROVAL_ALLOWED
from platforms.builtin import FEISHU
from platforms.inbound import InboundFacts

from . import cardkit
from .api import ApiError, HttpFailed
from .events import CardClick

if TYPE_CHECKING:
    from .adapter import FeishuAdapter
    from .inbound import Arrival

logger = logging.getLogger(__name__)

_TITLE = "需要你批准一个操作"
_DETAIL_FIELDS = ("tool_name", "path", "command", "reason", "safety_level")
_FIELD_LIMIT = 1000
_ARGS_LIMIT = 1500
# 按钮带不了时长，要带时长的走引用回复。
_CARD_NOTE = "也可以引用这张卡片回「同意」或「拒绝」；同意后面能带时长，比如「同意 2h」「同意 单次」「同意 永久」。"
_PENDING_NOTICE = "这个操作需要管理员批准，已经发给管理员了，批准之后我再继续。"
_NO_REVIEWER_COMMENT = "Feishu adapter denied: no admin is configured to review approvals."
_APPROVAL_OFF_COMMENT = "Feishu adapter denied: permissions.capabilities.approval is off."
_UNDELIVERED_COMMENT = "Feishu adapter denied: the approval card could not be delivered to any admin."
_ADMINS_ONLY = "只有管理员能处理审批。"
_SUBMIT_FAILED = "提交审批没成功，过一会儿再试一次。"
_REVOKE_FAILED = "收回授权没成功，过一会儿再试一次。"
_UNREADABLE_CARD = "这张卡片认不出来了。"
_COMMAND_LEADS = ("/", "／")
_DECISIONS = frozenset({DECISION_ALLOW, DECISION_DENY})


@dataclass(frozen=True)
class Outcome:
    """一次决定的结果：回给操作者的回执，和这次决定有没有生效。"""

    text: str
    effective: bool = False

    @property
    def headline(self) -> str:
        """回执的第一行，卡片上的轻提示放不下整段。"""
        return self.text.split("\n", 1)[0]


@dataclass
class _Cards:
    detail: str
    # 管理员的 open_id → 发给他的那张卡片。
    sessions: dict[str, cardkit.CardSession] = field(default_factory=dict)


def _detail(approval_id: str, operation: str, details: Mapping[str, Any]) -> str:
    """卡片正文。发给管理员私聊，路径和命令照实写：看不到真实内容没法判断该不该批。"""
    lines = [f"**操作**：{operation or 'unknown'}"]
    for name in _DETAIL_FIELDS:
        value = details.get(name)
        if value is not None and value != "":
            lines.append(f"**{name}**：{str(value)[:_FIELD_LIMIT]}")
    arguments = details.get("args") or details.get("parameters")
    if arguments:
        lines.append(f"**参数**：{str(arguments)[:_ARGS_LIMIT]}")
    lines.append(f"**编号**：{approval_id}")
    return "\n".join(lines)


class Approvals:
    def __init__(self, adapter: "FeishuAdapter") -> None:
        self._adapter = adapter
        self._cards: dict[str, _Cards] = {}

    def _approver(self, admin_id: str) -> dict[str, str]:
        """报给 supervisor 的审批人，认法和入站的 platform_auth 一致，授权才对得上是谁的。"""
        return {"platform": FEISHU.id, "user_id": admin_id, "bot_scope": self._adapter.account}

    def _admin_name(self, admin_id: str) -> str:
        # 只出现在发给管理员的私聊里；名字没查到时 open_id 至少能在名单里对上是谁。
        return self._adapter.directory.name_of(admin_id) or admin_id

    def _refusal(self, open_id: str) -> str:
        """批不了的人听到的话。档位关着时名单里的人得知道是关了，不是他不够格。"""
        return self._adapter.approver(open_id).denial(capability.CAP_APPROVAL, _ADMINS_ONLY) or _ADMINS_ONLY

    def _settled_notice(self, approval_id: str) -> str:
        info = self._adapter.approvals.settled.get(approval_id) or {}
        admin_id = str(info.get("admin_id") or "")
        return approval_receipts.settled_notice(
            approval_id, info, admin=self._admin_name(admin_id) if admin_id else "",
        )

    async def _deny(self, approval_id: str, comment: str) -> None:
        adapter = self._adapter
        try:
            await adapter.client.approve(approval_id, decision=DECISION_DENY, comment=comment)
        except Exception:
            logger.exception("feishu approval auto-deny failed: id=%s", approval_id)
        adapter.approvals.close(approval_id, decision=DECISION_DENY)
        logger.warning("feishu approval denied without review: id=%s (%s)", approval_id, comment)

    async def request(
        self, approval_id: str, operation: str, details: Mapping[str, Any], *,
        conversation_key: str = "", session_id: str = "",
    ) -> None:
        """挂起一条审批，给每位管理员私发一张卡片。没人能批的直接拒绝：挂着只会等到超时。"""
        adapter = self._adapter
        adapter.config.refresh()
        adapter.approvals.open(
            approval_id, operation=operation, details=dict(details or {}),
            conversation_key=conversation_key, session_id=session_id,
        )
        admins = tuple(adapter.live.admin_users)
        # 档位关掉和名单为空是同一种局面：没有任何人能作出决定。
        if adapter.live.grant_approval == capability.OFF:
            await self._deny(approval_id, _APPROVAL_OFF_COMMENT)
            return
        if not admins:
            await self._deny(approval_id, _NO_REVIEWER_COMMENT)
            return
        detail = _detail(approval_id, operation, details or {})
        card = cardkit.approval_card(approval_id=approval_id, title=_TITLE, detail=detail, note=_CARD_NOTE)
        cards = self._cards.setdefault(approval_id, _Cards(detail))
        delivered = 0
        for admin in admins:
            context = OutboundSendContext(
                idempotency_key=f"approval:{approval_id}:{admin}", conversation_key=conversation_key,
            )
            try:
                message_id, card_id = await adapter.outbox.send_card(
                    adapter.user_target(admin), card, context=context, summary=f"审批 {approval_id}",
                )
            except SendError as error:
                # 这位管理员没和机器人说过话、或者不在应用的可用范围里，卡片送不到他手上。
                logger.warning("feishu approval card not delivered: id=%s %s", approval_id, error)
                continue
            delivered += 1
            adapter.approvals.remember_card(message_id, approval_id, admin)
            if card_id:
                cards.sessions[admin] = cardkit.CardSession(adapter.api, card_id)
        if not delivered:
            self._cards.pop(approval_id, None)
            await self._deny(approval_id, _UNDELIVERED_COMMENT)
            return
        await self._notify_requester(approval_id, conversation_key)

    async def _notify_requester(self, approval_id: str, conversation_key: str) -> None:
        adapter = self._adapter
        if not conversation_key:
            return
        try:
            target = adapter.target_for(conversation_key)
            await adapter.outbox.send_text(target, _PENDING_NOTICE, context=OutboundSendContext(
                idempotency_key=f"approval-notice:{approval_id}", conversation_key=conversation_key,
            ))
        except SendError as error:
            logger.info("feishu approval notice not sent: id=%s %s", approval_id, error)

    async def decide(
        self, approval_id: str, admin_id: str, decision: str, *,
        grant_minutes: int | None = None, grant_permanent: bool = False,
    ) -> Outcome:
        """提交一位管理员的决定。多人同时作决定时只有抢到的那位能提交。

        grant_minutes 是同意时带的时长：None 按策略默认，0 只批这一次；grant_permanent 是同意时要了永久授权。
        """
        adapter = self._adapter
        book = adapter.approvals
        info = await book.claim(approval_id, admin_id, decision)
        if info is None:
            return Outcome(self._settled_notice(approval_id))
        allow = decision == DECISION_ALLOW
        requested_permanent = grant_permanent and allow
        requested_minutes = grant_minutes if allow and not requested_permanent else None
        try:
            receipt = await adapter.client.decide_approval(
                approval_id,
                decision=decision,
                comment=f"Feishu admin {adapter.aliases.user_alias(admin_id)} chose {decision}.",
                approver=self._approver(admin_id),
                grant_minutes=requested_minutes,
                grant_permanent=requested_permanent,
            )
        except Exception:
            # 一次网络错误不该把审批永久吞掉：放回去让人再决定一次。
            await book.release(approval_id, info)
            logger.warning("feishu approval decision not submitted: id=%s", approval_id, exc_info=True)
            return Outcome(_SUBMIT_FAILED)
        operation = str(info.get("operation") or "")
        if not receipt.effective:
            # 别处先定了案：按实际的结果记，不记成这位管理员的决定。
            book.settle(
                approval_id, decision=book_decision(receipt.status, receipt.comment), operation=operation,
                timed_out=timed_out(receipt.status, receipt.comment),
            )
            notice = approval_receipts.not_effective_notice(approval_id, receipt.status)
            self._settle_cards(approval_id, notice, allowed=receipt.status == APPROVAL_ALLOWED)
            logger.info("feishu approval decision had no effect: id=%s status=%s", approval_id, receipt.status)
            return Outcome(notice)
        text = approval_receipts.decision_receipt(
            approval_id, decision, operation, receipt, requested_minutes, requested_permanent,
        )
        handled = f"{'已同意' if allow else '已拒绝'}，由 {self._admin_name(admin_id)} 处理"
        self._settle_cards(approval_id, handled, allowed=allow, own={admin_id: text})
        logger.info(
            "feishu approval decided: id=%s decision=%s grant=%s",
            approval_id, decision, receipt.grant.grant_id if receipt.grant else receipt.grant_note or "-",
        )
        return Outcome(text, effective=True)

    def _settle_cards(
        self, approval_id: str, outcome: str, *, allowed: bool, own: Mapping[str, str] | None = None,
    ) -> None:
        """定案后把发出去的卡片都换成结果，谁也不能再点。own 是个别管理员自己那张上写的话。

        放到后台做：卡片回调只等三秒。
        """
        cards = self._cards.pop(approval_id, None)
        if cards is None or not cards.sessions:
            return
        written = dict(own or {})

        async def replace_all() -> None:
            for admin, session in cards.sessions.items():
                settled = cardkit.settled_approval_card(
                    title=_TITLE, detail=cards.detail, outcome=written.get(admin, outcome), allowed=allowed,
                )
                try:
                    await session.replace(settled)
                except (ApiError, HttpFailed) as error:
                    logger.info("feishu approval card not updated: id=%s %s", approval_id, error)

        self._adapter.spawn(replace_all())

    async def on_card_click(self, click: CardClick) -> dict[str, Any]:
        """有人点了审批卡上的按钮。返回值是回给平台的应答：给点击的人一条轻提示。"""
        adapter = self._adapter
        operator = click.operator
        approval_id = str(click.value.get("approval_id") or "")
        decision = str(click.value.get("decision") or "")
        adapter.config.refresh()
        # 卡片谁都点得到（管理员可能把它转进群里），资格在这里校验。
        if not adapter.may_approve(operator):
            return cardkit.callback_reply(toast=self._refusal(operator), kind=cardkit.TOAST_ERROR)
        if not approval_id or decision not in _DECISIONS:
            return cardkit.callback_reply(toast=_UNREADABLE_CARD, kind=cardkit.TOAST_ERROR)
        outcome = await self.decide(approval_id, operator, decision)
        kind = cardkit.TOAST_SUCCESS if outcome.effective else cardkit.TOAST_WARNING
        return cardkit.callback_reply(toast=outcome.headline, kind=kind)

    async def handle_text(self, arrival: "Arrival", text: str) -> bool:
        """私聊里打字作的审批决定。返回这条是不是冲着审批来的；是的话已经回过话了。"""
        facts = arrival.facts
        if not facts.conversation.is_private:
            return False
        answer = await self._quoted_card_answer(facts, text)
        if answer is None and text.startswith(_COMMAND_LEADS):
            answer = await self._command_answer(facts.sender.platform_id, text[1:])
        if answer is None:
            answer = await self._bare_answer(facts, text)
        if answer is None:
            return False
        await self._adapter.reply(arrival, answer, purpose="approval")
        return True

    async def _quoted_card_answer(self, facts: InboundFacts, text: str) -> str | None:
        """引用自己收到的那张卡片回一个词。卡片在，指的是哪条就没有歧义，所以不用带编号。"""
        adapter = self._adapter
        intent = parse_reply_decision(text)
        if intent is None or not facts.reply_to:
            return None
        admin_id = facts.sender.platform_id
        card = adapter.approvals.resolve_card(facts.reply_to, admin_id)
        if not card.matched() and adapter.live.approval_reply_unique_fallback and adapter.may_approve(admin_id):
            # 引用的认不出是哪张卡片：开了兜底、手上又只剩一条待批，就按那一条算。
            only_id = adapter.approvals.unique_pending_for(admin_id)
            if only_id:
                card = ApprovalReplyTarget(approval_id=only_id, from_card=True)
        if not card.matched():
            return None
        if not adapter.may_approve(admin_id):
            return self._refusal(admin_id)
        if card.approval_id:
            outcome = await self.decide(
                card.approval_id, admin_id, intent.decision,
                grant_minutes=intent.grant_minutes, grant_permanent=intent.grant_permanent,
            )
            return outcome.text
        if card.settled_id:
            return self._settled_notice(card.settled_id)
        return approval_receipts.REPLY_UNRESOLVED_HINT

    async def _bare_answer(self, facts: InboundFacts, text: str) -> str | None:
        """不引用卡片、整句只回一个词。手上没有待批的照常聊天；只剩一条就是冲它来的，分不清就让人指明。"""
        adapter = self._adapter
        admin_id = facts.sender.platform_id
        intent = parse_reply_decision(text[1:] if text.startswith(_COMMAND_LEADS) else text)
        if intent is None or facts.reply_to or not adapter.may_approve(admin_id):
            return None
        approval_id = adapter.approvals.unique_pending_for(admin_id) if adapter.live.approval_bare_verb_unique else ""
        if approval_id:
            outcome = await self.decide(
                approval_id, admin_id, intent.decision,
                grant_minutes=intent.grant_minutes, grant_permanent=intent.grant_permanent,
            )
            return outcome.text
        return approval_receipts.AMBIGUOUS_TARGET_HINT if adapter.approvals.pending_count_for(admin_id) else None

    async def _command_answer(self, admin_id: str, body: str) -> str | None:
        """带引导符的审批指令：同意、拒绝某一条，或者收回自己名下的授权。不是审批指令返回 None。"""
        adapter = self._adapter
        if parse_revoke_command(body):
            return await self._revoke(admin_id) if adapter.may_approve(admin_id) else self._refusal(admin_id)
        intent = parse_decision_command(body)
        if intent is None:
            return None
        if not adapter.may_approve(admin_id):
            return self._refusal(admin_id)
        if intent.duration_error:
            return approval_receipts.GRANT_DURATION_HINT
        lookup = adapter.approvals.lookup(intent.token)
        if lookup.outcome == LOOKUP_SETTLED:
            return self._settled_notice(lookup.approval_id)
        if lookup.outcome != LOOKUP_FOUND:
            return approval_receipts.lookup_failure(lookup, decision=intent.decision)
        outcome = await self.decide(
            lookup.approval_id, admin_id, intent.decision,
            grant_minutes=intent.grant_minutes, grant_permanent=intent.grant_permanent,
        )
        return outcome.text

    async def _revoke(self, admin_id: str) -> str:
        try:
            revoked = await self._adapter.client.revoke_approval_grants(identity=self._approver(admin_id))
        except Exception:
            logger.exception("feishu approval grant revoke failed")
            return _REVOKE_FAILED
        logger.info("feishu approval grants revoked: count=%s", len(revoked))
        return approval_receipts.revoke_receipt(len(revoked))

    def close(self, approval_id: str, *, status: str, comment: str = "") -> None:
        """审批在别处定案或作废：收起本地那条，卡片换成结果。"""
        closed = self._adapter.approvals.close_if_pending(
            approval_id, decision=book_decision(status, comment), timed_out=timed_out(status, comment),
        )
        if closed:
            outcome = approval_receipts.STATUS_LABELS.get(status, "已处理")
            self._settle_cards(approval_id, outcome, allowed=status == APPROVAL_ALLOWED)
            logger.info("feishu approval closed by supervisor: id=%s status=%s", approval_id, status)
