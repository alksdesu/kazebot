"""平台输出说明：按能力声明和运行期目录生成，随入站交给引擎放进提示词，不进对话历史。

稳定的几段进可缓存的前缀，每轮会变的（按概率抽的表情包清单）进动态区。
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, Optional, Sequence

from adapters._shared import outbound, reply_charts
from engine.todo_list import TODO_TOOL_NAME
from platforms.descriptor import PlatformDescriptor

GUIDE_VERSION = 1
SECTION_SPLIT = "split"
SECTION_REACTIONS = "reactions"
SECTION_NATIVE_EMOJI = "native_emoji"
SECTION_STICKERS = "stickers"
SECTION_CHARTS = "charts"
SECTION_TASK_STEPS = "task_steps"

_CHART_KIND_NAMES: Mapping[str, str] = MappingProxyType({
    reply_charts.KIND_LINE: "折线", reply_charts.KIND_AREA: "面积", reply_charts.KIND_BAR: "柱状",
    reply_charts.KIND_PIE: "饼图", reply_charts.KIND_RING: "环图",
})
_CHART_EXAMPLE = (
    '{"type": "bar", "title": "季度营收（万元）", "labels": ["Q1", "Q2", "Q3"], '
    '"series": [{"name": "去年", "values": [120, 150, 90]}, {"name": "今年", "values": [140, 180, 130]}]}'
)


@dataclass(frozen=True)
class GuideSection:
    key: str
    text: str
    # 每轮会变的段放进动态区；稳定的段进缓存前缀，内容一变缓存就整段失效。
    volatile: bool = False

    def payload(self) -> dict[str, Any]:
        return {"key": self.key, "text": self.text, "volatile": self.volatile}


@dataclass(frozen=True)
class OutputGuide:
    sections: tuple[GuideSection, ...] = ()

    @classmethod
    def of(cls, *sections: Optional[GuideSection]) -> "OutputGuide":
        return cls(tuple(section for section in sections if section is not None and section.text.strip()))

    def section(self, key: str) -> Optional[GuideSection]:
        return next((section for section in self.sections if section.key == key), None)

    def payload(self) -> dict[str, Any]:
        """交给 submit_inbound / preempt_task 的形状。一段都没有也照发：打断时它表示把任务原有的说明清掉。"""
        return {"version": GUIDE_VERSION, "sections": [section.payload() for section in self.sections]}


def split_section(platform: PlatformDescriptor, *, max_parts: int = 0) -> Optional[GuideSection]:
    """分条说明。max_parts 是运营者另配的条数上限，和平台声明取最严的那个，必须和发送端用同一个数。

    一次只能发一条时不给：[SPLIT] 会被并回一条，教了也白教。
    """
    most = outbound.strictest_limit(platform.capabilities.max_split_parts, max_parts)
    if most == 1:
        return None
    marker = outbound.SPLIT_MARKER
    lines = [
        f"【{platform.short_name}回复分条】",
        "普通换行只在一个消息气泡内排版。想分成独立消息时，"
        f"用 {marker} 分隔直接发给用户的回复正文（包括 finish.text、reply.text）；平台会分条发送，标记不会显示。",
        f"例如“收到{marker}我看看”会发成两条。按语气和信息量决定，通常一条就够，"
        "确需分条时以 2–3 条为宜，不要逐句刷屏。",
    ]
    if most > 0:
        lines.append(f"最多 {most} 条，多出来的会并进最后一条。")
    lines.extend([
        "代码、列表、引用等需要连续阅读的内容不要拆散，保留普通换行。",
        f"当前任务要求简短接话或只回一句时，只发一条，不使用 {marker}。",
    ])
    return GuideSection(SECTION_SPLIT, "\n".join(lines))


def reaction_section(platform: PlatformDescriptor, kind: str, catalog: Mapping[str, str]) -> Optional[GuideSection]:
    """表态说明，只列驱动认的目录：目录外的 ID 会被丢掉。驱动关了表态就传空目录。"""
    if kind not in platform.capabilities.reactions or not catalog:
        return None
    items = "、".join(f"{ref}={name}" for ref, name in catalog.items())
    return GuideSection(SECTION_REACTIONS, "\n".join([
        f"【{platform.short_name}表情表态】",
        "想对用户这条消息表态时，在回复里写 [REACT:ID]，平台会把对应表情贴到用户那条消息上。",
        f"只能使用下列 ID：{items}。",
        "标记本身不会出现在回复文本里；表态是点缀，一条回复最多 1 个。",
    ]))


def native_emoji_section(
    platform: PlatformDescriptor, *, label: str, names: Sequence[str], hidden: int = 0,
) -> Optional[GuideSection]:
    """平台自带的表情。名单不随轮次变，放缓存前缀。"""
    if not platform.capabilities.native_emoji or not names:
        return None
    more = f"（另有 {hidden} 个未展示）" if hidden > 0 else ""
    return GuideSection(SECTION_NATIVE_EMOJI, "\n".join([
        f"【可用{label}】",
        f"在回复里写 [表情:名称] 就能发{label}，只能用这些名字：{'、'.join(names)}{more}",
    ]))


def sticker_section(platform: PlatformDescriptor, entries: Sequence[str]) -> Optional[GuideSection]:
    """这一轮抽中的表情包。清单每轮按概率抽，放动态区，不牵动缓存前缀。"""
    if platform.capabilities.images is None or not entries:
        return None
    return GuideSection(SECTION_STICKERS, "\n".join([
        "【可用表情包】",
        "在回复里写 [表情:名称] 就能发表情包，一行一张，括号里是它的标签：",
        # 一行一张：挤成一行靠顿号分隔的话，标签自带顿号或名字带括号时就分不清归属了。
        *(f"  {entry}" for entry in entries),
        "配不配表情包你自己定，不合适就别写 —— 每句话都配图很烦人。",
        "只想甩一张图不说话时，整条回复就写一个 [表情:名称]，别硬凑话。",
        # 名单外的词也能用：想表达的情绪未必对得上某张图的名字，但多半对得上它的某个标签。
        "名单里挑不出想要的，也可以直接写想表达的情绪，比如 [表情:无语]，会去标签里找。",
    ]), volatile=True)


def chart_section(platform: PlatformDescriptor, *, per_reply: int) -> GuideSection:
    """图表的写法，渠道画得出图表、开关也开着时才给。per_reply 是一条回复最多画几张，和发送端用同一个数。"""
    kinds = "、".join(f"{kind}（{_CHART_KIND_NAMES[kind]}）" for kind in reply_charts.KINDS)
    return GuideSection(SECTION_CHARTS, "\n".join([
        f"【{platform.short_name}图表】",
        "要给用户看一组数据的走势、对比或占比时，在回复正文里写一个 chart 代码块，平台会把它画成图表，代码本身不显示：",
        "```chart",
        _CHART_EXAMPLE,
        "```",
        f"type 取 {kinds}。labels 是横轴上或各扇区的名字，最多 {reply_charts.LABELS_MAX} 个；"
        f"series 最多 {reply_charts.SERIES_MAX} 组，每组的 values 是和 labels 一一对应的数字。饼图和环图只能有一组数，不能有负数。",
        f"代码块里只放这一个 JSON 对象，说明文字写在代码块外面；一条回复最多 {per_reply} 张图。",
        "只有两三个数时直接说就行，不用画图。数字必须是查到的或算出来的，不能编。",
    ]))


def task_steps_section(platform: PlatformDescriptor) -> GuideSection:
    """多步的活让模型列步骤，渠道会把这份清单显示给用户看时才给。"""
    return GuideSection(SECTION_TASK_STEPS, "\n".join([
        f"【{platform.short_name}任务进度】",
        f"要好几步才做得完的活（查几处资料再整理、改代码、逐项核对），开工先用 {TODO_TOOL_NAME} 列出步骤，"
        "开始做一步标 in_progress，做完立刻标 completed。",
        "用户在一张卡片上实时看着这份清单：每一步写成他看得懂的一句话，别写内部工具名。一两句话能答的不用列。",
    ]))
