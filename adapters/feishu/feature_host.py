"""功能网关对飞书的全部依赖。"""
from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any, Iterable, Mapping

from adapters._shared.feature_gateway import TargetConversation
from adapters._shared.send_guard import OutboundSendContext
from adapters._shared.trigger_policy import matched_prefix
from platforms.inbound import InboundFacts

from .pending import Pending
from .targets import TARGET_CHAT, conversation_kind, target_from_real_key, target_id

if TYPE_CHECKING:
    from .adapter import FeishuAdapter


class FeishuFeatureHost:
    """交给网关的事件一律是翻译好的入站事实，所以 event 参数就是 InboundFacts。"""

    def __init__(self, adapter: "FeishuAdapter") -> None:
        self._adapter = adapter

    @property
    def client(self) -> Any:
        return self._adapter.client

    @property
    def event_router(self) -> Any:
        return self._adapter.event_router

    def inbound_facts(self, bot: Any, event: InboundFacts) -> InboundFacts:
        return event

    async def replay_event(self, bot: Any, facts: InboundFacts) -> InboundFacts:
        return facts

    def stable_conversation_key(self, real_conversation_key: str) -> str:
        return self._adapter.stable_key(real_conversation_key)

    def anonymize_text_for_ai(self, text: str) -> str:
        return self._adapter.anonymize(text)

    def message_to_text(self, message: Any, bot_self_id: Any = None) -> str:
        return str(message or "")

    def is_group_allowed(self, group_id: Any) -> bool:
        allowed = self._adapter.live.allowed_chats
        return not allowed or str(group_id) in allowed

    def is_private_allowed(self, event: InboundFacts) -> bool:
        allowed = self._adapter.live.allowed_private_users
        return event.sender.listed_admin or not allowed or event.sender.platform_id in allowed

    def is_direct_bot_interaction(self, event: InboundFacts, bot: Any, text: str) -> bool:
        """这条是不是本人主动找机器人：私聊、被 @、回复它、带触发前缀。只是被它插了话的不算。"""
        if event.conversation.is_private or event.mentions_self or event.reply_to_self:
            return True
        return bool(matched_prefix(text, self._adapter.live.trigger_prefixes))

    def group_trigger_decision_once(self, event: InboundFacts, bot: Any, text: str) -> Any:
        return self._adapter.inbox.decide(replace(event, text=text))

    def get_fallback_bot(self) -> Any:
        return self._adapter.bot

    def request_send_context(self, scope: str, request_identity: str, conversation_key: str = "") -> Any:
        return OutboundSendContext(idempotency_key=f"{scope}:{request_identity}", conversation_key=conversation_key)

    async def group_trigger_text(self, bot: Any, event: InboundFacts) -> str:
        return event.text

    async def event_text_with_forward(self, bot: Any, event: InboundFacts) -> str:
        return event.text

    async def queue_or_submit_ready(self, item: Pending) -> bool:
        return await self._adapter.inbox.deliver(item)

    def describe_target(self, target: Mapping[str, Any]) -> TargetConversation:
        return TargetConversation(
            kind=conversation_kind(target), identity=target_id(target), reply_ref=str(target.get("reply_to") or ""),
        )

    def community_targets(self) -> Iterable[Mapping[str, Any]]:
        """机器人说过话的群，功能网关在这些群里轮询安静期和社区通知。"""
        adapter = self._adapter
        targets = (
            target_from_real_key(real, conversation_key=stable) for stable, real in adapter.routes.items()
        )
        return [
            target for target in targets
            if target is not None and target["kind"] == TARGET_CHAT and self.is_group_allowed(target["id"])
        ]

    def staged_event_fields(self, event: Any) -> Mapping[str, Any]:
        return {}

    def restore_inbound(
        self, bot: Any, event: Any, data: Mapping[str, Any], facts: InboundFacts, actor: dict[str, Any],
    ) -> Pending:
        return Pending.restored(bot, facts, data)

    async def send_text(self, bot: Any, target: Mapping[str, Any], text: str, *, send_context: Any = None) -> Any:
        return await self._adapter.outbox.send_text(dict(target), text, context=send_context)
