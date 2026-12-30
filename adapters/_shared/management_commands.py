"""不经过模型的管理指令：看和换模型、整理记忆、清群记忆、表情包库、放行卡住的投递。

判别、能力门和回话各平台共用；怎么认群、往哪回归平台自己。
处理函数给 None 一律是「不是这条指令」，调用方接着往下判。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import shutil
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

from engine.memory_hit_cache import prune_namespace_hits
from engine.memory_namespace import memory_book_files
from stickers.store import STATE_LIBRARY, STATE_PENDING

from .capability import (
    CAP_CLEAR_MEMORY,
    CAP_CUSTOM_FACE,
    CAP_DREAM,
    CAP_MODEL,
    CAP_SEND_DEAD_LETTER,
    Gate,
)
from .command_syntax import ONE_ARG, REST, command_re
from .send_guard import AmbiguousClaim

logger = logging.getLogger(__name__)

UNAVAILABLE = "该请求不可用。"
NOT_READY = "Clonoth Agent 尚未初始化，请稍后重试。"
_MODEL_DENIED = "模型命令仅限 Clonoth 管理员使用。"
_STICKER_DENIED = "表情包库的写操作仅限 Clonoth 管理员。"

MODEL_SWITCH_RE = command_re(("切换模型", "切换主模型", "切模型", "设置模型", "setmodel", "switchmodel"), ONE_ARG)
MODEL_SHOW_RE = command_re(("当前模型", "查看模型", "model", "showmodel"))
DREAM_RE = command_re(("整理记忆", "记忆整理", "整理一下记忆", "dream"))
CLEAR_GROUP_MEMORY_RE = command_re(
    ("清除群记忆", "清空群记忆", "清理群记忆", "清除群聊记忆", "清空群聊记忆", "清理群聊记忆"), REST,
)
STICKER_RE = command_re(("表情包", "表情包库", "图库"), REST)
DEAD_LETTER_RE = command_re(("发送死信", "投递死信"), REST)
_DEAD_LETTER_CLEAR_RE = re.compile(r"^(?:清理|清除|放行)\s*(\S+)$")
_DEAD_LETTER_ALL_WORDS = frozenset({"全部", "所有", "all"})
_DEAD_LETTER_LIST_LIMIT = 20
_DEAD_LETTER_ERROR_CHARS = 60

# (能力, 用法, 说明)。能力为空 = 谁都能用。
HelpEntry = tuple[str, str, str]
HELP_MODEL: tuple[HelpEntry, ...] = (
    (CAP_MODEL, "/当前模型", "看主模型是哪个"),
    (CAP_MODEL, "/切换模型 <名>", "改全局主模型"),
)
HELP_CLEAR_MEMORY: HelpEntry = (CAP_CLEAR_MEMORY, "/清除群记忆 [群名]", "清掉群的长期记忆")
HELP_DREAM: HelpEntry = (CAP_DREAM, "/整理记忆", "立刻整理一遍记忆：合并重复、清掉过期")
HELP_DEAD_LETTER: HelpEntry = (CAP_SEND_DEAD_LETTER, "/发送死信", "查看并放行卡住的投递（只能私聊）")
HELP_STICKER: HelpEntry = ("", "/表情包 帮助", "表情包库的全部命令")

STICKER_HELP = (
    "表情包库命令：\n"
    "1) /表情包 统计\n"
    "2) /表情包 列表 或 /表情包 列表 30\n"
    "3) /表情包 待审 —— 看还没过筛的\n"
    "4) /表情包 通过 名字 —— 待审转入库\n"
    "5) /表情包 丢弃 名字 —— 丢掉并记住，同一张不会再收\n"
    "6) /表情包 删除 名字 —— 彻底删，之后还能被重新收\n"
    "7) /表情包 改名 旧名 新名\n"
    "8) /表情包 标签 名字 开心,猫\n"
    "9) /表情包 重打标 或 /表情包 重打标 失败\n"
    "10) /表情包 备份\n"
    "提示：AI 发表情包和发收藏表情用的是同一个 [表情:名称]；开关在控制台的表情包页。"
)
_STICKER_HELP_WORDS = frozenset({"帮助", "help", "?", "？"})
_STICKER_LIST_DEFAULT = 20
_STICKER_LIST_MAX = 50
_STICKER_HASH_PREFIX_MIN = 6
_STICKER_HASH_SCAN = 500


def help_lines(entries: Iterable[HelpEntry], gate: Gate) -> list[str]:
    """按调用者实际拿得到的能力过滤指令表：列出来的只有他能用的那些。"""
    return [f"{usage} —— {said}" for needed, usage, said in entries if not needed or gate.allows(needed)]


async def model(text: str, *, gate: Gate, client: Any) -> str | None:
    """/当前模型 和 /切换模型 <名>。改的是全局主模型，引擎每轮任务前重新取配置，不用重启。"""
    text = (text or "").strip()
    showing = MODEL_SHOW_RE.match(text) is not None
    switching = MODEL_SWITCH_RE.match(text)
    if not showing and switching is None:
        return None
    if client is None:
        return NOT_READY
    if not gate.allows(CAP_MODEL):
        # 底层模型名和切换能力都不向没有这项能力的人暴露。
        return gate.denial(CAP_MODEL, _MODEL_DENIED)
    if showing:
        try:
            config = await client.get_openai_config()
        except Exception as exc:
            logger.warning("get openai config failed: %s", exc, exc_info=True)
            return f"❌ 获取当前模型失败：{exc}"
        return f"ℹ️ 当前 model → {config.model or '(未设置)'}\n切换：/切换模型 <模型名>"
    wanted = switching.group(1).strip().strip("`\"'").strip()
    if not wanted:
        return "用法：/切换模型 <模型名>"
    try:
        out = await client.update_openai_config(model=wanted)
    except Exception as exc:
        logger.warning("switch global model failed: %s", exc, exc_info=True)
        return f"❌ 切换失败：{exc}"
    applied = _applied_model(out) or wanted
    logger.info("admin %s switched global model -> %s", gate.requester.user_id, applied)
    return f"✅ model → {applied}"


def _applied_model(out: Any) -> str:
    try:
        return str((out or {}).get("openai", {}).get("model") or "").strip()
    except Exception:
        return ""


async def dream(text: str, *, gate: Gate, client: Any, conversation_key: str) -> str | None:
    """/整理记忆：手动跑一次记忆整理。只等到「已受理」，摘要由引擎跑完后推回这个会话。"""
    if not DREAM_RE.match((text or "").strip()):
        return None
    if not gate.allows(CAP_DREAM):
        return gate.denial(CAP_DREAM, UNAVAILABLE)
    if client is None:
        return NOT_READY
    try:
        out = await client.run_dream_now(notify_conversation_key=conversation_key)
    except Exception as exc:
        logger.warning("trigger dream failed: %s", exc, exc_info=True)
        return f"❌ 触发整理失败：{exc}"
    status = str((out or {}).get("status") or "")
    if status == "started":
        return "已开始整理记忆，跑完把摘要发这儿。通常要几分钟。"
    if status == "busy":
        return "上一轮整理还在跑，等它结束再来。"
    return "引擎没接住这次触发（任务通道不可用），看一下服务状态。"


def clear_group_memory_target(text: str) -> str | None:
    """是不是 /清除群记忆。None 不是；空串是没带参数；否则是点名的那个群。"""
    match = CLEAR_GROUP_MEMORY_RE.match(str(text or "").strip())
    return None if match is None else match.group(1).strip()


def clear_memory_namespace(workspace: Path, namespace: str) -> tuple[bool, int]:
    """删掉一个记忆目录和它的命中记录。返回 (目录存在过没有, 删了几个记忆本)。"""
    if not namespace:
        # 空串拼出来就是 data/memory 根目录，删下去是所有会话的记忆。
        return False, 0
    directory = Path(workspace) / "data" / "memory" / namespace
    existed = directory.is_dir()
    books = 0
    if existed:
        try:
            books = len(memory_book_files(directory))
        except Exception:
            books = 0
        try:
            shutil.rmtree(directory)
        except Exception:
            logger.exception("remove memory namespace failed: %s", directory)
            existed = False
    # 引擎那边的目录缓存靠它自己的 TTL 过期：它是另一个进程，在这里清的只会是本进程里一份空的。
    _prune_hits(workspace, namespace)
    return existed, books


def _prune_hits(workspace: Path, namespace: str) -> None:
    # 命中缓存是全局一个文件，整份删掉会抹平别的会话的「最近命中」，之后的扫除会误删常被召回的老条目。
    try:
        prune_namespace_hits(Path(workspace), namespace)
    except Exception:
        logger.debug("prune hit cache failed", exc_info=True)


def current_group_cleared(existed: bool, books: int) -> str:
    if existed:
        return f"已清空当前群的记忆（删除 {books} 个记忆本）。"
    return "当前群没有可清理的记忆（记忆目录为空或从未生成）。"


def named_group_cleared(label: str, existed: bool, books: int) -> str:
    if existed:
        return f"已清空群「{label}」的记忆（删除 {books} 个记忆本）。"
    return f"群「{label}」没有可清理的记忆（记忆目录为空或从未生成）。"


def clearable_groups_text(names: Sequence[str], *, empty: str, tip: str, limit: int = 80) -> str:
    """私聊里不带参数时给的清单和用法。empty、tip 是平台自己的说法：群从哪来、还能怎么点名。"""
    body = "、".join(names[:limit]) if names else empty
    return (
        "【可清理群记忆的群】\n"
        + body
        + "\n\n用法：/清除群记忆 <群名>\n"
        "例如：/清除群记忆 " + (names[0] if names else "某群")
        + "\n提示：" + tip
    )


def parse_dead_letter(text: str) -> tuple[str, str] | None:
    """解析 /发送死信，给 (动作, 参数)；不是这条指令给 None。"""
    match = DEAD_LETTER_RE.match(str(text or "").strip())
    if match is None:
        return None
    tail = match.group(1).strip()
    if not tail:
        return ("list", "")
    clearing = _DEAD_LETTER_CLEAR_RE.match(tail)
    if clearing is None:
        # 「发送死信吧」这类尾串不是编号，回用法提示而不是拿它去查记录。
        return ("unknown", tail)
    handle = clearing.group(1).strip()
    return ("clear_all", "") if handle in _DEAD_LETTER_ALL_WORDS else ("clear", handle)


def dead_letter_private_only(text: str, *, gate: Gate, exposes: str) -> str | None:
    """群里命中这条只能私聊的指令时说清楚，别默默丢给模型烧一轮。exposes 是清单里露出来的东西。"""
    if DEAD_LETTER_RE.match((text or "").strip()) is None:
        return None
    # 提示本身也会暴露指令存在：没这项能力的人照常走聊天。
    if not gate.allows(CAP_SEND_DEAD_LETTER):
        return None
    return f"死信清单里有{exposes}，只在私聊里出。私聊我发 /发送死信。"


def _dead_letter_lines(claims: Sequence[AmbiguousClaim], label_of: Callable[[str], str]) -> str:
    return "\n".join(
        f"{claim.handle} {label_of(claim.key)} "
        f"{dt.datetime.fromtimestamp(claim.updated).strftime('%m-%d %H:%M')} "
        f"{claim.last_error[:_DEAD_LETTER_ERROR_CHARS]}"
        for claim in claims
    )


async def dead_letter(text: str, *, gate: Gate, store: Any, label_of: Callable[[str], str]) -> str | None:
    """/发送死信：不带参数列出卡住的投递，带「清理 <编号>」放行一条。

    只该挂在私聊入口：清单里带真实的去向，群里打出来等于广播给群成员。label_of 把防重键读成去向。
    """
    parsed = parse_dead_letter(text)
    if parsed is None:
        return None
    if not gate.allows(CAP_SEND_DEAD_LETTER):
        return gate.denial(CAP_SEND_DEAD_LETTER, UNAVAILABLE)
    action, handle = parsed
    if action == "unknown":
        return "用法：/发送死信 查看卡住的投递；/发送死信 清理 <编号> 放行一条；/发送死信 清理 全部。"
    operator = gate.requester.user_id
    cleared_event = f"{store.log_namespace}_dead_letter_cleared"
    if action == "list":
        claims = await store.ambiguous_claims(limit=_DEAD_LETTER_LIST_LIMIT)
        if not claims:
            return "当前没有卡住的投递记录。"
        total = await store.ambiguous_count()
        header = f"【卡住的投递（共 {total} 条，显示前 {_DEAD_LETTER_LIST_LIMIT} 条）】"
        usage = (
            "放行：/发送死信 清理 <编号>；全部放行：/发送死信 清理 全部\n"
            "放行等于承认这条消息平台可能已经收到过，之后同样内容再发一次就会重复。"
        )
        return f"{header}\n{_dead_letter_lines(claims, label_of)}\n\n{usage}"
    if action == "clear_all":
        count = await store.clear_all_ambiguous()
        logger.warning(cleared_event, extra={"idempotency_key": "*", "operator": operator, "count": count})
        return f"已放行 {count} 条。其中任意一条都可能已经送到过，重发会重复。"
    candidates = [claim for claim in await store.ambiguous_claims(limit=0) if claim.handle.startswith(handle)]
    if not candidates:
        return "没有这个编号的记录，可能已到期自动放行。"
    if len(candidates) > 1:
        return "编号不唯一，请多输几位。"
    claim = candidates[0]
    if not await store.clear_ambiguous(claim.key):
        return "没有这个编号的记录，可能已到期自动放行。"
    logger.warning(cleared_event, extra={"idempotency_key": claim.key, "operator": operator})
    return f"已放行 {claim.handle}（{label_of(claim.key)}）。这条消息平台可能已经收到过，同样内容再发一次就会重复。"


def _sticker_line(row: Any) -> str:
    tags = "、".join(row.tags[:5]) or "还没打标"
    return f"{row.name}（{tags}）"


def find_sticker(store: Any, token: str) -> Any:
    """先按名字找，找不到再当哈希前缀。名字是给人用的，哈希是给出问题时兜底的。"""
    row = store.by_name(token)
    if row is not None:
        return row
    token = token.strip().lower()
    if len(token) < _STICKER_HASH_PREFIX_MIN:
        return None
    return next((item for item in store.browse(limit=_STICKER_HASH_SCAN) if item.sha256.startswith(token)), None)


def _sticker_listing(store: Any, head: str, tail: str) -> str:
    wanted = STATE_LIBRARY if head == "列表" else STATE_PENDING
    try:
        limit = min(max(int(tail), 1), _STICKER_LIST_MAX) if tail else _STICKER_LIST_DEFAULT
    except ValueError:
        limit = _STICKER_LIST_DEFAULT
    rows = store.browse(state=wanted, limit=limit)
    if not rows:
        return "待审池是空的。" if wanted == STATE_PENDING else "图库里还没有图。"
    return "\n".join([f"共 {len(rows)} 张：", *(_sticker_line(row) for row in rows)])


async def sticker(text: str, *, gate: Gate, open_store: Callable[[], Any], workspace: Path) -> str | None:
    """/表情包 的各个子命令。看谁都能看，动库要有表情包管理这项能力。open_store 开不了库给 None。"""
    match = STICKER_RE.match((text or "").strip())
    if match is None:
        return None
    rest = (match.group(1) or "").strip()
    if not rest or rest in _STICKER_HELP_WORDS:
        return STICKER_HELP
    store = open_store()
    if store is None:
        return "表情包库打不开，去看看 bot 日志。"
    head, _, tail = rest.partition(" ")
    tail = tail.strip()

    if head in ("统计", "状态"):
        counts = store.counts()
        return (
            f"在库 {counts['library']} 张，其中 {counts['usable']} 张可用；"
            f"待审 {counts['pending']}，已弃 {counts['discarded']}，"
            f"等打标 {counts['awaiting_caption']}。"
        )
    if head in ("列表", "待审"):
        return _sticker_listing(store, head, tail)

    if not gate.allows(CAP_CUSTOM_FACE):
        return gate.denial(CAP_CUSTOM_FACE, _STICKER_DENIED)

    if head == "重打标":
        queued = store.reset_captions(only_failed=tail in ("失败", "failed"))
        return f"已把 {queued} 张排进打标队列，后台慢慢跑。"
    if head == "备份":
        from stickers.backup import export_library

        try:
            result = await asyncio.to_thread(export_library, Path(workspace))
        except Exception as exc:
            logger.warning("表情包备份失败", exc_info=True)
            return f"备份失败：{exc}"
        return f"已备份 {result.stickers} 条记录、{result.images} 张图到 {result.path.name}。"

    if not tail:
        return f"这个命令要带名字。{STICKER_HELP}"
    if head == "改名":
        old, _, new = tail.partition(" ")
        row = find_sticker(store, old.strip())
        if row is None:
            return f"没找到：{old}"
        if not new.strip():
            return "要给新名字。"
        return f"已改名为：{store.rename(row.sha256, new.strip())}"
    if head == "标签":
        name, _, raw = tail.partition(" ")
        row = find_sticker(store, name.strip())
        if row is None:
            return f"没找到：{name}"
        tags = [item.strip() for item in re.split(r"[,，、\s]+", raw) if item.strip()]
        if not tags:
            return "要给至少一个标签。"
        store.set_manual_tags(row.sha256, tags, override=True)
        return f"{row.name} 的标签已改为：{'、'.join(tags)}（人工标签覆盖自动标签）"

    row = find_sticker(store, tail)
    if row is None:
        return f"没找到：{tail}"
    if head == "通过":
        from stickers.collect import accept_pending

        if not accept_pending(Path(workspace), store, row.sha256):
            return f"{row.name} 不在待审池里。"
        return f"{row.name} 已入库，打完标就能用。"
    if head == "丢弃":
        from stickers.collect import drop_sticker_file

        drop_sticker_file(Path(workspace), row.rel_path)
        store.discard(row.sha256)
        return f"已丢弃 {row.name}，同一张图不会再被收进来。"
    if head == "删除":
        from stickers.collect import drop_sticker_file

        drop_sticker_file(Path(workspace), row.rel_path)
        store.forget(row.sha256)
        return f"已删除 {row.name}。它再出现在群里还会被重新收。"
    return STICKER_HELP
