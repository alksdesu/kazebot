"""平台描述的数据结构。只有数据，不导入任何平台库。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

CHANNEL_GROUP = "group"
CHANNEL_PRIVATE = "private"
CHANNEL_BRIDGE = "bridge"
CHANNEL_OTHER = "other"
CHANNEL_KINDS: frozenset[str] = frozenset({CHANNEL_GROUP, CHANNEL_PRIVATE, CHANNEL_BRIDGE, CHANNEL_OTHER})
# 真人对话的两种会话；bridge 是转发桥这类系统会话，other 是认不出种类时的兜底前缀。
CONVERSATION_KINDS: frozenset[str] = frozenset({CHANNEL_GROUP, CHANNEL_PRIVATE})

ID_NUMERIC = "numeric"
ID_STRING = "string"
# 平台侧 ID 在多大范围里唯一：整个平台（QQ 号），或各个机器人账号各一套（按应用发的 openid）。
ID_SCOPE_PLATFORM = "platform"
ID_SCOPE_ACCOUNT = "account"
ID_SCOPES: frozenset[str] = frozenset({ID_SCOPE_PLATFORM, ID_SCOPE_ACCOUNT})

STATE_LIVE = "live"
STATE_ROUTES = "routes"
STATE_ALIASES = "aliases"
STATE_ACTIVE_ACCOUNT = "active_account"
STATE_KINDS: frozenset[str] = frozenset({STATE_LIVE, STATE_ROUTES, STATE_ALIASES, STATE_ACTIVE_ACCOUNT})

HOOK_TRIGGER_POLICY = "trigger_policy"
HOOK_CONSOLE_SCHEMA = "console_schema"
# 模块提供 known_accounts(workspace)：平台自己留下的、登录过的账号，离线迁移认会话键时拿来当候选。
HOOK_KNOWN_ACCOUNTS = "known_accounts"
# 模块提供 account_ops(workspace_root)，约定见 platforms/account_ops.py；控制台的登录、切号、扫码都走它。
HOOK_ACCOUNT_OPS = "account_ops"
# 模块提供 instance_env(index, ports)：多开建新实例时，这个平台的进程要写进 .env 的那几行。
HOOK_INSTANCE_ENV = "instance_env"
# 模块提供 maintenance_tasks()，约定见 platforms/maintenance.py；定期数据清理时平台自己要清的缓存走它。
HOOK_MAINTENANCE = "maintenance"
# 模块提供 process_env_names()：平台进程直接从进程环境读的变量名，共享密钥文件服务不了，manage_secret 不写、建组不抄。
HOOK_PROCESS_ENV = "process_env"

# native 由驱动按平台 ID 渲染成真正的提及，text 只能写成「@名字」的文字。
MENTION_NONE = "none"
MENTION_NATIVE = "native"
MENTION_TEXT = "text"
MENTION_FORMS: frozenset[str] = frozenset({MENTION_NONE, MENTION_NATIVE, MENTION_TEXT})

# data/platform_secrets.yaml 里 <平台 id>.<密钥名> 这两级键名；平台 id 还是 data/platforms/ 下的目录名。
_KEY_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
# config/ 下的文件控制台和 agent 在审批下就能改，还常被整份贴出去问问题，密钥不放那里。
_CONFIG_DIR = "config/"


def normalize_name(value: Any) -> str:
    return str(value or "").strip().lower()


def check_workspace_glob(pattern: str, *, what: str) -> str:
    """工作区相对的 glob：正斜杠分段、不以 / 或盘符开头、没有空段和 . / .. 段。"""
    text = str(pattern or "")
    if not text or text != text.strip():
        raise ValueError(f"{what} must be a non-empty path without surrounding spaces: {pattern!r}")
    if "\\" in text or text.startswith("/") or text[1:2] == ":":
        raise ValueError(f"{what} must be a workspace-relative posix path: {pattern!r}")
    if any(part in {"", ".", ".."} for part in text.split("/")):
        raise ValueError(f"{what} must not contain empty, '.' or '..' segments: {pattern!r}")
    return text


@dataclass(frozen=True)
class ChannelDescriptor:
    # 会话通道名，同时是会话键前缀。
    name: str
    kind: str
    # 会话键是否为「前缀:摘要」。转发桥这类会话直接用真实目标，没有摘要。
    hashed: bool = True

    def __post_init__(self) -> None:
        if self.kind not in CHANNEL_KINDS:
            raise ValueError(f"unknown channel kind: {self.kind!r}")


@dataclass(frozen=True)
class ReplyQuota:
    # 收到一条消息后 window_sec 秒内最多回 limit 条，超出的平台直接拒收。
    limit: int
    window_sec: float

    def __post_init__(self) -> None:
        if self.limit <= 0 or self.window_sec <= 0:
            raise ValueError("a reply quota needs a positive limit and window")

    def public_dict(self) -> dict[str, Any]:
        return {"limit": self.limit, "window_sec": self.window_sec}


@dataclass(frozen=True)
class ImageSupport:
    formats: frozenset[str]
    # 0 表示没有已知上限。
    max_bytes: int = 0
    animated: bool = True
    inline_with_text: bool = True
    # 要先上传换凭据才能发，不能直接给路径或 base64。
    upload_first: bool = False

    def __post_init__(self) -> None:
        formats = frozenset(name for name in (normalize_name(fmt) for fmt in self.formats) if name)
        if not formats:
            raise ValueError("image support needs at least one format")
        if self.max_bytes < 0:
            raise ValueError("max_bytes cannot be negative")
        object.__setattr__(self, "formats", formats)

    def public_dict(self) -> dict[str, Any]:
        return {
            "formats": sorted(self.formats),
            "max_bytes": self.max_bytes,
            "animated": self.animated,
            "inline_with_text": self.inline_with_text,
            "upload_first": self.upload_first,
        }


@dataclass(frozen=True)
class PlatformCapabilities:
    """平台驱动能发什么、有什么限制。默认值按纯文本平台取，富媒体和互动能力没声明就当不支持。"""

    # 单条消息的字数上限；0 表示没有已知上限，只按配置截断。
    max_text_length: int = 0
    markdown: bool = False
    # 一次回复最多分几条；0 表示不限。
    max_split_parts: int = 0
    # 被动回复额度，按会话种类给，没列出的种类不限。
    reply_quotas: Mapping[str, ReplyQuota] = field(default_factory=dict)
    mention: str = MENTION_NONE
    mention_everyone: bool = False
    quote: bool = False
    # 能在别人的消息上贴表态的会话种类；可用的表态由驱动运行时给出。
    reactions: frozenset[str] = frozenset()
    images: ImageSupport | None = None
    # 平台自己的表情，比如 QQ 收藏表情、Discord 服务器表情；目录由驱动运行时给出。
    native_emoji: bool = False
    merged_forward: bool = False
    proactive: bool = True
    # 主动消息每天的额度；0 表示不限。
    proactive_daily_limit: int = 0
    # 能显示「输入中」的会话种类。
    typing: frozenset[str] = frozenset()
    progress_edit: bool = False
    recall: bool = False
    edit: bool = False
    links: bool = True

    def __post_init__(self) -> None:
        if self.mention not in MENTION_FORMS:
            raise ValueError(f"unknown mention form: {self.mention!r}")
        if self.mention_everyone and self.mention == MENTION_NONE:
            raise ValueError("mention_everyone needs a mention form")
        for name in ("max_text_length", "max_split_parts", "proactive_daily_limit"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} cannot be negative")
        kinds = {*self.reply_quotas, *self.reactions, *self.typing}
        if not kinds <= CONVERSATION_KINDS:
            raise ValueError(f"capabilities only apply to conversation kinds, got {sorted(kinds - CONVERSATION_KINDS)}")
        object.__setattr__(self, "reply_quotas", MappingProxyType(dict(self.reply_quotas)))
        object.__setattr__(self, "reactions", frozenset(self.reactions))
        object.__setattr__(self, "typing", frozenset(self.typing))

    def public_dict(self) -> dict[str, Any]:
        return {
            "max_text_length": self.max_text_length,
            "markdown": self.markdown,
            "max_split_parts": self.max_split_parts,
            "reply_quotas": {kind: quota.public_dict() for kind, quota in sorted(self.reply_quotas.items())},
            "mention": self.mention,
            "mention_everyone": self.mention_everyone,
            "quote": self.quote,
            "reactions": sorted(self.reactions),
            "images": None if self.images is None else self.images.public_dict(),
            "native_emoji": self.native_emoji,
            "merged_forward": self.merged_forward,
            "proactive": self.proactive,
            "proactive_daily_limit": self.proactive_daily_limit,
            "typing": sorted(self.typing),
            "progress_edit": self.progress_edit,
            "recall": self.recall,
            "edit": self.edit,
            "links": self.links,
        }


@dataclass(frozen=True)
class InstancePort:
    """多开时每个实例各占一个的监听端口：序号 N 用 base + step * N。"""

    name: str
    base: int
    step: int

    def __post_init__(self) -> None:
        if not _KEY_NAME.match(self.name):
            raise ValueError(f"port name must be lower_snake_case: {self.name!r}")
        if not 1024 < self.base < 65536 or self.step <= 0:
            raise ValueError(f"port {self.name!r} needs a base above 1024 and a positive step")

    def at(self, index: int) -> int:
        return self.base + self.step * index


@dataclass(frozen=True)
class SecretField:
    """平台的一项密钥。值写在 data/platform_secrets.yaml 的 <平台 id> 段或环境变量里，不进 config/。"""

    name: str
    label: str
    # 部署时惯用的环境变量。data/platform_secrets.yaml 没写这一项时才读它。
    env: str = ""
    # 两处都没配时平台自己生成、写进这里的文件，相对工作区。空串表示不自动生成。
    file: str = ""
    # 改那份自动文件位置的环境变量。只给已经在用它的平台，新平台不加。
    file_env: str = ""
    # 平台宿主库自己从进程环境读的这一项的别名，读到就盖过交给它的值，比如 NoneBot 适配器认的 ONEBOT_V11_ACCESS_TOKEN。
    # 值来自配置文件时入口按这些名字一并交给宿主库；工具子进程里照样剥掉，manage_secret 不写、共享组不抄。
    host_env: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _KEY_NAME.match(self.name):
            raise ValueError(f"secret name must be lower_snake_case: {self.name!r}")
        if not self.label.strip():
            raise ValueError(f"secret {self.name!r} needs a label")
        for env in (self.env, self.file_env):
            if env and not _ENV_NAME.match(env):
                raise ValueError(f"secret {self.name!r} env name must be UPPER_SNAKE_CASE: {env!r}")
        if self.file_env and not self.file:
            raise ValueError(f"secret {self.name!r} declares file_env without a default file")
        if self.file:
            check_workspace_glob(self.file, what=f"secret {self.name!r} file")
            if self.file.startswith(_CONFIG_DIR):
                raise ValueError(f"secret {self.name!r} file must not live under config/: {self.file!r}")
        self._check_host_env()

    def _check_host_env(self) -> None:
        if isinstance(self.host_env, str):
            raise ValueError(f"secret {self.name!r} host_env must list env names, not be a single string")
        aliases = tuple(self.host_env)
        bad = [alias for alias in aliases if not isinstance(alias, str) or not _ENV_NAME.match(alias)]
        if bad:
            raise ValueError(f"secret {self.name!r} host env names must be UPPER_SNAKE_CASE: {bad}")
        if len(aliases) != len(set(aliases)):
            raise ValueError(f"duplicate host env names in secret {self.name!r}")
        own = sorted(set(aliases) & {self.env, self.file_env})
        if own:
            raise ValueError(f"secret {self.name!r} lists its own env names as host aliases: {own}")
        object.__setattr__(self, "host_env", aliases)


@dataclass(frozen=True)
class PlatformDescriptor:
    id: str
    display_name: str
    # 称呼这个平台的用户时用的前缀，比如提醒署名「QQ 12345」。
    short_name: str
    # 诊断里「连接」这一项没通过时让人先查什么；空串用通用的说法。
    connection_hint: str = ""
    # 适配进程要连上的那一端怎么称呼，控制台的连接卡片上这么写；空串写「平台」。
    connection_peer: str = ""
    # platform_auth.platform 的历史取值，读到它们都算这个平台。
    aliases: frozenset[str] = frozenset()
    channels: tuple[ChannelDescriptor, ...] = ()
    id_shape: str = ID_STRING
    # 按账号分的 ID 在别名表里带上账号记，两个号各自的同一串 ID 不会被当成同一个人。拿不准就按账号分。
    id_scope: str = ID_SCOPE_ACCOUNT
    # 加盐、加账号隔离之前就攒下会话数据的平台：会话键允许不带账号作用域，首次启动发现存量数据就钉在无盐上。
    # 只给已经在用它的平台，新平台不加。
    legacy_conversation_keys: bool = False
    # 平台配置文件，相对工作区；空串表示这个平台没有热载配置。
    config_path: str = ""
    # 覆盖配置路径的环境变量。只给已经在用它的平台，新平台不加。
    config_env: str = ""
    # 按人的资料（称呼、头衔），相对工作区，键和别名表一样；空串表示没有。里面是明文 ID，自动算作私密文件。
    profiles_path: str = ""
    # 覆盖资料文件路径的环境变量。只给已经在用它的平台，新平台不加。
    profiles_env: str = ""
    # 由适配器写、核心只读的状态文件：live 公布生效配置与运行事实，routes 是稳定会话键到真实会话键，
    # aliases 是匿名别名表，active_account 是当前登录账号，会话键摘要按它分作用域。
    # 默认在 data/platforms/<id>/ 下用标准文件名；这里只给升级前就在用老文件名的平台，写 data/ 下的相对路径。
    state_files: Mapping[str, str] = field(default_factory=dict)
    # 改老状态文件位置的环境变量，按状态项。只给已经在用它的平台，新平台不加。
    state_env: Mapping[str, str] = field(default_factory=dict)
    # 核心层需要调用的平台策略：名字 → 模块路径，按需导入。
    hooks: Mapping[str, str] = field(default_factory=dict)
    capabilities: PlatformCapabilities = field(default_factory=PlatformCapabilities)
    # 平台自己的密钥：连接令牌、AppSecret 这类。读取顺序是 data/platform_secrets.yaml 的 <平台 id> 段 > env > 自动生成的文件。
    secrets: tuple[SecretField, ...] = ()
    # 平台宿主库自己从环境变量读、没有 SecretField 的密钥，比如 NoneBot 适配器认的上报签名密钥；某项密钥的别名记在它的 host_env 上。
    # 工具子进程里照样剥掉；这些名字只认进程环境，manage_secret 不写、共享组不抄。
    host_secret_env: tuple[str, ...] = ()
    # 其他夹着凭据的文件（glob，相对工作区），比如排队的账号操作里带着管理员令牌。
    # 和自动生成的密钥文件一样，agent 读、写、经聊天外传都拒绝。
    secret_files: tuple[str, ...] = ()
    # 只由平台自己的代码写的文件（glob）：agent 改写一律拒绝，也不能外传。state_files 自动算在内。
    owned_files: tuple[str, ...] = ()
    # 记着真实号码、审批下允许修改的文件（glob）：只是不能经聊天外传。配置文件自动算在内。
    private_files: tuple[str, ...] = ()
    # 多开时这个平台的进程在每个实例里要占的端口。序号 0 必须等于单实例部署原有的那组，已有部署才不用改端口。
    instance_ports: tuple[InstancePort, ...] = ()
    # 建实例时 instance_env 钩子写进 .env 的变量名。端口、监听地址、连接令牌都是实例身份，共享组里不能跟着配置走。
    instance_env: tuple[str, ...] = ()
    # 账号写在实例 .env 的哪个变量里：建实例时照它写，supervisor 启动时照它记进清单。登录之后才知道账号的平台留空。
    account_env: str = ""
    # root 侧建协议端容器时从实例 .env 读的设备身份（主机名、MAC 这类）。每个实例是一台设备，共享组里不能跟着走。
    device_env: tuple[str, ...] = ()
    # 平台进程的入口脚本（相对工作区）。和 engine/** 一样是重启即执行的代码，policy 默认要审批才能改。
    entrypoints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not _KEY_NAME.match(self.id):
            raise ValueError(f"platform id must be lower_snake_case: {self.id!r}")
        if self.id_shape not in {ID_NUMERIC, ID_STRING}:
            raise ValueError(f"unknown id shape: {self.id_shape!r}")
        if self.id_scope not in ID_SCOPES:
            raise ValueError(f"unknown id scope: {self.id_scope!r}")
        names = [channel.name for channel in self.channels]
        if len(names) != len(set(names)):
            raise ValueError(f"duplicate channel names in platform {self.id!r}")
        declared = {*self.capabilities.reply_quotas, *self.capabilities.reactions, *self.capabilities.typing}
        missing = declared - {channel.kind for channel in self.channels}
        if missing:
            raise ValueError(f"platform {self.id!r} declares capabilities for kinds it has no channel for: {sorted(missing)}")
        secret_names = [secret.name for secret in self.secrets]
        if len(secret_names) != len(set(secret_names)):
            raise ValueError(f"duplicate secret names in platform {self.id!r}")
        secret_envs = [secret.env for secret in self.secrets if secret.env]
        if len(secret_envs) != len(set(secret_envs)):
            raise ValueError(f"duplicate secret env names in platform {self.id!r}")
        port_names = [port.name for port in self.instance_ports]
        if len(port_names) != len(set(port_names)):
            raise ValueError(f"duplicate instance port names in platform {self.id!r}")
        bad_env = [name for name in self.instance_env if not _ENV_NAME.match(name)]
        if bad_env:
            raise ValueError(f"platform {self.id!r} instance env names must be UPPER_SNAKE_CASE: {bad_env}")
        # 账号就是实例身份：没列进 instance_env，共享组会把它连同配置抄给组里别的实例。
        if self.account_env and self.account_env not in self.instance_env:
            raise ValueError(f"platform {self.id!r} account env must be one of its instance env names: {self.account_env!r}")
        if isinstance(self.device_env, str):
            raise ValueError(f"platform {self.id!r} device_env must list env names, not be a single string")
        bad_device = [name for name in self.device_env if not _ENV_NAME.match(name)]
        if bad_device:
            raise ValueError(f"platform {self.id!r} device env names must be UPPER_SNAKE_CASE: {bad_device}")
        for kind, patterns in (
            ("secret_files", self.secret_files),
            ("owned_files", self.owned_files),
            ("private_files", self.private_files),
            ("entrypoints", self.entrypoints),
        ):
            for pattern in patterns:
                check_workspace_glob(pattern, what=f"platform {self.id!r} {kind} entry")
        misplaced = [pattern for pattern in self.secret_files if pattern.startswith(_CONFIG_DIR)]
        if misplaced:
            raise ValueError(f"platform {self.id!r} keeps secret files under config/: {misplaced}")
        self._check_movable_file("config", self.config_path, self.config_env)
        self._check_movable_file("profiles", self.profiles_path, self.profiles_env)
        self._check_state_files()
        self._check_host_secret_env()
        object.__setattr__(self, "state_files", MappingProxyType(dict(self.state_files)))
        object.__setattr__(self, "state_env", MappingProxyType(dict(self.state_env)))
        object.__setattr__(self, "hooks", MappingProxyType(dict(self.hooks)))
        for name in (
            "secrets", "host_secret_env", "secret_files", "owned_files", "private_files",
            "instance_ports", "instance_env", "device_env", "entrypoints",
        ):
            object.__setattr__(self, name, tuple(getattr(self, name)))

    def _check_movable_file(self, what: str, path: str, env: str) -> None:
        # 保护规则把这个路径原样当 glob 用，写歪了等于没护住。
        if path:
            check_workspace_glob(path, what=f"platform {self.id!r} {what} file")
        if env and not path:
            raise ValueError(f"platform {self.id!r} moves a {what} file it does not have")
        if env and not _ENV_NAME.match(env):
            raise ValueError(f"platform {self.id!r} {what} env name must be UPPER_SNAKE_CASE: {env!r}")

    def _check_state_files(self) -> None:
        unknown = sorted(set(self.state_files) - STATE_KINDS)
        if unknown:
            raise ValueError(f"platform {self.id!r} declares unknown state files: {unknown}")
        for name in self.state_files.values():
            check_workspace_glob(f"data/{name}", what=f"platform {self.id!r} state file")
        standard = sorted(set(self.state_env) - set(self.state_files))
        if standard:
            raise ValueError(f"platform {self.id!r} moves state files it keeps in the standard place: {standard}")
        for env in self.state_env.values():
            if not _ENV_NAME.match(env):
                raise ValueError(f"platform {self.id!r} state env name must be UPPER_SNAKE_CASE: {env!r}")

    def _check_host_secret_env(self) -> None:
        if isinstance(self.host_secret_env, str):
            raise ValueError(f"platform {self.id!r} host_secret_env must list env names, not be a single string")
        names = list(self.host_secret_env)
        bad = [name for name in names if not isinstance(name, str) or not _ENV_NAME.match(name)]
        if bad:
            raise ValueError(f"platform {self.id!r} host secret env names must be UPPER_SNAKE_CASE: {bad}")
        declared = names + [alias for secret in self.secrets for alias in secret.host_env]
        if len(declared) != len(set(declared)):
            raise ValueError(f"duplicate host secret env names in platform {self.id!r}")
        # env_scope 先判实例身份：两边都写的名字只会被当成实例身份，声明自相矛盾。
        clash = sorted(set(declared) & self.identity_env_names())
        if clash:
            raise ValueError(f"platform {self.id!r} declares host secret env names that are already instance identity: {clash}")

    def host_env_names(self) -> frozenset[str]:
        """平台宿主库自己从进程环境读的密钥变量名：各项密钥的 host_env，加上没有 SecretField 的 host_secret_env。"""
        names = set(self.host_secret_env)
        for secret in self.secrets:
            names.update(secret.host_env)
        return frozenset(names)

    def identity_env_names(self) -> frozenset[str]:
        """这个平台声明成实例身份的环境变量：instance_env、device_env、密钥和它自动文件的位置，挪配置、资料和状态文件用的那几个。"""
        names = {*self.instance_env, *self.device_env}
        names.update(secret.env for secret in self.secrets if secret.env)
        names.update(secret.file_env for secret in self.secrets if secret.file_env)
        names.update(env for env in (self.config_env, self.profiles_env) if env)
        names.update(self.state_env.values())
        return frozenset(names)

    def names(self) -> frozenset[str]:
        return frozenset({self.id, *self.aliases, *(channel.name for channel in self.channels)})

    def channel(self, name: Any) -> ChannelDescriptor | None:
        key = normalize_name(name)
        return next((channel for channel in self.channels if channel.name == key), None)

    def secret(self, name: str) -> SecretField:
        """按名字取一项密钥的声明。没声明就是调用方写错了，直接抛。"""
        for secret in self.secrets:
            if secret.name == name:
                return secret
        raise KeyError(f"platform {self.id!r} declares no secret {name!r}")

    def public_dict(self) -> dict[str, Any]:
        """给控制台看的那一份：不含模块路径、环境变量名这类部署细节。"""
        return {
            "id": self.id,
            "display_name": self.display_name,
            "short_name": self.short_name,
            "id_shape": self.id_shape,
            "channels": [
                {"name": channel.name, "kind": channel.kind, "hashed": channel.hashed}
                for channel in self.channels
            ],
            "has_config": bool(self.config_path),
            "hooks": sorted(self.hooks),
            "capabilities": self.capabilities.public_dict(),
            # 控制台提示人去服务器上查哪个进程、它该连着谁时要用。
            "entrypoints": list(self.entrypoints),
            "connection_peer": self.connection_peer,
            "connection_hint": self.connection_hint,
        }
