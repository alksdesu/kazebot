"""边写边显示：模型还在写回答时先发一张流式卡片，写到哪显示到哪，写完这张卡片就是回复。"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from adapters._shared.outbound import extract_reactions
from adapters._shared.send_guard import OutboundSendContext, SendError
from adapters._shared.task_board import PHASE_STOPPED

from . import cardkit, im, rich_reply
from .api import ApiError, HttpFailed
from .outbound import RenderedPart, card_markdown, summary_line
from .pictures import Pictures

if TYPE_CHECKING:
    from .adapter import FeishuAdapter

logger = logging.getLogger(__name__)

FAILURES = (ApiError, HttpFailed, SendError)
# 一条回复分成的几条，在卡片里是空行隔开的几段。
_PARAGRAPH = "\n\n"
_UNFINISHED_NOTE = "\n\n<font color='grey'>（没写完）</font>"
_HELD_BACK = 96
# 写到一半的标记：没闭合的 [.. 和 <..，开了头还没收尾的 <at ..>名字。显示出来是一串乱码，等它写完。
_UNFINISHED_TAIL = re.compile(
    rf"(?:\[[^\]\n]{{0,{_HELD_BACK}}}"
    rf"|<at\b[^>\n]{{0,{_HELD_BACK}}}>[^<\n]{{0,{_HELD_BACK}}}(?:<[^>\n]{{0,8}})?"
    rf"|<[^>\n]{{0,{_HELD_BACK}}})\Z"
)


# 正文放进要发的那张卡片里是什么样。
Frame = Callable[[str], Mapping[str, Any]]


def _answer_frame(text: str) -> dict[str, Any]:
    return cardkit.answer_card(content=text, streaming=True, summary=summary_line(text))


def card_text(parts: Sequence[RenderedPart], frame: Frame = _answer_frame) -> tuple[int, str]:
    """卡片装得下前几条，和它们拼成的正文。只有表情的那几条不占地方，照样算装下了。

    frame 不给就按只有正文的回答卡算；卡片上还有别的东西、正文要画成图表时，由调用方给出真要发的那张。
    """
    count, text = 0, ""
    for part in parts:
        grown = _PARAGRAPH.join(filter(None, (text, card_markdown(part.text))))
        if cardkit.card_size(frame(grown)) > cardkit.CARD_LIMIT_BYTES:
            break
        count, text = count + 1, grown
    return count, text


class ReplyDraft:
    """一轮回答的那张卡片：先跟着模型写，回答定了换成定稿，这一轮没有回答就撤掉。"""

    # 没有新内容时隔多久把会动的部分重画一次；None 是这张卡片上没有会动的东西。
    _tick_sec: float | None = None

    def __init__(self, adapter: "FeishuAdapter", target: Mapping[str, Any], context: OutboundSendContext) -> None:
        self._adapter = adapter
        self._target = target
        self._context = context
        self._renderer = adapter.outbox.renderer(target)
        self._charts = adapter.live.enable_reply_charts
        self._wanted = ""
        self._shown = ""
        self._news = asyncio.Event()
        self._closed = False
        self._follower: "asyncio.Task[None] | None" = None
        self._session: cardkit.CardSession | None = None
        # 定稿时卡片装下了前几条的正文；None 是还没定稿。
        self._carried: int | None = None
        # 定稿时接在正文下面的图。
        self._illustrations: list[dict[str, Any]] = []
        self.message_id = ""

    def show(self, text: str) -> None:
        """模型写到 text 了。只记下来：平台一次写入要几百毫秒，跟不上的中间几版直接跳过。"""
        if self._closed:
            return
        self._wanted = text
        self._wake()

    def _wake(self) -> None:
        self._news.set()
        if self._follower is None:
            self._follower = asyncio.ensure_future(self._follow())

    async def close(self) -> None:
        """不再跟着写了。正写着的那一下等它写完，后面的修改才排得上号。"""
        self._closed = True
        self._news.set()
        if self._follower is not None:
            # 只等不连带：等的这一方被取消时，写到一半的那次请求照样走完。
            await asyncio.wait({self._follower})

    async def settle(
        self, parts: Sequence[RenderedPart], *, transcript: str, pictures: Pictures | None = None,
    ) -> int:
        """换成定稿，返回卡片装下了前几条的正文；0 是卡片没用上，全都照普通消息发。

        transcript 是这条回复留档的样子，之后有人引用这张卡片时拿它当原文。
        pictures 要跟在整条回复的最后，正文全装下了才放得进来，放进来了记在它的 carried 上。
        """
        await self.close()
        if self._carried is not None:
            if pictures is not None:
                pictures.carried = bool(self._illustrations)
            return self._carried
        if self._session is None:
            return 0
        count, text = card_text(parts, self._final_card)
        if not text:
            await self.withdraw()
            return 0
        note = ""
        try:
            if count == len(parts) and pictures is not None and await self._illustrate(self._session, text, pictures):
                pictures.carried = True
                note = f"\n{pictures.journal}"
            else:
                await self._rewrite(self._session, text)
        except FAILURES as error:
            logger.warning("feishu reply draft not settled, the reply goes out as messages: %s", error)
            await self.withdraw()
            return 0
        self._carried = count
        adapter = self._adapter
        adapter.card_texts.put(self.message_id, f"{transcript}{note}")
        await adapter.features.record_outbound(
            adapter.bot, self._target, f"{self._plain(text)}{note}", self.message_id,
        )
        return count

    async def _illustrate(self, session: cardkit.CardSession, text: str, pictures: Pictures) -> bool:
        """带着图定稿。图传不上去、卡片装不下、平台不收都给假：正文照旧定稿，图另发。"""
        try:
            await pictures.upload(self._adapter.api)
        except FAILURES as error:
            logger.info("feishu pictures not uploaded, the reply draft settles without them: %s", error)
            return False
        self._illustrations = pictures.elements()
        try:
            if cardkit.card_size(self._final_card(text)) <= cardkit.CARD_LIMIT_BYTES:
                await self._rewrite(session, text)
                return True
        except FAILURES as error:
            self._illustrations = []
            if not isinstance(error, ApiError):
                # 不知道换上去没有，再换一次图可能留在卡片上又另发一遍。
                raise
            logger.info("feishu refused the pictures in the reply draft, they go out apart: %s", error)
        self._illustrations = []
        return False

    async def withdraw(self, outcome: str = PHASE_STOPPED) -> None:
        """这张卡片不作数了。定了稿的不动；撤不回来的标上没写完，免得一直像是还在写。

        outcome 是这一轮怎么收的场，只有记着任务经过的卡片用得上。
        """
        await self.close()
        if self._carried is not None:
            return
        session, self._session = self._session, None
        if session is None:
            return
        try:
            await im.recall_message(self._adapter.api, self.message_id)
            return
        except FAILURES as error:
            logger.info("feishu reply draft not recalled, marking it unfinished: %s", error)
        try:
            await self._rewrite(session, f"{self._shown}{_UNFINISHED_NOTE}")
        except FAILURES as error:
            logger.warning("feishu reply draft left as it was: %s", error)

    def _plain(self, text: str) -> str:
        """正文留档时的样子：图表只留一句话。"""
        return rich_reply.plain(text) if self._charts else text

    def _summary(self, text: str) -> str:
        return summary_line(self._plain(text))

    def _answer(self, text: str) -> list[dict[str, Any]]:
        """定稿的正文在卡片里的组件，有图的接在下面。"""
        charted = self._charts and rich_reply.has_chart(text)
        written = rich_reply.elements(text) if charted else [cardkit.answer_element(text)]
        return [*written, *self._illustrations]

    def _draft_card(self, text: str) -> dict[str, Any]:
        """正写着、写到 text 的那张卡片。"""
        return cardkit.answer_card(content=text, streaming=True)

    def _final_card(self, text: str) -> dict[str, Any]:
        """正文定成 text 的那张卡片。"""
        return cardkit.card(self._answer(text), summary=self._summary(text))

    def _preview(self, written: str) -> str:
        body, _ = extract_reactions(_UNFINISHED_TAIL.sub("", written))
        text = card_text(self._renderer.render(body), self._draft_card)[1]
        return rich_reply.preview(text) if self._charts else text

    async def _follow(self) -> None:
        while True:
            news = await self._news_or_tick()
            if self._closed:
                return
            try:
                await (self._draw() if news else self._tick())
            except FAILURES as error:
                if not self._keeps_following(error):
                    return
            except Exception:
                logger.warning("feishu reply draft failed while following", exc_info=True)
                return

    async def _news_or_tick(self) -> bool:
        """等到有新内容给真；到了重画的点还没等到给假。"""
        try:
            await asyncio.wait_for(self._news.wait(), self._tick_sec)
        except asyncio.TimeoutError:
            return False
        self._news.clear()
        return True

    def _keeps_following(self, error: BaseException) -> bool:
        # 预览是点缀：写不上去就不再跟，回答照常等定稿。
        logger.info("feishu reply draft stopped following: %s", error)
        return False

    async def _draw(self) -> None:
        text = self._preview(self._wanted)
        if not text or text == self._shown:
            return
        if self._session is None:
            await self._open(self._draft_card(text))
        else:
            await self._session.write_text(cardkit.ANSWER_ELEMENT, text)
        self._shown = text

    async def _tick(self) -> None:
        return None

    async def _open(self, card: Mapping[str, Any]) -> None:
        adapter = self._adapter
        await adapter.features.check_send(adapter.bot, self._target)
        self.message_id, card_id = await adapter.outbox.send_card(
            self._target, card, context=self._context, summary="", journal=False,
        )
        if not card_id:
            raise SendError("这张卡片是别的进程发的，这边没有它的实体可写", retryable=False)
        self._session = cardkit.CardSession(adapter.api, card_id)

    async def _rewrite(self, session: cardkit.CardSession, text: str) -> None:
        """卡片换成 text，并关掉流式。"""
        card = self._final_card(text)
        # 流式的写法只改得了那一段文字，正文里有图表就得整张换。
        if card["body"]["elements"] == [cardkit.answer_element(text)]:
            try:
                if text != self._shown:
                    await session.write_text(cardkit.ANSWER_ELEMENT, text)
                await session.update_settings(cardkit.streaming_settings(streaming=False, summary=self._summary(text)))
                self._shown = text
                return
            except FAILURES as error:
                # 流式开满十分钟平台会自己关掉，之后流式的写法不收，整张换掉的写法还收。
                logger.info("feishu reply card rewritten whole: %s", error)
        await session.replace(card)
        self._shown = text
