"""管理能力的授权判定。

各平台的管理命令门共用这一份档位表：每项能力授予到哪一档、群主拿到之后管得着哪个群。
群角色按这里的词表判，平台自己的角色名由适配器先映射过来。
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from platforms.ids import normalize_id, same_id

if TYPE_CHECKING:
    from platforms.inbound import InboundFacts

# 授权档位，由窄到宽。值是「这项能力最宽给到谁」，不是「谁在用」。
OFF = "off"
LISTED = "admin"
OWNER = "owner"
GROUP_ADMIN = "group_admin"

GRANTS: tuple[str, ...] = (OFF, LISTED, OWNER, GROUP_ADMIN)

# 请求者身份档，越大权越高。
RANK_MEMBER = 0
RANK_GROUP_ADMIN = 1
RANK_OWNER = 2
RANK_LISTED = 3

# 档位 → 放行所需的最低身份档。off 用一个谁都够不着的数，名单里的人也一样被挡住 ——
# 「这项能力我不想要」是运营者的合法选择，留后门反而让开关不可信。
_MIN_RANK: Mapping[str, int] = MappingProxyType({
    OFF: RANK_LISTED + 1,
    LISTED: RANK_LISTED,
    OWNER: RANK_OWNER,
    GROUP_ADMIN: RANK_GROUP_ADMIN,
})

# 群角色词表。平台原生叫法各不相同，适配器映射成这三个之一，认不出的留空。
ROLE_OWNER = "owner"
ROLE_ADMIN = "admin"
ROLE_MEMBER = "member"

_ROLE_RANK: Mapping[str, int] = MappingProxyType({
    ROLE_OWNER: RANK_OWNER,
    ROLE_ADMIN: RANK_GROUP_ADMIN,
})

CROSS_GROUP_DENIED = "你的权限只在本群有效，不能对其他群或私聊执行这个操作。"

# 「关掉」的其他写法。写 no 的意图明确，不认就等于把他想关的门按默认档打开；
# on / yes / true 相反 —— 对应哪一档没有答案，只能回落默认。
_OFF_WORDS = frozenset({"no", "false"})


@dataclass(frozen=True)
class Capability:
    """一项管理能力。key 同时是平台配置文件的键名和控制台的字段名。"""

    key: str
    name: str
    desc: str
    # 配置能开到的最宽档位。超出的值会被夹回来 —— 全局能力给了群主就等于给了所有群。
    widest: str
    # True = 群主/群管拿到之后只能作用于自己那个群，目标要另外夹（scope_deny_reason）。
    group_scoped: bool = False
    default: str = LISTED


CAP_APPROVAL = "approval"
CAP_MODEL = "model"
CAP_DRAW_PRESET = "draw_preset"
CAP_CUSTOM_FACE = "custom_face"
CAP_CROSS_SESSION = "cross_session"
CAP_CLEAR_MEMORY = "clear_memory"
CAP_DREAM = "dream"
CAP_PROACTIVE = "proactive"
CAP_SEND_DEAD_LETTER = "send_dead_letter"

CAPABILITIES: tuple[Capability, ...] = (
    Capability(
        CAP_APPROVAL, "审批",
        "工具调用需要人工放行时，私发给有这项权限的人。没有人有这项权限时一律自动拒绝。",
        widest=LISTED,
    ),
    Capability(
        CAP_MODEL, "切换模型",
        "查看和切换当前对话模型。改的是全局配置，所有会话一起变。",
        widest=LISTED,
    ),
    Capability(
        CAP_DRAW_PRESET, "切换画师串",
        "改绘图预设。同样是全局的。",
        widest=LISTED,
    ),
    Capability(
        CAP_CUSTOM_FACE, "表情包管理",
        "同步、命名、删除 bot 的收藏表情。改的是 bot 账号自己的表情库。",
        widest=LISTED,
    ),
    Capability(
        CAP_CROSS_SESSION, "跨会话投递",
        "借 bot 的身份往任意人或群发消息。没有这项权限的人只能把内容发回自己或本群。",
        widest=LISTED,
    ),
    Capability(
        CAP_CLEAR_MEMORY, "清空群记忆",
        "清掉某个群的对话记忆。给到群主时只能清他自己那个群。",
        widest=GROUP_ADMIN, group_scoped=True,
    ),
    Capability(
        CAP_DREAM, "整理记忆",
        "手动触发一次记忆整理：合并重复、清掉过期。整理的是全部会话和人物档案，不限本群，所以不给群主。",
        widest=LISTED,
    ),
    Capability(
        CAP_PROACTIVE, "主动发送",
        "让 bot 主动发消息、发文件、发合并转发。给到群主时目标只能是他自己那个群。",
        widest=GROUP_ADMIN, group_scoped=True,
    ),
    Capability(
        CAP_SEND_DEAD_LETTER, "发送死信",
        "查看和放行卡住的投递记录。清单里带真实群号和账号，只能给管理员名单。",
        widest=LISTED,
    ),
)

BY_KEY: Mapping[str, Capability] = MappingProxyType({cap.key: cap for cap in CAPABILITIES})


def clamp(capability_key: str, grant: Any) -> str:
    """把配置里的档位收进这项能力允许的范围。认不出的值回落默认档。"""
    cap = BY_KEY.get(capability_key)
    if cap is None:
        return LISTED
    # dry-run 的档位从 JSON 来，`false` 到这里仍然是真布尔，yaml 那侧的字符串路径管不到它。
    if grant is False:
        return OFF
    # `true` 没有对应档位，按这项能力的默认档处理，而不是当成「开到最宽」。
    if grant is True:
        return cap.default
    token = str(grant if grant is not None else "").strip().lower()
    if token in _OFF_WORDS:
        return OFF
    if token not in _MIN_RANK:
        return cap.default
    if _MIN_RANK[token] < _MIN_RANK[cap.widest]:
        return cap.widest
    return token


@dataclass(frozen=True)
class Requester:
    """一次命令请求的身份。ID 一律是字符串；group_id 为空串表示私聊，group_role 私聊恒为空串。"""

    user_id: str
    listed_admin: bool
    group_id: str = ""
    group_role: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "user_id", normalize_id(self.user_id))
        object.__setattr__(self, "group_id", normalize_id(self.group_id))

    @classmethod
    def from_facts(cls, facts: "InboundFacts") -> "Requester":
        """入站事实里的身份原样搬过来。匿名的人没有核验过的号，群角色也不作数。"""
        sender, conversation = facts.sender, facts.conversation
        return cls(
            user_id=sender.platform_id,
            listed_admin=bool(sender.platform_id) and sender.listed_admin,
            group_id=conversation.raw_id if conversation.is_group else "",
            group_role="" if sender.anonymous else sender.group_role,
        )

    @property
    def in_group(self) -> bool:
        return bool(self.group_id)

    @property
    def rank(self) -> int:
        if self.listed_admin:
            return RANK_LISTED
        # 群角色只在群里成立：私聊没有「本群」，群主在私聊里就是个普通用户。
        if not self.in_group:
            return RANK_MEMBER
        return _ROLE_RANK.get(str(self.group_role or "").strip().lower(), RANK_MEMBER)


def allows(capability_key: str, grant: Any, requester: Requester) -> bool:
    """身份档够不够这项能力的门槛。目标范围另判，见 scope_deny_reason。"""
    return requester.rank >= _MIN_RANK[clamp(capability_key, grant)]


def scope_deny_reason(capability_key: str, requester: Requester, target_group_id: Any) -> str:
    """作用域夹紧；空串表示允许。

    群主的权限只在自己群里成立。少了这一层，「把清空群记忆给群主」就变成了
    「让群主清掉 bot 待过的每一个群」—— 他只要在自己群里带上别人的群号。
    """
    if requester.listed_admin:
        return ""
    cap = BY_KEY.get(capability_key)
    if cap is None or not cap.group_scoped:
        return ""
    if not requester.in_group:
        return CROSS_GROUP_DENIED
    return "" if same_id(target_group_id, requester.group_id) else CROSS_GROUP_DENIED


def may_see_target_roster(requester: Requester) -> bool:
    """能不能看整份目标清单。清单里是 bot 待过的每个群和能私聊的每个人，
    群主的权限只到自己那个群，这份清单本身就超出他该知道的范围。"""
    return requester.listed_admin


@dataclass(frozen=True)
class Gate:
    """一个请求者面前的各道能力门。grant_of 给出配置里某项能力眼下开到哪一档。"""

    requester: Requester
    grant_of: Callable[[str], Any]

    def allows(self, capability_key: str) -> bool:
        """这个人有没有这项能力。目标范围另判，见 scope_denied。"""
        return allows(capability_key, self.grant_of(capability_key), self.requester)

    def denial(self, capability_key: str, fallback: str) -> str | None:
        """没有这项能力时回什么。None = 当作没有这个命令，一个字都不回。"""
        # 档位关掉这件事只有名单里的人听得懂，对别人说等于公布这项能力存在。
        if self.grant_of(capability_key) != OFF:
            return fallback
        if not self.requester.listed_admin:
            return None
        cap = BY_KEY.get(capability_key)
        return f"「{cap.name if cap else capability_key}」已在配置里关闭。"

    def scope_denied(self, capability_key: str, target_group_id: Any) -> str:
        return scope_deny_reason(capability_key, self.requester, target_group_id)

    @property
    def sees_target_roster(self) -> bool:
        return may_see_target_roster(self.requester)


def catalog(capabilities: Iterable[Capability] = CAPABILITIES) -> list[dict[str, Any]]:
    """公布给控制台的能力清单，平台只公布自己接了的那几项。档位选项按这项能力实际允许的范围给，
    免得界面上摆出一个选了也会被夹回去的选项。"""
    return [
        {
            "key": cap.key,
            "name": cap.name,
            "desc": cap.desc,
            "default": cap.default,
            "group_scoped": cap.group_scoped,
            "grants": [g for g in GRANTS if _MIN_RANK[g] >= _MIN_RANK[cap.widest]],
        }
        for cap in capabilities
    ]
