"""飞书的控制台分区。不分平台的那几块引用共享布局，这里只拼飞书自己的部分。"""
from __future__ import annotations

from typing import Any

from adapters._shared.console_schema import (
    SPACING_PANEL,
    block,
    build_schema,
    custom,
    field,
    fixed,
    grid,
    note,
    panel,
    paragraph,
    section,
)
from adapters._shared.features_layout import (
    APPROVAL,
    COOLDOWN,
    ECHO,
    FILE_INPUT,
    HISTORY_TEXT_LIMIT,
    IMAGE_INPUT,
    LLM_INTENT,
    PREEMPT,
    PRESENCE,
    REPLY_TO_TRIGGER,
    STICKER_CANDIDATES,
    STICKER_PICKING,
    STICKER_SENDING_HINT,
    TRIGGER_CONDITIONS,
    history_block,
    queue_block,
)

from engine.attachments import MEDIA_INLINE_MAX_BYTES

from .live_config import LIVE_KEYS

SECTIONS = (
    section(
        "channels", "信道",
        block(
            "群",
            panel(field("allowed_chats", spacing=SPACING_PANEL)),
            hint="名单里有群时，别的群的消息一律不处理",
        ),
        block(
            "私聊",
            panel(field("allowed_private_users", spacing=SPACING_PANEL)),
            grid(field("private_denied_reply")),
            hint="名单里有人时，只有他们和管理员能私聊",
        ),
        note(
            "谁找得到机器人先由开放平台上应用的可用范围决定，这两份名单只在那之上再收窄，留空就是不收窄。"
            "群的 chat_id 和自己的 open_id 不用去后台找：对机器人发 `/我是谁`，私聊里回你的 open_id，群里回这个群的 chat_id。"
        ),
        icon="inbox",
        note="机器人在哪些群、对哪些人说话。两份名单默认都是空的，也就是不设限。",
        paths=("channels",),
    ),
    section(
        "trigger", "触发时机",
        TRIGGER_CONDITIONS,
        LLM_INTENT,
        PRESENCE,
        COOLDOWN,
        block("试听", custom("audition"), hint="判定由 bot 那份代码算，不是界面自己猜的"),
        note(
            "真实判定由 bot 进程执行。改动要点「应用」写入配置文件之后才生效，顶部状态条会显示 bot"
            " 是否已经读到这一份。试听用的是编辑中的配置，所以它显示的是「应用之后会怎样」。"
        ),
        icon="timer",
        note="决定 bot 在群里什么时候说话。多个条件之间是「或」——命中任意一条就会回应，再由冷却决定是否真的开口。私聊不看这些，来了就回。",
        paths=("trigger",),
    ),
    section(
        "permissions", "权限",
        block(
            "管理员",
            panel(field("admin_users", spacing=SPACING_PANEL)),
            hint="名单里的人在所有会话里都算管理员",
        ),
        block("这些人能做什么", custom("capabilities"), hint="每项各自决定放到哪一档"),
        APPROVAL,
        note(
            "需要人工放行的操作会以卡片私发给名单里的每个人，点「同意」或「拒绝」就行；别人点了不算。"
            "open_id 是按应用发的：换了一个应用，同一个人就是另一串，名单要重填。"
            "在别的渠道上认成同一个人，不会把那边的管理员身份带过来。"
            "群主和群管的身份只在他自己那个群里成立，私聊里就是普通用户；"
            "标了「只在本群」的那项给出去之后，他动得了的也只有自己那个群。"
        ),
        icon="verified_user",
        note="谁能批准机器人的敏感操作、对它下管理命令。管理员权限跨所有群和私聊生效，也不受私聊名单限制。",
        paths=("permissions", "approval"),
    ),
    section(
        "input", "输入处理",
        block(
            "能接收什么",
            grid(
                IMAGE_INPUT,
                FILE_INPUT,
                field("enable_audio_input", field("max_audio_per_turn"), field("audio_max_bytes")),
                field("enable_video_input", field("max_videos_per_turn"), field("video_max_bytes")),
            ),
            hint="发来的东西里，哪些交给模型看",
        ),
        note(
            "看图走的是「渠道」页系统槽位里的读图渠道，没配模型时图片收得到也看不了。"
            "语音和视频原样交给对话用的模型，它的渠道是 Gemini 格式才听得到、看得到，别的格式只留一句说明；"
            f"本体随请求一起发，单个最多 {MEDIA_INLINE_MAX_BYTES // (1024 * 1024)} MB。"
            "表情包只留一句占位，合并转发会展开成文字：表情包的图、转发里的图片和文件，飞书的接口不给。"
        ),
        icon="attach_file",
        note="发来的图片、文件、语音和视频哪些收、收多少。",
        paths=("input",),
    ),
    section(
        "output", "输出格式",
        block(
            "回复格式",
            grid(
                REPLY_TO_TRIGGER,
                fixed(
                    "长度上限",
                    paragraph("回复按富文本里的 Markdown 发。超长的会被截断；分条超过上限时多出来的并进最后一条，0 表示不限。"),
                    field("message_limit"),
                    field("max_reply_parts"),
                    HISTORY_TEXT_LIMIT,
                ),
            ),
            hint="消息发出去之前的处理",
        ),
        block(
            "边写边显示",
            grid(field("enable_reply_streaming")),
            hint="不等模型写完，回答一边写一边出现",
        ),
        note(
            "开着时直接找它的那一轮，回答显示在卡片里，分成几条的在卡片里是几段，图片接在最后，表情包和文件照旧另发；它自己插话的不走卡片。"
            "写到一半这一轮被打断、取消或超时，卡片会撤回；应用没开 `im:message:recall` 就撤不掉，留着并标上「没写完」。"
            "要对话用的渠道开着流式输出才有逐字的效果。"
        ),
        block(
            "长任务卡片",
            grid(field("enable_task_card")),
            hint="多步的活做到哪了，一张卡片跟着显示",
        ),
        note(
            "直接找它的那一轮才有，模型没列步骤的不发卡片。卡片上有「停止」，只有发起这一轮的人和管理员点了算数。"
            "过程里只列工具的名字、耗时和成败；搜索词、网址、股票代码会显示，命令和文件路径不显示。"
            "被取消或等超时的那张不撤回，换成已停止的样子留着。「边写边显示」关着时答案等写完再一次放上去。"
        ),
        block(
            "图表和配图",
            grid(field("enable_reply_charts"), field("enable_text_with_images"), field("enable_image_grid")),
            hint="数据画成图，图和字排在一起，几张图拼成一组",
        ),
        note(
            "图表和拼图都只能画在卡片里，所以带图表的那条回复、拼成一组的图片是卡片，不是普通消息；字下面只接一张图的还是普通消息。"
            "一张卡片最多五张图表，数据写得不对的照旧显示成代码；图片最多九张一组，多出来的另发，文件照旧一个一条。"
            "图传不上去、一条装不下时，字照发，图另发。"
            "表格和分割线不用开关，普通消息里就能显示。"
        ),
        block(
            "表态",
            grid(field("enable_reactions"), field("enable_working_mark")),
            hint="不说话，只在对方的消息上贴个表情",
        ),
        icon="format_align_left",
        note="消息发出去之前的处理：分条、长度上限、边写边显示、长任务卡片、图表和配图、表态。",
        paths=("output", "extensions.reactions", "extensions.working_mark"),
    ),
    section(
        "interaction", "群互动",
        block("群内互动", grid(PREEMPT, ECHO), hint="除了说话之外还能做什么"),
        note(
            "抢答在私聊和群里都算，群里只接同一个人接着说的，别人的消息另起一轮。"
            "跟复读只在群里有，而且只跟纯文字：别人发的图片和表情包，飞书不让机器人原样发回去。"
        ),
        icon="chat",
        note="跟复读、抢答这些说话之外的动作。",
        paths=("extensions.preempt", "extensions.echo"),
    ),
    section(
        "sticker", "表情包",
        block("发送", grid(fixed("发图", *STICKER_PICKING)), hint=STICKER_SENDING_HINT),
        STICKER_CANDIDATES,
        icon="mood",
        note="什么时候把图库里的表情包摊给模型挑。图库本身在「机器人 › 表情包图库」里管。",
        paths=(
            "extensions.sticker.send_probability",
            "extensions.sticker.prompt_limit",
            "extensions.sticker.repeat_window_sec",
        ),
    ),
    section(
        "link", "链路",
        queue_block(custom("queueFacts")),
        history_block(),
        icon="lan",
        note="消息排不排队、每个群缓存多少条最近消息给模型当上下文。改完两秒内对齐，不用重启。",
        paths=("queue", "history"),
    ),
)


def schema() -> dict[str, Any]:
    """控制台 schema。平台注册表的 console_schema 钩子指到这里，supervisor 不必等 bot 上报就能给出。"""
    return build_schema(SECTIONS, LIVE_KEYS)
