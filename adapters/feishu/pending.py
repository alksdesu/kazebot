"""准备好交给核心的一条消息，以及连发窗口里把后一条并进前一条的规则。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from adapters._shared import inbound_text, response_policy
from platforms.inbound import InboundFacts

DIRECT = "direct"
AMBIENT = "ambient"


@dataclass
class Pending:
    """附件取回来了、正文拼好了的一条。连发窗口里同一个人接着发的并进它。"""

    bot: Any
    facts: InboundFacts
    text: str
    # 并进前一条时接在后面的那段；空的就是整段正文。
    merge_text: str
    user_text: str
    attachments: list[dict[str, Any]]
    ambient: bool = False
    trigger_source: str = ""
    refs: list[str] = field(default_factory=list)
    mentions: tuple[str, ...] = ()
    # 正文带出的最大群历史序号，-1 是没带历史。
    history_watermark: int = -1
    watermark_generation: int | None = None
    # 这一轮记下的那笔主动回复，最后没交出去要退。
    stamp: float | None = None
    # 回复策略定下的回应方式：照常回、短短回一句，还是当成要办的事。
    action: str = response_policy.ACTION_REPLY
    # 协调器不并自带入口节点的消息；飞书的入口节点由适配进程定，这里恒为空。
    entry_node_id: str = ""
    # 落进了连发库，交出去之后要删。
    staged: bool = False

    @classmethod
    def restored(cls, bot: Any, facts: InboundFacts, data: Mapping[str, Any]) -> "Pending":
        """重启前落了盘、还没交出去的一条。群历史窗口和记下的主动回复都在内存里，已经没了。"""
        hints = data.get("route_hints") or {}
        return cls(
            bot=bot, facts=facts,
            text=str(data.get("text") or ""), merge_text=str(data.get("merge_text") or ""),
            user_text=str(data.get("user_text") or ""), attachments=list(data.get("attachments") or []),
            ambient=data.get("response_purpose") == AMBIENT, trigger_source=str(data.get("trigger_source") or ""),
            refs=[str(ref) for ref in hints.get("source_message_refs") or [facts.message_id]],
            mentions=tuple(str(user) for user in data.get("memory_user_ids") or ()),
            action=str(hints.get("response_action") or response_policy.ACTION_REPLY),
            staged=True,
        )

    @property
    def event(self) -> InboundFacts:
        return self.facts

    @property
    def stable_conversation_key(self) -> str:
        return self.facts.conversation.conversation_key

    @property
    def real_conversation_key(self) -> str:
        return self.facts.conversation.real_conversation_key

    @property
    def channel(self) -> str:
        return self.facts.conversation.channel

    @property
    def is_dm(self) -> bool:
        return self.facts.conversation.is_private

    @property
    def sender_id(self) -> str:
        return self.facts.sender.platform_id

    @property
    def message_ref(self) -> str:
        return self.facts.message_id

    @property
    def purpose(self) -> str:
        return AMBIENT if self.ambient else DIRECT

    @property
    def direct_interaction(self) -> bool:
        return not self.ambient

    @property
    def memory_user_ids(self) -> tuple[str, ...]:
        return self.mentions

    @property
    def merge_segment(self) -> str:
        return self.merge_text or self.text

    @property
    def route_hints(self) -> dict[str, Any]:
        return {
            "source_message_refs": list(self.refs), "delivery_purpose": self.purpose,
            "response_action": self.action,
            # 回复没有触发可依的时候（重启之后、子任务的产出），核心带着它回来，适配器照它引用。
            "reply_message_id": self.facts.message_id,
        }

    @property
    def platform_updates(self) -> dict[str, Any]:
        """协调器和连发库按这几个键读。"""
        return {
            "_route_hints": self.route_hints, "_response_purpose": self.purpose, "_trigger_source": self.trigger_source,
        }

    def merge_identity(self) -> tuple[Any, ...] | None:
        """连发窗口按它认是不是同一个人在同一个地方接着说；认不出发送者的不并。"""
        sender = self.facts.sender
        if not sender.platform_id:
            return None
        return (
            self.real_conversation_key, self.facts.self_id, sender.platform_id, sender.group_role, sender.listed_admin,
        )

    def absorb(self, later: "Pending") -> float | None:
        """把同一个人接着发的那条并进来，返回要退掉的那笔主动回复，没有是 None。

        水位留在前一条：后一条带出的新历史行没有拼进来，推过去它们就再也不会交给模型。
        """
        if self.ambient and not later.ambient:
            self.text = inbound_text.as_direct_request(self.text)
        appended = inbound_text.appended(later.user_text, later.merge_segment)
        self.merge_text = f"{self.merge_segment}\n\n{appended}"
        self.text = f"{self.text}\n\n{appended}"
        self.user_text = f"{self.user_text}\n{later.user_text}"
        self.attachments.extend(later.attachments)
        self.refs = list(dict.fromkeys([*self.refs, *later.refs]))
        self.mentions = tuple(dict.fromkeys([*self.mentions, *later.mentions]))
        self.ambient = self.ambient and later.ambient
        self.action = response_policy.merged_action(self.action, later.action)
        # 回复对着的、引用的是最后那条。
        self.facts = later.facts
        self.trigger_source = later.trigger_source
        refunded = self.stamp if self.stamp is not None and self.stamp != later.stamp else None
        self.stamp = later.stamp
        return refunded
