"""人名和群信息的本地缓存。事件里只有 open_id，名字、群主和群管要另外问平台。"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Callable, Iterable

from adapters._shared import capability

from . import im
from .api import ApiError, FeishuApi, HttpFailed, MalformedReply

logger = logging.getLogger(__name__)

_CHAT_TTL_SEC = 600.0
# 查不到的人（外部用户、通讯录权限范围之外的）隔这么久再问一次。
_MISSING_TTL_SEC = 1800.0
_MAX_PEOPLE = 20000
_LOOKUP_FAILURES = (ApiError, HttpFailed, MalformedReply)


@dataclass(frozen=True)
class _Chat:
    info: im.ChatInfo
    fetched_at: float


class Directory:
    def __init__(self, api: FeishuApi, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._api = api
        self._clock = clock
        self._names: dict[str, str] = {}
        self._missing: dict[str, float] = {}
        self._chats: dict[str, _Chat] = {}
        self._members_fetched: dict[str, float] = {}

    def name_of(self, open_id: str) -> str:
        return self._names.get(open_id, "")

    def chat_names(self) -> dict[str, str]:
        return {chat_id: chat.info.name for chat_id, chat in self._chats.items() if chat.info.name}

    def learn(self, open_id: str, name: str) -> None:
        """事件里顺带给了名字的（被 @ 的人）直接记下，省一次查询。"""
        if not open_id or not name:
            return
        if open_id not in self._names and len(self._names) >= _MAX_PEOPLE:
            self._names.pop(next(iter(self._names)))
        self._names[open_id] = name
        self._missing.pop(open_id, None)

    def _unknown(self, open_ids: Iterable[str]) -> list[str]:
        now = self._clock()
        return [
            open_id for open_id in dict.fromkeys(open_ids)
            if open_id and open_id not in self._names and now - self._missing.get(open_id, float("-inf")) > _MISSING_TTL_SEC
        ]

    async def resolve(self, open_ids: Iterable[str], *, chat_id: str = "") -> None:
        """把还不知道名字的人查回来。群里先翻成员表：它不要通讯录权限，一次能认全群的人。"""
        wanted = self._unknown(open_ids)
        if wanted and chat_id:
            await self._learn_members(chat_id)
            wanted = self._unknown(wanted)
        if not wanted:
            return
        try:
            names = await im.user_names(self._api, wanted)
        except _LOOKUP_FAILURES as error:
            logger.info("feishu name lookup failed: %s", error)
            names = {}
        for open_id, name in names.items():
            self.learn(open_id, name)
        now = self._clock()
        for open_id in wanted:
            if open_id not in self._names:
                self._missing[open_id] = now

    async def _learn_members(self, chat_id: str) -> None:
        now = self._clock()
        if now - self._members_fetched.get(chat_id, float("-inf")) <= _CHAT_TTL_SEC:
            return
        # 失败也记下时间：没权限的群每条消息都去问一遍只会撞限流。
        self._members_fetched[chat_id] = now
        try:
            members = await im.chat_members(self._api, chat_id)
        except _LOOKUP_FAILURES as error:
            logger.info("feishu member list failed: chat=%s %s", chat_id, error)
            return
        for member in members:
            self.learn(member.open_id, member.name)

    async def chat(self, chat_id: str) -> im.ChatInfo | None:
        """群的名字、群主和群管。取不到给 None，上一份过期的也不再用：群主可能已经换人。"""
        cached = self._chats.get(chat_id)
        now = self._clock()
        if cached is not None and now - cached.fetched_at <= _CHAT_TTL_SEC:
            return cached.info
        try:
            info = await im.chat_info(self._api, chat_id)
        except _LOOKUP_FAILURES as error:
            logger.info("feishu chat info failed: chat=%s %s", chat_id, error)
            self._chats.pop(chat_id, None)
            return None
        self._chats[chat_id] = _Chat(info, now)
        return info

    def role_in(self, chat_id: str, open_id: str) -> str:
        """这个人在群里的角色，按能力档位的词表给。群信息还没取到时按普通成员算。"""
        cached = self._chats.get(chat_id)
        if cached is None:
            return capability.ROLE_MEMBER
        if open_id == cached.info.owner_id:
            return capability.ROLE_OWNER
        return capability.ROLE_ADMIN if open_id in cached.info.managers else capability.ROLE_MEMBER

    def forget_chat(self, chat_id: str) -> None:
        self._chats.pop(chat_id, None)
        self._members_fetched.pop(chat_id, None)
