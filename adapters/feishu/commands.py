"""不经过模型、就地处理的指令：查自己的 ID、跨渠道认人、管理指令、文字审批，以及各平台共用的功能指令。"""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Sequence

from adapters._shared import approval_receipts, capability, identity_binding, management_commands
from adapters._shared.command_syntax import command_re, looks_like_command
from adapters._shared.feature_gateway import command_help
from adapters._shared.inbound_text import sanitize_name
from adapters._shared.send_guard import OutboundSendContext, target_key_of
from engine.memory_namespace import conversation_namespace

from .pictures import Pictures
from .targets import TARGET_CHAT, TARGET_USER, real_key

if TYPE_CHECKING:
    from .adapter import FeishuAdapter
    from .inbound import Arrival

WHOAMI = "/我是谁"
_WHOAMI_RE = command_re(("我是谁", "whoami"))
_HELP_RE = command_re(("帮助", "命令", "命令列表", "菜单", "help", "commands"))
_WHOAMI_HELP = "查填名单用的 ID：私聊里报你的 open_id，群里报这个群的 chat_id"
# /帮助 的唯一数据源：加了指令不进这张表，就没人知道它存在。
_CATALOG: tuple[management_commands.HelpEntry, ...] = (
    ("", WHOAMI, _WHOAMI_HELP),
    ("", identity_binding.COMMAND, identity_binding.HELP),
    *management_commands.HELP_MODEL,
    management_commands.HELP_STICKER,
    management_commands.HELP_CLEAR_MEMORY,
    management_commands.HELP_DREAM,
    management_commands.HELP_DEAD_LETTER,
    (capability.CAP_APPROVAL, *approval_receipts.DECIDE_HELP),
    (capability.CAP_APPROVAL, *approval_receipts.REVOKE_HELP),
)
_DEAD_LETTER_EXPOSES = "群和人的真实 ID"
_GROUP_LABEL_CHARS = 40
_ROSTER_LABEL_CHARS = 30
_NO_CLEARABLE_GROUPS = "（无；它还没在任何群里说过话）"
_CLEAR_TIP = "群名查不到或有重名时用群的 chat_id（oc_ 开头）点名，在那个群里发 /我是谁 能看到"
_GROUP_NOT_FOUND = "没找到这个群。"
_GROUP_NAME_SHARED = "有不止一个群叫这个名字，换成群的 chat_id 再试。"


