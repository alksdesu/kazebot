"""随仓库发布的平台描述。"""
from __future__ import annotations

from .descriptor import (
    CHANNEL_BRIDGE,
    CHANNEL_GROUP,
    CHANNEL_OTHER,
    CHANNEL_PRIVATE,
    HOOK_ACCOUNT_OPS,
    HOOK_CONSOLE_SCHEMA,
    HOOK_INSTANCE_ENV,
    HOOK_MAINTENANCE,
    HOOK_KNOWN_ACCOUNTS,
    HOOK_PROCESS_ENV,
    HOOK_TRIGGER_POLICY,
    ID_NUMERIC,
    ID_SCOPE_PLATFORM,
    ID_STRING,
    MENTION_NATIVE,
    STATE_ACTIVE_ACCOUNT,
    STATE_ALIASES,
    STATE_LIVE,
    STATE_ROUTES,
    ChannelDescriptor,
    ImageSupport,
    InstancePort,
    PlatformCapabilities,
    PlatformDescriptor,
    SecretField,
)

# id 就是适配器上报的 platform_auth.platform；已有的定时任务、拒绝文案都按它写的。
QQ_NAPCAT = PlatformDescriptor(
    id="qq",
    display_name="QQ · NapCat",
    short_name="QQ",
    connection_hint="检查 NapCat 登录与反向 WebSocket 地址",
    connection_peer="NapCat",
    aliases=frozenset({"onebot", "onebot11"}),
    channels=(
        ChannelDescriptor("qq_group", CHANNEL_GROUP),
        ChannelDescriptor("qq_private", CHANNEL_PRIVATE),
        ChannelDescriptor("qq_forward", CHANNEL_BRIDGE, hashed=False),
        ChannelDescriptor("qq_unknown", CHANNEL_OTHER),
    ),
    id_shape=ID_NUMERIC,
    # QQ 号换了机器人账号也是同一个人，别名表的键不带账号，文件格式和改造前一样。
    id_scope=ID_SCOPE_PLATFORM,
    legacy_conversation_keys=True,
    config_path="config/qq.yaml",
    config_env="CLONOTH_QQ_CONFIG_PATH",
    # 里面全是明文 QQ 号，外传等于把去匿名化字典发出去；改它照常走审批。
    profiles_path="config/qq_user_profiles.yaml",
    profiles_env="CLONOTH_QQ_USER_PROFILES_PATH",
    state_files={
        STATE_LIVE: "qq_live_state.json",
        STATE_ROUTES: "onebot_plugin_state.json",
        STATE_ALIASES: "onebot_anon_map.json",
        STATE_ACTIVE_ACCOUNT: "onebot_active_bot.json",
    },
    state_env={
        STATE_ROUTES: "ONEBOT_STATE_FILE",
        STATE_ALIASES: "ONEBOT_ANON_MAP_FILE",
    },
    hooks={
        HOOK_TRIGGER_POLICY: "adapters._shared.trigger_policy",
        HOOK_CONSOLE_SCHEMA: "adapters.onebot.console_layout",
        HOOK_KNOWN_ACCOUNTS: "adapters.onebot.accounts",
        HOOK_ACCOUNT_OPS: "adapters.onebot.account_ops",
        HOOK_INSTANCE_ENV: "adapters.onebot.provisioning",
        HOOK_MAINTENANCE: "adapters.onebot.maintenance",
        HOOK_PROCESS_ENV: "adapters.onebot.process_env",
    },
    # 按驱动现在做得到的填：NapCat 能撤回消息，但驱动没接，就不声明。
    # 字数上限不写死，由 output.message_limit 截断。
    capabilities=PlatformCapabilities(
        mention=MENTION_NATIVE,
        mention_everyone=True,
        quote=True,
        # 表情回应只有群消息上有。
        reactions=frozenset({CHANNEL_GROUP}),
        images=ImageSupport(formats=frozenset({"png", "jpeg", "gif", "webp", "bmp"})),
        native_emoji=True,
        merged_forward=True,
        typing=frozenset({CHANNEL_PRIVATE}),
    ),
    secrets=(
        # NoneBot 自己从 env 读这一项，适配器另认的别名读到就盖过交进去的值；写在 data/platform_secrets.yaml 里时由 bot.py 按两个名字一起交给它。
        SecretField(
            "access_token", "NapCat 连接令牌", env="ONEBOT_ACCESS_TOKEN", host_env=("ONEBOT_V11_ACCESS_TOKEN",),
        ),
        SecretField(
            "forward_bridge_token",
            "转发桥令牌",
            env="ONEBOT_FORWARD_BRIDGE_TOKEN",
            file="data/onebot_forward_bridge_token",
            file_env="ONEBOT_FORWARD_BRIDGE_TOKEN_FILE",
        ),
        # 改了它已有的会话键全部失配，记忆目录分叉到新命名空间。
        SecretField(
            "conversation_hash_secret",
            "会话键摘要密钥",
            env="ONEBOT_CONVERSATION_HASH_SECRET",
            file="data/onebot_conversation_hash_secret",
            file_env="ONEBOT_CONVERSATION_HASH_SECRET_FILE",
        ),
        # supervisor 转发控制台的扫码、切号时拿它登 NapCat WebUI。部署脚本在容器首启后把它回填进 .env。
        SecretField("napcat_webui_token", "NapCat WebUI 令牌", env="NAPCAT_WEBUI_TOKEN"),
    ),
    # NoneBot 的 OneBot V11 适配器自己从环境读的上报签名密钥和它的别名；令牌别名记在 access_token 那一项上。
    host_secret_env=("ONEBOT_SECRET", "ONEBOT_V11_SECRET"),
    # 排队中的账号操作请求里带着 admin token，文件还会被 root 侧 runner 执行。
    secret_files=("data/napcat-account.*",),
    # 别名双向表、会话哈希到真实群号的路由、真实 sender_id 的附件索引都在 onebot_* 里，
    # 写成前缀通配，以后再加一份状态文件也默认护住。快捷登录状态由真实的切号结果推出来，只有 supervisor 该写。
    owned_files=("data/onebot_*", "data/cache/onebot_*", "data/qq_dead_logins.json"),
    # 依次是 NoneBot 收反向 WS、qq_forward 转发桥、NapCat WebUI 的端口。
    instance_ports=(
        InstancePort("bot", 8080, 10),
        InstancePort("bridge", 8769, 10),
        InstancePort("napcat", 6099, 100),
    ),
    # 和 adapters.onebot.provisioning.instance_env 写进 .env 的那几行一一对应。
    instance_env=(
        "HOST",
        "PORT",
        "ONEBOT_FORWARD_BRIDGE_PORT",
        "NAPCAT_WEBUI_URL",
        "NAPCAT_WEBUI_TOKEN",
        "ONEBOT_ACCESS_TOKEN",
    ),
    # deploy/provision_instance.sh 起 NapCat 容器时读的这两项，QQ 靠它们认出是同一台设备。
    device_env=("NAPCAT_HOSTNAME", "NAPCAT_MAC_ADDRESS"),
    # NoneBot 宿主，注册 OneBot V11 适配器后加载 adapters.onebot。
    entrypoints=("bot.py",),
)

