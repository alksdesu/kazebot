"""要发的附件和一组图片：读进来的样子、怎么拼、放进富文本或卡片时各是什么结构。"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from itertools import dropwhile, islice, takewhile
from typing import Any, Sequence

from adapters._shared.send_guard import image_content_identity
from engine.attachments import sniff_image_mime
from platforms.builtin import FEISHU

from . import cardkit, im
from .api import FeishuApi

IMAGE_LIMIT_BYTES = FEISHU.capabilities.images.max_bytes
# 拼图的版式最多排三行三列。
GROUP_MAX = 9


@dataclass(frozen=True)
class Loaded:
    """读进来、核对过的一个附件。index 是它在这条回复的附件里排第几。"""

    index: int
    name: str
    raw: bytes

    @property
    def is_image(self) -> bool:
        """能当图片发的：认得出是图、又没超过平台的图片上限。"""
        return bool(sniff_image_mime(self.raw)) and len(self.raw) <= IMAGE_LIMIT_BYTES


def _grid_mode(count: int) -> str:
    """几张图用哪种拼法：两张、三张各有专门的版式，再多按两列、三列等分。"""
    if count == 2:
        return "double"
    if count == 3:
        return "triple"
    return "bisect" if count <= 6 else "trisect"


@dataclass
class Pictures:
    """一起发的几张图。grid 是能不能拼成一组；carried 是已经跟着正文发出去了，不用再另发。"""

    items: tuple[Loaded, ...]
    grid: bool
    carried: bool = False
    _keys: list[str] = field(default_factory=list)

    @property
    def tiled(self) -> bool:
        """要拼成一组的只有卡片画得出来。"""
        return self.grid and len(self.items) > 1

    @property
    def identity(self) -> str:
        joined = "".join(image_content_identity(item.raw) for item in self.items)
        return f"sha256:{hashlib.sha256(joined.encode()).hexdigest()}"

    @property
    def journal(self) -> str:
        """记进消息流水的样子。"""
        return " ".join(f"[图片: {item.name}]" for item in self.items)

    async def upload(self, api: FeishuApi) -> None:
        """传到平台换成 key。传过的不再传，中途断了从断的那张接着来。"""
        for item in self.items[len(self._keys):]:
            self._keys.append(await im.upload_image(api, item.raw))

    def paragraphs(self) -> list[list[dict[str, Any]]]:
        """富文本里的段落。平台要求图片独占一段。"""
        return [[{"tag": "img", "image_key": key}] for key in self._keys]

    def elements(self) -> list[dict[str, Any]]:
        """卡片里的组件。"""
        if self.tiled:
            return [cardkit.image_grid(_grid_mode(len(self._keys)), self._keys)]
        return [cardkit.picture(key) for key in self._keys]


def beside_text(loaded: Sequence[Loaded], *, grid: bool) -> Pictures | None:
    """和正文排在同一条里的那几张：附件里最先挨着的一串图，最多一组。没有图给 None。"""
    run = takewhile(lambda item: item.is_image, dropwhile(lambda item: not item.is_image, loaded))
    items = tuple(islice(run, GROUP_MAX))
    return Pictures(items, grid) if items else None


def without(loaded: Sequence[Loaded], pictures: Pictures | None) -> list[Loaded]:
    """去掉已经跟着正文发出去的那几张，剩下的照原来的顺序。"""
    if pictures is None or not pictures.carried:
        return list(loaded)
    gone = {item.index for item in pictures.items}
    return [item for item in loaded if item.index not in gone]
