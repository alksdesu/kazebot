"""飞书的热载配置键：config/feishu.yaml 改完即生效，没写的通用键落到 config/features.yaml。"""
from __future__ import annotations

import logging
import re
from dataclasses import replace
from pathlib import Path
from types import MappingProxyType
from typing import Any

from adapters._shared import capability
from adapters._shared.console_schema import number, text_input, toggle, word_list
from adapters._shared.features import adopt, new_features_config
from adapters._shared.live_config import BOOL, PLAIN_STR, WORD_LIST, Coercer, LiveConfig, LiveKey, grant_keys, int_in
from adapters._shared.trigger_policy import strippable_prefixes
from engine.attachments import MEDIA_INLINE_MAX_BYTES
from platforms.builtin import FEISHU
from platforms.registry import required_config_path

logger = logging.getLogger(__name__)

_MB = 1024 * 1024
OPEN_ID_PATTERN = r"^ou_[0-9A-Za-z]+$"
CHAT_ID_PATTERN = r"^oc_[0-9A-Za-z]+$"


def _id_list(pattern: str, what: str) -> Coercer:
    """按前缀认的平台 ID 名单。规则随键公布给控制台，界面按同一条正则收，不会收下了保存后又消失。"""
    shape = re.compile(pattern)

    def convert(raw: Any, default: Any) -> tuple[str, ...]:
        kept: list[str] = []
        for word in WORD_LIST(raw, default):
            if shape.fullmatch(word):
                kept.append(word)
            else:
                logger.warning("live config: %r is not a usable %s", word, what)
        return tuple(kept)

    return Coercer(convert, input_rule=MappingProxyType({"kind": "word", "trim": True, "pattern": pattern}))


OPEN_ID_LIST = _id_list(OPEN_ID_PATTERN, "open_id")
CHAT_ID_LIST = _id_list(CHAT_ID_PATTERN, "chat_id")

# 这个适配器接了的管理能力。没接的不声明：控制台上摆一个拨了也没用的档位，等于骗人。
CAPABILITIES: tuple[capability.Capability, ...] = (
    capability.BY_KEY[capability.CAP_APPROVAL],
    capability.BY_KEY[capability.CAP_MODEL],
    replace(
        capability.BY_KEY[capability.CAP_CUSTOM_FACE],
        desc="动表情包库：过审、丢弃、删除、改名、打标签、备份。看清单和统计谁都可以。",
    ),
    capability.BY_KEY[capability.CAP_CLEAR_MEMORY],
    capability.BY_KEY[capability.CAP_DREAM],
    capability.BY_KEY[capability.CAP_SEND_DEAD_LETTER],
)