class Commands:
    def __init__(self, adapter: "FeishuAdapter") -> None:
        self._adapter = adapter

    async def handle(self, arrival: "Arrival") -> bool:
        """这条是不是指令。是的话已经处理完、回过话了。"""
        adapter = self._adapter
        facts = arrival.facts
        text = facts.text.strip()
        if not text:
            return False
        answer = self._whoami(arrival, text) or self._help(arrival, text)
        if answer is None:
            answer = await identity_binding.handle(
                adapter.client, text=text, alias=facts.sender.alias,
                conversation_key=facts.conversation.conversation_key, is_private=facts.conversation.is_private,
            )
        if answer is None:
            answer = await self._management(arrival)
        if answer is not None:
            await adapter.reply(arrival, answer, purpose="command")
            return True
        if await adapter.approval.handle_text(arrival, text):
            return True
        return await self._feature(arrival, text)

    def _whoami(self, arrival: "Arrival", text: str) -> str | None:
        """把要填进名单的 ID 告诉本人。群里只报群的：自己的那串当着全群说出来没有必要。"""
        if _WHOAMI_RE.match(text) is None:
            return None
        if arrival.facts.conversation.is_group:
            return f"这个群的 chat_id：{arrival.chat_id}\n想知道你自己的 open_id，私聊我发 {WHOAMI}。"
        admin = "是" if arrival.facts.sender.listed_admin else "不是"
        return f"你的 open_id：{arrival.facts.sender.platform_id}\n你{admin}这个机器人的管理员。"

    def _help(self, arrival: "Arrival", text: str) -> str | None:
        """总命令表，只列这个人用得上的：别人用不上的列出来只会让人去试。"""
        if _HELP_RE.match(text) is None:
            return None
        return command_help(management_commands.help_lines(_CATALOG, self._adapter.gate(arrival.facts)))

    async def _management(self, arrival: "Arrival") -> str | None:
        """模型、记忆、表情包库、卡住的投递。群里要冲着它说才算：没叫它的 /model 可能是说给别的机器人听的。"""
        adapter = self._adapter
        facts = arrival.facts
        text = adapter.inbox.command_text(facts)
        if not looks_like_command(text):
            return None
        gate = adapter.gate(facts)
        if facts.conversation.is_group:
            answer = management_commands.dead_letter_private_only(text, gate=gate, exposes=_DEAD_LETTER_EXPOSES)
        else:
            answer = await management_commands.dead_letter(
                text, gate=gate, store=adapter.outbound, label_of=self._delivery_label,
            )
        if answer is None:
            answer = await self._clear_group_memory(arrival, text, gate)
        if answer is None:
            answer = await management_commands.dream(
                text, gate=gate, client=adapter.client, conversation_key=facts.conversation.conversation_key,
            )
        if answer is None:
            answer = await management_commands.model(text, gate=gate, client=adapter.client)
        if answer is None:
            answer = await management_commands.sticker(
                text, gate=gate, open_store=lambda: adapter.sticker_store, workspace=adapter.settings.workspace,
            )
        return answer

    def _delivery_label(self, key: str) -> str:
        """卡住的那条是发往哪的。名字没查到就给 ID：这份清单只在私聊里给有这项能力的人看。"""
        adapter = self._adapter
        kind, _, identity = target_key_of(key).partition(":")
        if kind == TARGET_CHAT:
            return f"群{adapter.directory.chat_names().get(identity) or identity}"
        if kind == TARGET_USER:
            return f"私聊{adapter.name_of(identity) or identity}"
        return "未知目标"

    async def _clear_group_memory(self, arrival: "Arrival", text: str, gate: capability.Gate) -> str | None:
        """/清除群记忆：群里不带参数清当前群，私聊不带参数给清单，带了群名或 chat_id 就清点名的那个。"""
        wanted = management_commands.clear_group_memory_target(text)
        if wanted is None:
            return None
        if not gate.allows(capability.CAP_CLEAR_MEMORY):
            return gate.denial(capability.CAP_CLEAR_MEMORY, management_commands.UNAVAILABLE)
        conversation = arrival.facts.conversation
        if not wanted:
            if conversation.is_group:
                return management_commands.current_group_cleared(*self._clear_chat_memory(conversation.raw_id))
            # 私聊里没有「本群」：群主的权限到不了这里，这份清单也不该给他看。
            return gate.scope_denied(capability.CAP_CLEAR_MEMORY, None) or await self._clearable_text()
        # 群主的权限只到自己那个群：别的群有没有、叫什么，都不该从这里问得出来。
        reach = self._adapter.known_chats() if gate.sees_target_roster else [gate.requester.group_id]
        names = await self._chat_names([chat_id for chat_id in reach if chat_id])
        named = wanted.casefold()
        matched = [chat_id for chat_id, name in names.items() if wanted == chat_id or name.casefold() == named]
        if len(matched) == 1:
            label = sanitize_name(names[matched[0]] or matched[0], max_len=_GROUP_LABEL_CHARS)
            return management_commands.named_group_cleared(label, *self._clear_chat_memory(matched[0]))
        if not gate.sees_target_roster:
            return capability.CROSS_GROUP_DENIED
        problem = _GROUP_NAME_SHARED if matched else _GROUP_NOT_FOUND
        return f"{problem}\n\n{await self._clearable_text()}"

    def _clear_chat_memory(self, chat_id: str) -> tuple[bool, int]:
        adapter = self._adapter
        # 记忆目录按交给引擎的稳定会话键算，不是按 chat_id。
        namespace = conversation_namespace(adapter.stable_key(real_key(TARGET_CHAT, chat_id)))
        return management_commands.clear_memory_namespace(adapter.settings.workspace, namespace)

    async def _chat_names(self, chat_ids: Sequence[str]) -> dict[str, str]:
        """这些群各叫什么，查不到的给空串。"""
        infos = await asyncio.gather(*(self._adapter.directory.chat(chat_id) for chat_id in chat_ids))
        return {chat_id: info.name if info is not None else "" for chat_id, info in zip(chat_ids, infos)}

    async def _clearable_text(self) -> str:
        names = await self._chat_names(self._adapter.known_chats())
        return management_commands.clearable_groups_text(
            [sanitize_name(name or chat_id, max_len=_ROSTER_LABEL_CHARS) for chat_id, name in names.items()],
            empty=_NO_CLEARABLE_GROUPS, tip=_CLEAR_TIP,
        )

    async def _feature(self, arrival: "Arrival", text: str) -> bool:
        adapter = self._adapter
        facts = arrival.facts
        # 引用一条消息回「完成」「取消」，只有那条真是提醒才算操作提醒；别的引用照常聊天。
        if not await adapter.features.matches_command(adapter.bot, facts, text, facts.reply_to):
            return False
        result: dict[str, Any] | None = await adapter.features.handle_command(adapter.bot, facts, text)
        if result is None:
            return False
        target = adapter.target_of(
            facts.conversation, source=facts.message_id,
            reply_to=facts.message_id if facts.conversation.is_group else "",
        )
        if result.get("control"):
            # 让它安静、让它恢复的指令，回话不能再被安静期拦下。
            target["_quiet_control"] = True
        context = OutboundSendContext(
            idempotency_key=f"feature:{facts.message_id}", conversation_key=facts.conversation.conversation_key,
        )
        answer = str(result.get("text") or "")
        attachments = [item for item in result.get("attachments") or [] if isinstance(item, dict)]

        async def say(pictures: Pictures | None = None) -> None:
            if not answer:
                return
            await adapter.outbox.send_text(target, answer, context=context, pictures=pictures)
            if facts.conversation.is_group:
                adapter.record_bot_line(arrival.chat_id, answer)

        if attachments:
            await adapter.outbox.together(target, attachments, say, context=context)
        else:
            await say()
        return True