_MB = 1024 * 1024

# open_id 按应用发，换一个应用同一个人就是另一串：id_scope 留在默认的按账号分，账号是 App ID。
FEISHU = PlatformDescriptor(
    id="feishu",
    display_name="飞书",
    short_name="飞书",
    connection_hint="检查 App ID 与 App Secret、事件订阅是否选了长连接、应用是否已发布",
    connection_peer="飞书开放平台",
    # 国际版 Lark 是同一套接口，只是域名不同。
    aliases=frozenset({"lark"}),
    channels=(
        ChannelDescriptor("feishu_group", CHANNEL_GROUP),
        ChannelDescriptor("feishu_private", CHANNEL_PRIVATE),
        ChannelDescriptor("feishu_unknown", CHANNEL_OTHER),
    ),
    id_shape=ID_STRING,
    config_path="config/feishu.yaml",
    profiles_path="config/feishu_user_profiles.yaml",
    hooks={
        HOOK_TRIGGER_POLICY: "adapters._shared.trigger_policy",
        HOOK_CONSOLE_SCHEMA: "adapters.feishu.console_layout",
        HOOK_PROCESS_ENV: "adapters.feishu.process_env",
    },
    # 按驱动现在做得到的填：平台能撤回、能改消息，驱动没接就不声明。
    # 字数不写死，富文本按请求体字节数截断；条数由 output.max_reply_parts 管。
    capabilities=PlatformCapabilities(
        markdown=True,
        mention=MENTION_NATIVE,
        mention_everyone=True,
        quote=True,
        reactions=frozenset({CHANNEL_GROUP, CHANNEL_PRIVATE}),
        # 驱动把图单独发一条，不和正文混排。
        images=ImageSupport(
            formats=frozenset({"png", "jpeg", "gif", "webp", "bmp"}),
            max_bytes=10 * _MB,
            inline_with_text=False,
            upload_first=True,
        ),
    ),
    secrets=(
        SecretField("app_secret", "App Secret", env="FEISHU_APP_SECRET"),
        # 改了它已有的会话键全部失配，记忆目录分叉到新命名空间。
        SecretField(
            "conversation_hash_secret",
            "会话键摘要密钥",
            env="FEISHU_CONVERSATION_HASH_SECRET",
            file="data/platforms/feishu/conversation_hash_secret",
        ),
    ),
    # 应用是实例的身份：共享组里跟着配置走，两个实例就成了同一个机器人。
    instance_env=("FEISHU_APP_ID", "FEISHU_DOMAIN"),
    account_env="FEISHU_APP_ID",
    entrypoints=("feishu_bot.py",),
)

BUILTIN_PLATFORMS: tuple[PlatformDescriptor, ...] = (QQ_NAPCAT, FEISHU)