LIVE_KEYS: tuple[LiveKey, ...] = (
    # 信道。谁找得到机器人先由开放平台上应用的可用范围决定，名单只在那之上再收窄。
    LiveKey(
        "allowed_chats", "channels.allowed_chats", CHAT_ID_LIST, (),
        note="空列表 = 机器人被拉进哪个群就在哪个群说话",
        ui=word_list(
            "只在这些群说话", empty="名单为空，机器人被拉进哪个群就在哪个群说话",
            placeholder="输入群的 chat_id（oc_ 开头），回车添加",
        ),
    ),
    LiveKey(
        "allowed_private_users", "channels.allowed_private_users", OPEN_ID_LIST, (),
        note="空列表 = 应用可用范围里的人都能私聊；管理员不受这份名单限制",
        ui=word_list(
            "只让这些人私聊", empty="名单为空，应用可用范围里的人都能私聊",
            placeholder="输入 open_id（ou_ 开头），回车添加",
        ),
    ),
    LiveKey(
        "private_denied_reply", "channels.private_denied_reply", PLAIN_STR, "",
        note="空 = 一个字都不回",
        ui=text_input("拒绝时回复"),
    ),
    # 权限
    LiveKey(
        "admin_users", "permissions.admin_users", OPEN_ID_LIST, (),
        note="空列表 = 需要审批的操作一律自动拒绝",
        ui=word_list(
            "管理员", empty="名单为空，需要审批的操作一律自动拒绝",
            placeholder="输入 open_id（ou_ 开头），回车添加",
        ),
    ),
    *grant_keys(CAPABILITIES),
    # 触发
    adopt("group_trigger"),
    adopt("trigger_prefixes"),
    adopt("signal_all"),
    adopt("signal_at"),
    adopt("signal_reply"),
    adopt("signal_prefix"),
    adopt("signal_name"),
    adopt("signal_keyword"),
    adopt("signal_random"),
    adopt("name_words"),
    adopt("name_anywhere"),
    adopt("keyword_words"),
    adopt("random_probability"),
    adopt("llm_intent_enabled"),
    adopt("llm_intent_node_id"),
    adopt("llm_intent_timeout_sec"),
    adopt("llm_intent_max_inflight"),
    adopt("llm_intent_context_messages"),
    adopt("cooldown_group_sec"),
    adopt("cooldown_user_sec"),
    adopt("cooldown_exempt_at"),
    adopt("presence_enabled"),
    adopt("presence_window_sec"),
    adopt("absent_judge_probability"),
    adopt("quiet_wait_sec"),
    adopt("quiet_max_wait_sec"),
    adopt("proactive_max_replies"),
    adopt("proactive_window_sec"),
    # 审批
    adopt("approval_reply_unique_fallback"),
    adopt("approval_bare_verb_unique"),
    # 输出
    adopt("reply_to_trigger"),
    adopt("reply_to_trigger_sources"),
    LiveKey(
        "message_limit", "output.message_limit", int_in(min_value=500), 4000,
        note="富文本的请求体另有 30KB 的上限，放不下时还会再截",
        ui=number("单条消息", step=100, unit="字"),
    ),
    LiveKey(
        "max_reply_parts", "output.max_reply_parts", int_in(min_value=0, max_value=50), 8,
        note="0 = 不限。任何能触发机器人的人都能让模型把一段话拆成几十条刷屏，多出来的并进最后一条",
        ui=number("一次最多", unit="条"),
    ),
    adopt("history_text_limit"),
    LiveKey(
        "enable_reply_streaming", "output.streaming", BOOL, False,
        ui=toggle("边写边显示", "模型一边写，回答一边出现在一张卡片里，写完这张卡片就是回复。关着是等它写完再整条发。"),
    ),
    LiveKey(
        "enable_task_card", "output.task_card", BOOL, True,
        ui=toggle("长任务卡片", "模型给一件事列了步骤，就发一张卡片跟着显示做到第几步、正在用什么工具、用了多久，答案也写在这张卡片上。"),
    ),
    LiveKey(
        "enable_reply_charts", "output.charts", BOOL, True,
        ui=toggle("图表", "模型在回答里给的数据画成折线图、柱状图、饼图。关着时显示成一段代码。"),
    ),
    LiveKey(
        "enable_image_grid", "output.image_grid", BOOL, True,
        ui=toggle("多图拼成一组", "一条回复带两张以上图片时拼在一张卡片里。关着时一张张分开排。"),
    ),
    LiveKey(
        "enable_text_with_images", "output.text_with_images", BOOL, True,
        ui=toggle("图文同条", "回复里既有字又有图时，图接在字下面发成一条。关着是字一条、图另发。"),
    ),
    LiveKey(
        "enable_reactions", "extensions.reactions", BOOL, True,
        ui=toggle("表情回复", "在对方的消息上贴一个表情。"),
    ),
    LiveKey(
        "enable_working_mark", "extensions.working_mark", BOOL, True,
        ui=toggle("处理中提示", "接下一条直接找它的消息后，先在那条消息上贴「敲键盘」，回复发出去就撤掉。"),
    ),
    adopt("enable_preempt"),
    adopt("enable_echo"),
    adopt("echo_threshold"),
    adopt("echo_max_length"),
    adopt("echo_window_sec"),
    adopt("echo_cooldown_sec"),
    # 表情包
    adopt("sticker_send_probability"),
    adopt("sticker_prompt_limit"),
    adopt("sticker_repeat_window_sec"),
    # 输入
    adopt("enable_image_input"),
    adopt("max_images_per_turn"),
    adopt("image_max_bytes"),
    adopt("image_wait_after_text_sec"),
    adopt("enable_file_input"),
    adopt("max_files_per_turn"),
    adopt("file_max_bytes"),
    adopt("file_extra_allowed_extensions"),
    # 语音和视频现在只有飞书收，所以是这里自己的键。
    LiveKey(
        "enable_audio_input", "input.audio", BOOL, True,
        ui=toggle("听语音", "把语音原样交给对话用的模型。它的渠道不是 Gemini 格式时只留一句说明。"),
    ),
    LiveKey(
        "max_audio_per_turn", "input.max_audio_per_turn", int_in(min_value=1, max_value=8), 2,
        ui=number("每轮最多", unit="段"),
    ),
    LiveKey(
        "audio_max_bytes", "input.audio_max_bytes", int_in(min_value=1024, max_value=MEDIA_INLINE_MAX_BYTES), 10 * _MB,
        ui=number("单段上限", scale=_MB, step=1, unit="MB"),
    ),
    LiveKey(
        "enable_video_input", "input.video", BOOL, True,
        ui=toggle("看视频", "把视频原样交给对话用的模型，画面和声音它一起看。很费 token，一秒大约三百。"),
    ),
    LiveKey(
        "max_videos_per_turn", "input.max_videos_per_turn", int_in(min_value=1, max_value=4), 1,
        ui=number("每轮最多", unit="个"),
    ),
    LiveKey(
        "video_max_bytes", "input.video_max_bytes", int_in(min_value=1024, max_value=MEDIA_INLINE_MAX_BYTES),
        MEDIA_INLINE_MAX_BYTES,
        ui=number("单个上限", scale=_MB, step=1, unit="MB"),
    ),
    # 排队
    adopt("enable_queue"),
    adopt("queue_workers"),
    adopt("queue_interval"),
    adopt("queue_wait_for_reply"),
    adopt("queue_reply_timeout"),
    # 群历史
    adopt("group_history_max"),
    adopt("group_history_undelivered_ratio"),
)

DERIVED_NAMES: tuple[str, ...] = ("trigger_prefixes_strippable",)


def _derived(values: dict[str, Any]) -> None:
    values["trigger_prefixes_strippable"] = strippable_prefixes(values["trigger_prefixes"])


def new_live_config(workspace: Path) -> LiveConfig:
    """一个工作区的飞书热载配置。实例由适配器持有：缓存和上下文快照都在它身上。"""
    root = Path(workspace)
    return LiveConfig(
        LIVE_KEYS,
        path=lambda: required_config_path(FEISHU, root),
        derive=_derived,
        derived_names=DERIVED_NAMES,
        defaults=new_features_config(root),
    )
