"""出站：模型的一条回复变成几条飞书消息发出去，每条都受防重保护。附件、表情包、卡片、图表、配图和表态也在这里。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Sequence

from adapters._shared.inbound_text import bot_history_line, compact_text
from adapters._shared.outbound import extract_reactions, pick_reaction, planned_stickers, sticker_segment
from adapters._shared.recent_keys import Remembered
from adapters._shared.send_guard import (
    AmbiguousAckError,
    AttachmentBatchError,
    IdempotencyClaim,
    MessagePlan,
    OutboundSendContext,
    SendContractError,
    SendError,
    SendNotStartedError,
    adopt_delivery_context,
    idempotency_key,
    image_content_identity,
    protected_claim_send,
)
from adapters._shared.task_receipts import KIND_FILE, KIND_MESSAGE, STATUS_SENT, claimed_status
from engine.attachments import resolve_attachment_file
from stickers import files as sticker_files
from stickers.store import Sticker

from . import cardkit, im, rich_reply
from .api import FAULT_RETRY, ApiError, HttpFailed
from .outbound import RenderedPart, ReplyRenderer, card_markdown, post_content, summary_line
from .pictures import GROUP_MAX, IMAGE_LIMIT_BYTES, Loaded, Pictures, beside_text, without
from .targets import address, is_chat, may_mention_everyone, target_id, target_identity

if TYPE_CHECKING:
    from .adapter import FeishuAdapter
    from .streaming import ReplyDraft

logger = logging.getLogger(__name__)

# 驱动认的表态，键是平台的 emoji_type。目录外的 ID 平台不收，模型写了也会被丢掉。
REACTIONS: Mapping[str, str] = MappingProxyType({
    "THUMBSUP": "点赞", "OK": "好的", "DONE": "完成", "THANKS": "感谢", "HEART": "爱心", "APPLAUSE": "鼓掌",
    "MUSCLE": "加油", "THINKING": "思考", "WOW": "惊讶", "LOL": "大笑", "SOB": "大哭", "FACEPALM": "捂脸",
    "PARTY": "庆祝", "Fire": "火",
})

# 平台按去重键保一小时；留出余量，过了这个点同一个键再发就可能发重。
_DEDUPE_SAFE_SEC = 45 * 60.0
_FIRST_TRIES_KEPT = 5000
_HELD_ADDRESSES_KEPT = 5000
_REACTED_KEPT = 2000
_GRID_SUMMARY = "[图片]"

SendOperation = Callable[[str], Awaitable[im.Sent]]


def dedupe_uuid(key: str) -> str:
    """防重键压成平台去重键：同一条逻辑消息每次重发都是同一个值。"""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:im.UUID_MAX_LENGTH]


def _refused(error: ApiError) -> SendError:
    # 平台明确答了不收，这一条肯定没发出去。限流、平台故障过一会儿再发，其余的重发也是同一个结果。
    return SendError(
        f"飞书没有收下这条消息：{error}", retryable=error.fault == FAULT_RETRY, definitely_not_sent=True, cause=error,
    )


def _not_started(what: str, error: BaseException) -> SendNotStartedError:
    return SendNotStartedError(f"{what}没做成，消息还没发：{error}", cause=error)


def _content_rejected(error: SendError) -> bool:
    """平台明确不收这份内容：原样重发还是同一个结果，换个发法才有用。"""
    return isinstance(error.cause, ApiError) and error.cause.fault != FAULT_RETRY


class Outbox:
    def __init__(self, adapter: "FeishuAdapter") -> None:
        self._adapter = adapter
        self._first_tried: dict[str, float] = {}
        # 去重键 → 回执不明的那次发到了哪。
        self._held_addresses: dict[str, tuple[str, str]] = {}
        # 已经贴过表态的消息。
        self._reacted: Remembered[bool] = Remembered(_REACTED_KEPT)

    def _classifier(self, key: str) -> Callable[[BaseException], SendError]:
        started = self._first_tried.setdefault(key, time.monotonic())
        while len(self._first_tried) > _FIRST_TRIES_KEPT:
            self._first_tried.pop(next(iter(self._first_tried)))

        def classify(error: BaseException) -> SendError:
            if isinstance(error, SendError):
                return error
            if isinstance(error, ApiError):
                return _refused(error)
            if isinstance(error, HttpFailed) and not error.sent:
                return SendNotStartedError(f"请求没到飞书：{error}", cause=error)
            if isinstance(error, HttpFailed) and time.monotonic() - started < _DEDUPE_SAFE_SEC:
                # 回执没回来，但带着同一个去重键重发不会发重。
                return SendError(f"飞书没有应答，稍后带原去重键重发：{error}", retryable=True, cause=error)
            # 认不出的失败一律当回执不明：宁可进死信等人看，也不能冒重复投递的险。
            return AmbiguousAckError(f"不知道飞书收没收下：{error}", cause=error)

        return classify

    async def _claimed(
        self,
        target: Mapping[str, Any],
        key: str,
        send: SendOperation,
        *,
        context: OutboundSendContext,
        journal: str | None = "",
        plan: MessagePlan | None = None,
        kind: str = KIND_MESSAGE,
    ) -> str:
        """按防重键发一条，同一个键只真正发出一次。journal 是记进消息流水的文字，None 是这条先不记。"""
        adapter = self._adapter
        store = adapter.outbound
        receipts = adapter.receipts
        claim = await store.begin(key)
        if not claim.acquired and claim.state == "pending":
            resolved = await store.wait_for_resolution(key)
            claim = await store.begin(key) if resolved is None else IdempotencyClaim(
                key=key, acquired=False, state=resolved,
            )
        if not claim.acquired:
            await receipts.report(context, target, kind, key, claimed_status(claim.state))
            message_id = await store.sent_message_id(key)
            if plan is not None:
                await adapter.stickers.settle(plan.delivery_id)
            await adapter.features.bind_reminder_message(adapter.bot, target, context, message_id)
            return message_id or f"idempotent:{key}"
        classify = self._classifier(key)
        sent = await receipts.tracked(
            lambda: protected_claim_send(
                store, claim, lambda: send(dedupe_uuid(key)),
                classify=classify, message_id_getter=lambda result: result.message_id,
            ),
            classify=classify, context=context, target=target, kind=kind, key=key,
        )
        self._first_tried.pop(key, None)
        if plan is not None:
            await adapter.stickers.settle(plan.delivery_id)
        adapter.remember_sent(sent.message_id)
        if journal is not None:
            await adapter.features.record_outbound(adapter.bot, target, journal, sent.message_id)
        await adapter.features.bind_reminder_message(adapter.bot, target, context, sent.message_id)
        return sent.message_id

    async def _post(self, target: Mapping[str, Any], msg_type: str, content: Mapping[str, Any], uuid: str) -> im.Sent:
        api, routes = self._adapter.api, self._adapter.routes
        quoted = str(target.get("reply_to") or "")
        if quoted:
            try:
                return await im.reply_message(api, message_id=quoted, msg_type=msg_type, content=content, uuid=uuid)
            except ApiError as error:
                if error.code not in im.QUOTED_MESSAGE_GONE:
                    raise
        receive_id, receive_type = self._held_addresses.pop(uuid, None) or address(target, routes.private_chat)
        try:
            sent = await im.send_message(
                api, receive_id=receive_id, receive_id_type=receive_type, msg_type=msg_type, content=content, uuid=uuid,
            )
        except HttpFailed as error:
            if error.sent:
                # 平台可能已经收下，而它按什么范围认去重键没写明：重发要发到同一个地址。
                self._held_addresses[uuid] = (receive_id, receive_type)
                while len(self._held_addresses) > _HELD_ADDRESSES_KEPT:
                    self._held_addresses.pop(next(iter(self._held_addresses)))
            raise
        if receive_type == im.RECEIVE_OPEN_ID:
            routes.remember_private_chat(receive_id, sent.chat_id)
        return sent

    def _key(self, target: Mapping[str, Any], content_identity: str, context: OutboundSendContext) -> str:
        return idempotency_key(
            target_identity(target), content_identity, event_id=context.idempotency_key or context.event_id,
        )

    def _context(self, target: Mapping[str, Any], context: OutboundSendContext | None) -> OutboundSendContext:
        return context or OutboundSendContext(conversation_key=str(target.get("conversation_key") or ""))

    async def post_markdown(
        self, target: Mapping[str, Any], markdown: str, *, context: OutboundSendContext | None = None,
        content_identity: str = "",
    ) -> str:
        """发一条 Markdown 正文，发送策略由调用方核验过。"""
        context = self._context(target, context)
        content = post_content(markdown)
        return await self._claimed(
            target, self._key(target, content_identity or markdown, context),
            lambda uuid: self._post(target, im.MSG_POST, content, uuid),
            context=context, journal=markdown,
        )

    async def post_text(
        self, target: Mapping[str, Any], text: str, *, context: OutboundSendContext | None = None,
    ) -> str:
        """原样发一条纯文字，不当 Markdown 解释。先过群里的发送策略。"""
        adapter = self._adapter
        context = self._context(target, context)
        await adapter.features.check_send(adapter.bot, target)
        return await self._claimed(
            target, self._key(target, f"text:{text}", context),
            lambda uuid: self._post(target, im.MSG_TEXT, {"text": text}, uuid),
            context=context, journal=text,
        )

    async def send_text(
        self, target: Mapping[str, Any], text: str, *, context: OutboundSendContext | None = None,
        pictures: Pictures | None = None,
    ) -> str:
        """发一条通知：先过群里的发送策略，再发出去。pictures 接在字下面，接没接上看它自己的 carried。"""
        adapter = self._adapter
        context = self._context(target, context)
        await adapter.features.check_send(adapter.bot, target)
        message_id = ""
        if pictures is not None:
            message_id = await self._post_illustrated(
                target, text, pictures, context=context, apart=(self._key(target, text, context),),
            )
        return message_id or await self.post_markdown(target, text, context=context)

    async def send_card(
        self, target: Mapping[str, Any], card: Mapping[str, Any], *, context: OutboundSendContext, summary: str,
        journal: bool = True,
    ) -> tuple[str, str]:
        """发一张卡片，返回 (消息 ID, 卡片实体 ID)。

        消息流水一条消息只收第一次写入：字还没定的卡片 journal 给假，定了稿由调用方自己记。
        """
        created: list[str] = []

        async def send(uuid: str) -> im.Sent:
            card_id = await self._create_card(card)
            created.append(card_id)
            return await self._post_card(target, card_id, uuid)

        message_id = await self._claimed(
            target, self._key(target, f"card:{summary}", context), send, context=context,
            journal=summary if journal else None,
        )
        return message_id, created[-1] if created else ""

    async def _create_card(self, card: Mapping[str, Any]) -> str:
        """建一个卡片实体。只在发送里调用：一个实体只能发一次，重试要另建。"""
        try:
            return await cardkit.create_card(self._adapter.api, card)
        except (ApiError, HttpFailed) as error:
            raise _not_started("建卡片", error) from error

    async def _post_card(self, target: Mapping[str, Any], card_id: str, uuid: str) -> im.Sent:
        return await self._post(target, im.MSG_INTERACTIVE, cardkit.card_message_content(card_id), uuid)

    def renderer(self, target: Mapping[str, Any]) -> ReplyRenderer:
        live = self._adapter.live
        return ReplyRenderer(
            alias_to_open_id=self._adapter.aliases.user_real_of,
            max_parts=live.max_reply_parts,
            max_chars=live.message_limit,
            mention_everyone=may_mention_everyone(target),
        )

    def adopt_context(self, target: dict[str, Any], context: OutboundSendContext) -> None:
        """把这次投递的用途和核心点名的引用落到目标上。"""
        reply_ref = adopt_delivery_context(target, context)
        # 触发时记下的目标自己定了引不引用。按会话键还原的没带触发的那条，照旧只看总开关。
        restored = not target.get("source") and not target.get("reply_to")
        if reply_ref and restored and self._adapter.live.reply_to_trigger:
            target["reply_to"] = reply_ref

    async def reply(
        self, target: dict[str, Any], text: str, attachments: list[dict[str, Any]], *,
        context: OutboundSendContext, record: bool, draft: "ReplyDraft | None" = None,
    ) -> None:
        """发一条模型回复，连同它带的附件。头几张图尽量和正文排在同一条里，其余的跟在后面另发。"""
        if text and not attachments:
            await self.deliver(target, text, context=context, record=record, draft=draft)
        elif attachments and not text:
            await self.send_attachments(target, attachments, context=context)
        elif text:
            await self.together(
                target, attachments, lambda pictures: self.deliver(
                    target, text, context=context, record=record, draft=draft, pictures=pictures,
                ),
                context=context,
            )

    async def together(
        self, target: Mapping[str, Any], attachments: list[dict[str, Any]],
        say: Callable[[Pictures | None], Awaitable[Any]], *, context: OutboundSendContext,
    ) -> None:
        """先发正文再发附件。say 拿到能和正文排在一条里的那几张图，排进去了的不再另发。"""
        adapter = self._adapter
        loaded, errors = await self._load_all(attachments)
        pictures = None
        if adapter.live.enable_text_with_images:
            pictures = beside_text(loaded, grid=adapter.live.enable_image_grid)
        await say(pictures)
        if pictures is not None and pictures.carried:
            key = self._key(target, f"pictures:{pictures.identity}", context.child("pictures"))
            await adapter.receipts.report(context, target, KIND_FILE, key, STATUS_SENT, len(pictures.items))
        await self._send_loaded(target, attachments, without(loaded, pictures), errors, context=context)

    async def deliver(
        self, target: dict[str, Any], text: str, *, context: OutboundSendContext, record: bool,
        draft: "ReplyDraft | None" = None, pictures: Pictures | None = None,
    ) -> list[str]:
        """发一条模型回复的正文，返回发出去的每条消息的 ID。

        draft 是这一轮边写边显示的那张卡片，正文定稿在它上面。pictures 接在最后一段字下面，
        接上了记在它自己的 carried 上，没接上由调用方另发。
        """
        adapter = self._adapter
        self.adopt_context(target, context)
        body, reactions = extract_reactions(text)
        renderer = self.renderer(target)
        parts = renderer.render(body)
        if not parts and not reactions:
            return []
        # 表态也是开口：安静期里连它一起拦。
        await adapter.features.check_send(adapter.bot, target)
        await self.react(str(target.get("source") or ""), reactions)
        if not parts:
            return []
        in_chat = is_chat(target)
        chat_id = target_id(target)
        # 清空上下文时还在飞的回复照发，但它是上一段上下文的产物，不能落回刚清空的窗口。
        stale = in_chat and adapter.barriers.is_stale(chat_id, int(context.source_inbound_seq or 0))
        carried = 0
        if draft is not None:
            carried = await draft.settle(parts, transcript=renderer.plain(body), pictures=pictures)
        last = max((index for index, part in enumerate(parts) if part.text), default=-1)
        sent: list[str] = [draft.message_id] if carried else []
        # 这条回复里挑过的图，后面几条不再挑。
        selected: set[str] = set()
        async with adapter.sticker_locks.hold(str(target.get("conversation_key") or "")):
            for index, part in enumerate(parts):
                # 卡片上已经有的正文不再发一遍，那一条点名的表情包照发。
                pending = replace(part, text="") if index < carried else part
                sent.extend(await self._deliver_part(
                    target, pending, index, context=context, selected=selected,
                    pictures=pictures if index == last else None,
                ))
        if in_chat:
            adapter.presence.bot_spoke(chat_id, time.time())
        if record and in_chat and not stale:
            adapter.record_bot_line(chat_id, renderer.plain(body))
        return sent

    async def _deliver_part(
        self, target: Mapping[str, Any], part: RenderedPart, index: int, *,
        context: OutboundSendContext, selected: set[str], pictures: Pictures | None = None,
    ) -> list[str]:
        # 引用只挂在第一条上，条条都引用同一句就成了刷屏；表情包跟在正文后面，也不引用。
        plain = {**target, "reply_to": ""}
        sent: list[str] = []
        if part.text:
            addressed = target if index == 0 else plain
            message_id = ""
            if pictures is not None:
                message_id = await self._post_illustrated(
                    addressed, part.text, pictures, context=context.child(f"part:{index}"),
                    apart=self._part_keys(target, part.text, index, context),
                )
            sent.append(message_id or await self._post_part(addressed, part.text, index, context=context))
        for position, name in enumerate(part.emoji):
            message_id = await self._send_sticker(
                plain, name, context=context.child(f"part:{index}:sticker:{position}"), selected=selected,
            )
            if message_id:
                sent.append(message_id)
        return sent

    async def _post_illustrated(
        self, target: Mapping[str, Any], text: str, pictures: Pictures, *, context: OutboundSendContext,
        apart: Sequence[str],
    ) -> str:
        """一条正文下面接上这几张图，发成一条。发不成给空串，图文照旧分开发。

        apart 是这段正文单独发时用的防重键：已经那样发过、正在发、不知道发没发成的，都不再合成一条。
        """
        adapter = self._adapter
        together = context.child("illustrated")
        key = self._key(target, f"illustrated:{text}:{pictures.identity}", together)
        charted = adapter.live.enable_reply_charts and rich_reply.has_chart(text)
        said = rich_reply.plain(text) if charted else text
        # 拼成一组的图和图表只有卡片画得出来，其余的就是一条普通消息。
        as_card = charted or pictures.tiled

        def card() -> dict[str, Any]:
            body = card_markdown(text)
            written = rich_reply.elements(body) if charted else [cardkit.markdown(body)]
            return cardkit.card([*written, *pictures.elements()], summary=summary_line(said))

        def post() -> dict[str, Any]:
            return post_content(text, pictures.paragraphs())

        if await adapter.outbound.state(key) is None:
            for alone in apart:
                if await adapter.outbound.state(alone) is not None:
                    return ""
            try:
                await pictures.upload(adapter.api)
            except (ApiError, HttpFailed) as error:
                logger.info("feishu pictures not uploaded, the text goes out alone: %s", error)
                return ""
            fits = (
                cardkit.card_size(card()) <= cardkit.CARD_LIMIT_BYTES if as_card
                else im.body_size(im.MSG_POST, post()) <= im.RICH_BODY_LIMIT_BYTES
            )
            if not fits:
                return ""

        async def send(uuid: str) -> im.Sent:
            await self._upload(pictures)
            if as_card:
                return await self._post_card(target, await self._create_card(card()), uuid)
            return await self._post(target, im.MSG_POST, post(), uuid)

        try:
            message_id = await self._claimed(
                target, key, send, context=together, journal=f"{said}\n{pictures.journal}",
            )
        except SendError as error:
            if not _content_rejected(error):
                raise
            logger.info("feishu refused the text with its pictures, they go out apart: %s", error)
            return ""
        pictures.carried = True
        if as_card:
            adapter.card_texts.put(message_id, f"{text}\n{pictures.journal}")
        return message_id

    def _part_keys(
        self, target: Mapping[str, Any], text: str, index: int, context: OutboundSendContext,
    ) -> tuple[str, str]:
        """一条正文不带图时的防重键：普通消息一个，带图表的卡片一个。"""
        return (
            self._key(target, f"part:{index}:{text}", context.child(f"part:{index}")),
            self._key(target, f"card:{rich_reply.plain(text)}", context.child(f"part:{index}:card")),
        )

    async def _upload(self, pictures: Pictures) -> None:
        try:
            await pictures.upload(self._adapter.api)
        except (ApiError, HttpFailed) as error:
            raise _not_started("上传图片", error) from error

    async def _post_part(
        self, target: Mapping[str, Any], text: str, index: int, *, context: OutboundSendContext,
    ) -> str:
        """一条正文。里面有图表就发成卡片；卡片装不下、平台不收时照普通消息发，字不能丢。"""
        adapter = self._adapter
        if adapter.live.enable_reply_charts and rich_reply.has_chart(text):
            said = rich_reply.plain(text)
            card = cardkit.card(rich_reply.elements(card_markdown(text)), summary=summary_line(said))
            if cardkit.card_size(card) <= cardkit.CARD_LIMIT_BYTES:
                try:
                    message_id, _ = await self.send_card(
                        target, card, context=context.child(f"part:{index}:card"), summary=said,
                    )
                except SendError as error:
                    if not _content_rejected(error):
                        raise
                    logger.info("feishu chart card refused, the part goes out as text: %s", error)
                else:
                    # 之后有人引用这张卡片，拿模型写的原文当它说过的话。
                    adapter.card_texts.put(message_id, text)
                    return message_id
        return await self.post_markdown(
            target, text, context=context.child(f"part:{index}"), content_identity=f"part:{index}:{text}",
        )

    async def _send_sticker(
        self, target: Mapping[str, Any], name: str, *, context: OutboundSendContext, selected: set[str],
    ) -> str:
        """模型点名的一张表情包：挑图的结果先冻结进发送计划，重试照原样发、不重新挑；挑不出就不发。"""
        adapter = self._adapter
        conversation_key = str(target.get("conversation_key") or "")

        async def build() -> dict[str, Any]:
            sticker = await adapter.stickers.pick(
                name, conversation_key=conversation_key,
                repeat_window_sec=adapter.live.sticker_repeat_window_sec, selected=selected,
            )
            segments = [sticker_segment(sticker.sha256, sticker.content_sha256)] if sticker is not None else []
            return {
                "processed_segments": segments,
                "send_identity": hashlib.sha256(name.encode("utf-8")).hexdigest(),
                "selected_images": planned_stickers(segments),
                "conversation_key": conversation_key,
            }

        plan = await adapter.outbound.get_or_create_message_plan(
            self._key(target, f"sticker:{name}", context), target, build,
        )
        selected.update(plan.selected_images)
        if not plan.processed_segments:
            return ""
        segment = plan.processed_segments[0]

        async def send(uuid: str) -> im.Sent:
            return await self._post_image(target, await adapter.stickers.load(segment), uuid)

        return await self._claimed(target, plan.claim_key, send, context=context, journal=f"[表情:{name}]", plan=plan)

    async def _post_image(self, target: Mapping[str, Any], raw: bytes, uuid: str) -> im.Sent:
        try:
            image_key = await im.upload_image(self._adapter.api, raw)
        except (ApiError, HttpFailed) as error:
            raise _not_started("上传图片", error) from error
        return await self._post(target, im.MSG_IMAGE, {"image_key": image_key}, uuid)

    def sticker_file(self, row: Sticker) -> Path | None:
        """这张图发不发得出去：落在库外的路径、空文件、超过平台上限的都不发。"""
        path = sticker_files.sticker_file(self._adapter.settings.workspace, row.rel_path)
        if path is None:
            return None
        try:
            return path if 0 < path.stat().st_size <= IMAGE_LIMIT_BYTES else None
        except OSError:
            return None

    def read_sticker(self, row: Sticker) -> bytes:
        path = self.sticker_file(row)
        if path is None:
            return b""
        try:
            raw = path.read_bytes()
        except OSError:
            return b""
        return raw if 0 < len(raw) <= IMAGE_LIMIT_BYTES else b""

    async def send_attachments(
        self, target: Mapping[str, Any], attachments: list[dict[str, Any]], *, context: OutboundSendContext,
    ) -> None:
        """模型交付的文件和图片，没有正文的那种。"""
        loaded, errors = await self._load_all(attachments)
        await self._send_loaded(target, attachments, loaded, errors, context=context)

    async def _load_all(self, attachments: Sequence[Mapping[str, Any]]) -> tuple[list[Loaded], list[BaseException]]:
        """把附件都读进来，返回读到的和读不了的。"""
        loaded: list[Loaded] = []
        errors: list[BaseException] = []
        for index, attachment in enumerate(attachments):
            try:
                loaded.append(await self._load_attachment(index, attachment))
            except SendError as error:
                errors.append(error)
        return loaded, errors

    async def _send_loaded(
        self, target: Mapping[str, Any], attachments: list[dict[str, Any]], loaded: Sequence[Loaded],
        errors: list[BaseException], *, context: OutboundSendContext,
    ) -> None:
        """发读进来的附件。全部试过一遍再报错，一个坏文件不拦住其余的；errors 是读的时候就坏了的那几个。"""
        adapter = self._adapter
        target = dict(target)
        self.adopt_context(target, context)
        if loaded or errors:
            # 只有附件的回复也得过安静期，和带字的一样。
            await adapter.features.check_send(adapter.bot, target)
        plain = {**target, "reply_to": ""}
        for batch in self._batches(loaded):
            try:
                await self._send_batch(plain, batch, context=context)
            except SendError as error:
                errors.append(error)
        if errors:
            raise AttachmentBatchError(errors)
        await adapter.features.register_sent_attachments(adapter.bot, target, attachments, context)

    async def _load_attachment(self, index: int, attachment: Mapping[str, Any]) -> Loaded:
        rel_path = str(attachment.get("path") or "")
        path = resolve_attachment_file(self._adapter.settings.workspace, rel_path)
        if path is None:
            raise SendContractError(f"附件不在工作区的 data/ 下，或者文件不存在：{rel_path!r}")
        try:
            raw = await asyncio.to_thread(path.read_bytes)
        except OSError as error:
            raise SendContractError(f"附件读不出来：{rel_path!r}（{error}）") from error
        if not raw:
            raise SendContractError(f"附件是空文件：{rel_path!r}")
        loaded = Loaded(index, str(attachment.get("name") or path.name), raw)
        if not loaded.is_image and len(raw) > im.FILE_UPLOAD_LIMIT_BYTES:
            limit = im.FILE_UPLOAD_LIMIT_BYTES // (1024 * 1024)
            raise SendContractError(f"附件超过飞书 {limit} MB 的上限：{loaded.name}")
        return loaded

    def _batches(self, loaded: Sequence[Loaded]) -> list[list[Loaded]]:
        """附件怎么分成一条条消息：挨着的几张图拼成一组，一组排不下的另起一组；文件各自一条。"""
        grids = self._adapter.live.enable_image_grid
        batches: list[list[Loaded]] = []
        for item in loaded:
            last = batches[-1] if batches else None
            if grids and item.is_image and last is not None and last[-1].is_image and len(last) < GROUP_MAX:
                last.append(item)
            else:
                batches.append([item])
        return batches

    async def _send_batch(
        self, target: Mapping[str, Any], batch: Sequence[Loaded], *, context: OutboundSendContext,
    ) -> None:
        if len(batch) > 1:
            try:
                await self._send_image_grid(target, batch, context=context.child(f"attachment-grid:{batch[0].index}"))
                return
            except SendError as error:
                if not _content_rejected(error):
                    raise
                logger.info("feishu image grid refused, the images go out one by one: %s", error)
        errors: list[BaseException] = []
        for item in batch:
            try:
                await self._send_attachment(target, item, context=context.child(f"attachment:{item.index}"))
            except SendError as error:
                errors.append(error)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise AttachmentBatchError(errors)

    async def _send_image_grid(
        self, target: Mapping[str, Any], images: Sequence[Loaded], *, context: OutboundSendContext,
    ) -> str:
        """几张图拼在一张卡片里发。"""
        pictures = Pictures(tuple(images), grid=True)

        async def send(uuid: str) -> im.Sent:
            await self._upload(pictures)
            card = cardkit.card(pictures.elements(), summary=_GRID_SUMMARY)
            return await self._post_card(target, await self._create_card(card), uuid)

        return await self._claimed(
            target, self._key(target, f"image-grid:{pictures.identity}", context), send, context=context,
            journal=pictures.journal, kind=KIND_FILE,
        )

    async def _send_attachment(
        self, target: Mapping[str, Any], attachment: Loaded, *, context: OutboundSendContext,
    ) -> str:
        raw, name = attachment.raw, attachment.name
        if attachment.is_image:
            return await self._claimed(
                target, self._key(target, image_content_identity(raw), context),
                lambda uuid: self._post_image(target, raw, uuid), context=context, journal=f"[图片: {name}]",
                kind=KIND_FILE,
            )

        async def send(uuid: str) -> im.Sent:
            try:
                file_key = await im.upload_file(self._adapter.api, raw, file_name=name)
            except (ApiError, HttpFailed) as error:
                raise _not_started("上传文件", error) from error
            return await self._post(target, im.MSG_FILE, {"file_key": file_key}, uuid)

        digest = hashlib.sha256(raw).hexdigest()
        return await self._claimed(
            target, self._key(target, f"file:sha256:{digest}", context), send, context=context,
            journal=f"[文件: {name}]", kind=KIND_FILE,
        )

    async def react(self, message_id: str, reactions: list[str]) -> bool:
        """在一条消息上贴一个表态，返回贴没贴上。表态是点缀：关着、认不出、贴不上都不拦正文。

        一条消息只贴一个：模型能一次写好几个标记，中间回复和最终回复还会各解析一遍。
        """
        if not message_id or not reactions or not self._adapter.live.enable_reactions or message_id in self._reacted:
            return False
        emoji_type = pick_reaction(reactions, REACTIONS)
        if not emoji_type:
            return False
        # 先占上再去贴：挨着到的中间回复和最终回复不会各贴一个。
        self._reacted.put(message_id, True)
        try:
            await im.add_reaction(self._adapter.api, message_id=message_id, emoji_type=emoji_type)
        except (ApiError, HttpFailed) as error:
            self._reacted.discard(message_id)
            logger.info("feishu reaction not added: %s", error)
            return False
        return True

    def history_text(self, text: str) -> str:
        """bot 的回复记进群聊窗口时的样子：按模型写的记，下一轮它照自己的写法接话。"""
        adapter = self._adapter
        return bot_history_line(compact_text(adapter.aliases.substitute(text), adapter.live.history_text_limit))
