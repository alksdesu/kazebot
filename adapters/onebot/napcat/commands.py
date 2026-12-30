"""命令目录与本地命令：帮助、模型、绘图、表情、清记忆、死信。"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List
from nonebot.adapters.onebot.v11 import Bot, Event
from engine.memory_namespace import conversation_namespace
from ..config import CLONOTH_WORKSPACE, CUSTOM_FACE_METADATA_PATH, CUSTOM_FACE_NAMES_PATH
from adapters._shared import approval_receipts, capability, identity_binding, management_commands
from adapters._shared.feature_gateway import command_help
from ..send_contract import target_from_idempotency_key
from ..emoji_handler import (
    count_duplicate_face_names,
    duplicated_detail_names,
    format_custom_face_detail_line,
)

from . import common, emotes, identity, media, models, permissions, proactive, routing, state

logger = logging.getLogger("nonebot.plugin.clonoth_agent")


_HELP_RE = common._cmd_re(("帮助", "命令", "命令列表", "菜单", "help", "commands"))


# (能力, 用法, 说明)。能力为空 = 谁都能用。这张表是 /帮助 的唯一数据源，
# 加命令不更新它，用户就永远不知道它存在。
_COMMAND_CATALOG: tuple[management_commands.HelpEntry, ...] = (
    ("", "/生图 <描述>", "直接出图，不走闲聊"),
    ("", "/生图帮助", "绘图的参数与写法"),
    ("", "/画师串列表", "可用画风预设"),
    ("draw_preset", "/切换画师串 <名>", "改所有人的默认画风"),
    *management_commands.HELP_MODEL,
    ("custom_face", "/表情包帮助", "收藏表情的全部命令"),
    management_commands.HELP_CLEAR_MEMORY,
    management_commands.HELP_DREAM,
    ("", identity_binding.COMMAND, identity_binding.HELP),
    ("proactive", "/主动发送帮助", "借 bot 发消息、文件、合并转发"),
    management_commands.HELP_DEAD_LETTER,
    ("approval", *approval_receipts.DECIDE_HELP),
    ("approval", *approval_receipts.REVOKE_HELP),
)


def _help_text(event: Any) -> str:
    """按调用者实际拿得到的能力过滤命令表。"""
    return command_help(management_commands.help_lines(_COMMAND_CATALOG, permissions._gate(event)))


async def _maybe_handle_help_command(*, event: Event, user_text: str) -> str | None:
    """总命令表。不设权限门 —— 列出来的本来就只有你能用的那些。"""
    if not _HELP_RE.match((user_text or "").strip()):
        return None
    return _help_text(event)


async def _maybe_handle_private_only_in_group(*, event: Event, user_text: str) -> str | None:
    """群里命中「只能私聊」的命令时说清楚；没这项能力的人拿到 None，照常走聊天。"""
    return management_commands.dead_letter_private_only(
        user_text, gate=permissions._gate(event), exposes="真实群号和 QQ 号",
    )


_UNNAMED_ALIASES = ("UserUnknown", "Anon")


async def _maybe_handle_identity_binding_command(
    *, event: Event, user_text: str, conversation_key: str = "",
) -> str | None:
    """跨渠道认人，谁都能用。conversation_key 是这次私聊的稳定会话键；群里不给，只回一句去私聊。"""
    # 取别名会给头一回见的人登记一个：不是这条指令就别碰。
    if identity_binding.parse(user_text) is None:
        return None
    alias = identity._event_user_alias(event)
    return await identity_binding.handle(
        state._adapter.client,
        text=user_text,
        # 匿名身份不可核验且按天轮换，认下来等于把一串不相干的人认成同一个。
        alias="" if alias.startswith(_UNNAMED_ALIASES) else alias,
        conversation_key=conversation_key,
        is_private=bool(conversation_key),
    )


def _drawtools_help_text() -> str:
    return (
        "【NovelAI 生图命令】\n"
        "1) /生图 画一个穿着西装的帅哥\n"
        "   直接进入绘图节点并生成图片。\n"
        "2) /生图 初音未来，画风用可爱风\n"
        "   可在需求里指定画风/预设。\n"
        "3) /生图 给我初音未来的NAI提示词，不要画\n"
        "   只输出绘图 tag / prompt，不调用生图。\n"
        "4) /画师串列表\n"
        "   查看可用绘图预设。\n"
        "5) /切换画师串 可爱风\n"
        "   切换默认绘图预设。\n"
        "支持别名：/画图、/绘图、/nai、/draw。"
    )


def _load_drawtools_preset_manager():
    # 按包导入，不往 sys.path 插 drawtools 目录：插了它的 common、cleanup 会盖住 bot 进程里的同名模块。
    from tools.drawtools.preset_manager import PresetNotFoundError, list_presets, switch_preset
    return list_presets, switch_preset, PresetNotFoundError


async def _maybe_handle_drawtools_command(*, event: Event, user_text: str) -> str | None:
    """处理 QQ 侧绘图帮助/预设命令；返回回复文本，None 表示不是命令。

    帮助与列表对所有人开放；切换预设会写全局 settings.yaml 改掉所有人的默认
    生图风格，与 /切换模型 同属全局配置修改，因此限管理员。
    """
    text = (user_text or "").strip()
    if not text:
        return None
    if common._DRAW_HELP_RE.match(text):
        return _drawtools_help_text()
    if common._DRAW_PRESET_LIST_RE.match(text):
        try:
            list_presets, _switch_preset, _preset_not_found = _load_drawtools_preset_manager()
            presets = list_presets()
        except Exception as exc:
            common.logger.warning("list draw presets failed: %s", exc, exc_info=True)
            return f"读取绘图预设失败：{exc}"
        if not presets:
            return "当前没有可用绘图预设。"
        lines = []
        for item in presets:
            mark = "✅ " if item.get("selected") else "   "
            lines.append(f"{mark}{item.get('name') or item.get('id')}（id: {item.get('id')}，model: {item.get('model')}，CFG: {item.get('scale')}，steps: {item.get('steps')}）")
        return "【可用画师串/绘图预设】\n" + "\n".join(lines) + "\n切换：/切换画师串 <名称或id>"
    switch_match = common._DRAW_PRESET_SWITCH_RE.match(text)
    if switch_match:
        if not permissions._can("draw_preset", event):
            return permissions._capability_denial(
                "draw_preset", event, "切换默认画师串会影响所有人，仅限 Clonoth 管理员使用。",
            )
        preset_ref = switch_match.group(1).strip()
        try:
            _list_presets, switch_preset, preset_not_found = _load_drawtools_preset_manager()
        except Exception as exc:
            common.logger.warning("load draw preset manager failed: %s", exc, exc_info=True)
            return f"切换绘图预设失败：{exc}"
        try:
            preset = switch_preset(preset_ref)
        except preset_not_found as exc:
            return f"切换失败：{exc}。可用：" + "、".join(exc.available) + "\n可发送 /画师串列表 查看。"
        except Exception as exc:
            common.logger.warning("switch draw preset failed: %s", exc, exc_info=True)
            return f"切换绘图预设失败：{exc}"
        return f"已切换默认画师串：{preset.get('name') or preset.get('id')}（id: {preset.get('id')}）"
    return None


async def _maybe_handle_model_command(
    *,
    event: Event,
    user_text: str,
) -> str | None:
    """/当前模型 和 /切换模型 <模型名>；None 表示不是本命令。"""
    return await management_commands.model(
        user_text, gate=permissions._gate(event), client=state._adapter.client,
    )


async def _maybe_handle_sticker_command(
    *, event: Event, user_text: str,
) -> str | None:
    """处理表情包库管理命令；返回回复文本，None 表示不是命令。"""
    return await management_commands.sticker(
        user_text, gate=permissions._gate(event),
        open_store=emotes._sticker_store_handle, workspace=Path(CLONOTH_WORKSPACE),
    )


async def _maybe_handle_custom_face_command(
    *,
    bot: Bot,
    event: Event,
    user_text: str,
    conversation_key: str,
    current_attachments: List[Dict[str, Any]],
) -> str | None:
    """处理 QQ 侧收藏表情管理命令；返回回复文本，None 表示不是命令。"""
    text = (user_text or "").strip()
    if not text:
        return None

    allowed = permissions._can("custom_face", event)

    if common._CUSTOM_FACE_HELP_RE.match(text):
        if not allowed:
            return permissions._capability_denial("custom_face", event, "表情包命令仅限 Clonoth 管理员使用。")
        return (
            "【表情包管理命令示例（仅管理员）】\n"
            "1) /同步表情列表\n"
            "   从 NapCat 收藏同步已命名表情到本地文件。\n"
            "2) /表情列表 或 /表情列表 50\n"
            "   查看 AI 当前可用的表情名称。\n"
            "3) /表情详情列表 或 /表情详情列表 50\n"
            "   查看收藏详情（含未命名项）与序号。\n"
            "4) /收藏表情 开心\n"
            "   收藏当前消息/引用/最近的一张图片，并命名为“开心”。\n"
            "5) /命名表情 3 开心\n"
            "   给第 3 个收藏表情命名/改名（也可用 md5/resId/文件名定位）。\n"
            "6) /删除表情 开心\n"
            "   删除名为“开心”的收藏表情。\n"
            "提示：AI 发送表情用 [表情:名称]；未命名表情不会给 AI 使用。"
        )

    # 以下写操作命令仅限管理员：同步 / 收藏 / 命名 / 删除。
    if common._CUSTOM_FACE_SYNC_RE.match(text):
        if not allowed:
            return permissions._capability_denial("custom_face", event, "同步表情列表仅限 Clonoth 管理员使用。")
        try:
            names = await emotes._sync_custom_face_names_file(bot)
        except Exception as exc:
            common.logger.warning("sync custom face names failed: %s", exc, exc_info=True)
            return "同步表情列表失败：当前 OneBot 实现可能不支持 fetch_custom_face_detail。"
        if not names:
            return f"已同步，但没有发现已命名收藏表情。未命名表情不会写入 AI 表情列表文件：{CUSTOM_FACE_NAMES_PATH}"
        duplicates = count_duplicate_face_names(state._adapter.custom_face_metadata)
        total = len(state._adapter.custom_face_metadata)
        dup_note = ""
        if duplicates:
            dup_desc = "、".join(f"{name}(x{count})" for name, count in list(duplicates.items())[:20])
            dup_note = (
                f"\n⚠ 检测到 {len(duplicates)} 组同名表情：{dup_desc}\n"
                "同名表情已全部保留，AI 名称列表仅显示一个基础名；发送时会在同名表情中随机选择一个。"
            )
        return (
            f"已同步 {total} 个已命名收藏表情（AI 可见基础名 {len(names)} 个）。\n"
            f"AI 名称文件：{CUSTOM_FACE_NAMES_PATH}\n"
            f"内部元数据文件：{CUSTOM_FACE_METADATA_PATH}\n"
            "AI 只看到名称文件里的基础名，md5/resId/emojiId 保存在元数据文件里。"
            + dup_note
        )

    list_match = common._CUSTOM_FACE_LIST_RE.match(text)
    if list_match:
        if not allowed:
            return permissions._capability_denial("custom_face", event, "表情列表仅限 Clonoth 管理员使用。")
        limit = int(list_match.group(1) or "30")
        limit = max(1, min(100, limit))
        names = emotes._load_custom_face_names_file()
        if not names:
            return f"AI 表情列表文件为空：{CUSTOM_FACE_NAMES_PATH}\n可发送 /同步表情列表 从 NapCat 写入已命名表情；未命名表情不会写入。"
        shown = names[:limit]
        lines = [f"・{name}" for name in shown]
        more = "" if len(names) <= limit else f"\n……还有 {len(names) - limit} 个，可发送“表情列表 {min(len(names), 100)}”查看更多。"
        return "AI 可用收藏表情：\n" + "\n".join(lines) + more + "\n模型可用格式：[表情:名称]\n（此处不显示定位序号，命名/删除请先发“表情详情列表”）"

    detail_match = common._CUSTOM_FACE_DETAIL_LIST_RE.match(text)
    if detail_match:
        if not allowed:
            return permissions._capability_denial("custom_face", event, "表情详情列表仅限 Clonoth 管理员使用。")
        limit = int(detail_match.group(1) or "50")
        limit = max(1, min(100, limit))
        try:
            items = await state._adapter.emoji.list_custom_face_details(bot, state._adapter.bqbs, count=max(limit, 48))
        except Exception as exc:
            common.logger.warning("list custom face details failed: %s", exc, exc_info=True)
            return "获取收藏表情详情失败：当前 OneBot 实现可能不支持 fetch_custom_face_detail。"
        if not items:
            return "当前没有可识别的收藏表情。"
        shown = items[:limit]
        dups = duplicated_detail_names(items)
        lines = [format_custom_face_detail_line(item, dups) for item in shown]
        more = "" if len(items) <= limit else f"\n……还有 {len(items) - limit} 个，可发送“表情详情列表 {min(len(items), 100)}”查看更多。"
        return "收藏表情详情（含未命名项）：\n" + "\n".join(lines) + more + "\n未命名表情可用：命名表情 <序号> <新名字>；序号会随收藏列表变动，同名项请用括号里的 md5 定位。"

    rename_match = common._CUSTOM_FACE_RENAME_RE.match(text)
    if rename_match:
        if not allowed:
            return permissions._capability_denial("custom_face", event, "命名/重命名表情仅限 Clonoth 管理员使用。")
        target = rename_match.group(1).strip()
        desc = rename_match.group(2).strip()
        if not target or not desc:
            return "请指定要命名的表情和新名字，例如：命名表情 3 开心"
        # 若定位词是纯基础名且存在多个同名，不直接改，列序号让管理员指定具体一个。
        try:
            siblings = await state._adapter.emoji.find_custom_faces_by_base_name(bot, target, state._adapter.bqbs)
        except Exception as exc:
            common.logger.warning("find custom faces (rename) failed: %s", exc, exc_info=True)
            return "命名表情失败：当前 OneBot/NapCat 可能不支持 fetch_custom_face_detail。请确认 NapCat 版本支持该详情接口。"
        if len(siblings) > 1:
            lines = []
            for s in siblings:
                extra = s.get("md5") or s.get("res_id") or s.get("file_name") or ""
                extra_note = f"（md5:{str(extra)[:8]}）" if s.get("md5") else (f"（{extra}）" if extra else "")
                lines.append(f"{s['index']}. {s['base_name']}{extra_note}")
            return (
                f"检测到 {len(siblings)} 个同名表情“{target}”，为避免改错，请指定要命名哪一个：\n"
                + "\n".join(lines)
                + f"\n请改用序号，例如：命名表情 {siblings[0]['index']} {desc}"
                + "\n也可用 md5 或 resId 精确定位。"
            )
        try:
            face = await state._adapter.emoji.resolve_custom_face(bot, target, state._adapter.bqbs)
        except Exception as exc:
            common.logger.warning("resolve custom face (rename) failed: %s", exc, exc_info=True)
            return "命名表情失败：当前 OneBot/NapCat 可能不支持 fetch_custom_face_detail。请确认 NapCat 版本支持该详情接口。"
        if face is not None and not isinstance(face, dict):
            return (
                f"找到了收藏表情：{target}，但当前 OneBot/NapCat 只返回图片 URL，没有 emojiId/resId/md5，无法命名。\n"
                "请确认 NapCat 版本支持 fetch_custom_face_detail；仅旧 fetch_custom_face 返回的 URL 不能用于 set_custom_face_desc。"
            )
        if not isinstance(face, dict):
            return f"没有找到收藏表情：{target}\n可先发送“表情详情列表 50”查看序号，再用“命名表情 <序号> <新名字>”。"
        ok, message = await emotes._set_custom_face_desc(bot, face, desc)
        return message

    delete_match = common._CUSTOM_FACE_DELETE_RE.match(text)
    if delete_match:
        if not allowed:
            return permissions._capability_denial("custom_face", event, "删除表情仅限 Clonoth 管理员使用。")
        name = delete_match.group(1).strip()
        if not name:
            return "请指定要删除的表情名称，例如：删除表情 开心"
        # 若输入是纯基础名（不是序号/md5/resId 这类唯一定位），且存在多个同名，
        # 则不直接删除，改为列出同名项的序号，让管理员明确指定删哪个。
        try:
            siblings = await state._adapter.emoji.find_custom_faces_by_base_name(bot, name, state._adapter.bqbs)
        except Exception as exc:
            common.logger.warning("find custom faces (delete) failed: %s", exc, exc_info=True)
            return "删除表情失败：当前 OneBot/NapCat 可能不支持 fetch_custom_face_detail。请确认 NapCat 版本支持该详情接口。"
        if len(siblings) > 1:
            lines = []
            for s in siblings:
                extra = s.get("md5") or s.get("res_id") or s.get("file_name") or ""
                extra_note = f"（md5:{str(extra)[:8]}）" if s.get("md5") else (f"（{extra}）" if extra else "")
                lines.append(f"{s['index']}. {s['base_name']}{extra_note}")
            return (
                f"检测到 {len(siblings)} 个同名表情“{name}”，为避免误删，请指定要删除哪一个：\n"
                + "\n".join(lines)
                + "\n请改用序号删除，例如：删除表情 " + str(siblings[0]["index"])
                + "\n也可用 md5 或 resId 精确删除。"
            )
        try:
            face = await state._adapter.emoji.resolve_custom_face(bot, name, state._adapter.bqbs)
        except Exception as exc:
            common.logger.warning("resolve custom face (delete) failed: %s", exc, exc_info=True)
            return "删除表情失败：当前 OneBot/NapCat 可能不支持 fetch_custom_face_detail。请确认 NapCat 版本支持该详情接口。"
        if face is not None and not isinstance(face, dict):
            return (
                f"找到了收藏表情：{name}，但当前 OneBot/NapCat 只返回图片 URL，没有 resId，无法删除。\n"
                "请确认 NapCat 版本支持 fetch_custom_face_detail；仅旧 fetch_custom_face 返回的 URL 不能用于 delete_custom_face。"
            )
        if not isinstance(face, dict):
            return f"没有找到收藏表情：{name}"
        res_id = face.get("resId") or face.get("res_id") or face.get("id")
        if not res_id:
            return f"找到了表情 {name}，但没有 resId，无法删除。"
        try:
            await bot.call_api("delete_custom_face", res_id=str(res_id))
            state._adapter.emoji.invalidate_custom_face_cache(bot)
            try:
                await emotes._sync_custom_face_names_file(bot)
            except Exception:
                common.logger.warning("sync custom face names after delete failed", exc_info=True)
            return f"已删除收藏表情：{name}"
        except Exception as exc:
            common.logger.warning("delete_custom_face failed: %s", exc, exc_info=True)
            return "删除收藏表情失败：当前 OneBot 实现可能不支持 delete_custom_face，或 resId 已失效。"

    add_match = common._CUSTOM_FACE_ADD_RE.match(text)
    if add_match:
        if not allowed:
            return permissions._capability_denial("custom_face", event, "收藏表情仅限 Clonoth 管理员使用。")
        alias = add_match.group(1).strip()
        if not alias:
            return "请给表情起一个名字，例如：收藏表情 开心"
        attachments, errors = await media._custom_face_command_attachments(
            bot=bot,
            event=event,
            conversation_key=conversation_key,
            current_attachments=current_attachments,
        )
        if not attachments:
            suffix = "\n" + "\n".join(dict.fromkeys(errors)) if errors else ""
            return "没有找到可收藏的图片。请在同一条消息里带图，或引用/紧接着回复一张图片：收藏表情 名称" + suffix
        return await emotes._add_custom_face_from_attachment(bot, alias, attachments[0])

    return None


_CLEAR_GROUP_MEMORY_RE = management_commands.CLEAR_GROUP_MEMORY_RE


def _conversation_memory_namespace_for_group(group_id: int) -> str:
    """计算 QQ 群对应的 memory namespace 目录名。

    落盘用的是稳定哈希 key 的摘要，不是真实群号的摘要：engine 侧收到的
    conversation_key 已经被 _stable_conversation_key 换成 qq_group:<digest>，
    knowledge_inject 再对它做一次 SHA256。少算这一层就会去删一个从不存在的目录。
    这里用 _scoped_stable_key 而非 _stable_conversation_key，后者会顺带
    给群分配匿名别名。
    """
    return conversation_namespace(routing._scoped_stable_key(f"qq_group:{int(group_id)}"))


def _clear_group_memory_namespace(group_id: int) -> tuple[bool, int]:
    """删除指定群的记忆目录及其命中记录。返回 (是否存在过目录, 删除的记忆本数)。"""
    return management_commands.clear_memory_namespace(
        Path(CLONOTH_WORKSPACE), _conversation_memory_namespace_for_group(group_id),
    )


async def _clearable_group_targets(bot: Bot) -> list[models.ProactiveTarget]:
    """列出管理员可清理记忆的群（复用主动群目标候选逻辑）。"""
    return await proactive._group_target_candidates(bot)


async def _clear_group_memory_list_text(bot: Bot) -> str:
    """生成私聊场景下"可清理群记忆"的群名列表提示。"""
    groups = await _clearable_group_targets(bot)
    return management_commands.clearable_groups_text(
        [identity._sanitize_name(t.label, max_len=30) for t in groups if t.label],
        empty="（无；需配置 CLONOTH_ALLOWED_GROUPS 或 get_group_list 可用）",
        tip="群名可用 get_group_list 中的群名或配置别名；也可用 /清除群记忆 群号",
    )


async def _maybe_handle_clear_group_memory_command(
    *,
    bot: Bot,
    event: Event,
    user_text: str,
) -> str | None:
    """处理 /清除群记忆 命令。

    - 群聊中无参数：清空当前群记忆。
    - 私聊中无参数：返回可清理群列表 + 用法。
    - 任意场景带参数（群名/群号）：解析目标群并清空其记忆。
    没有这项能力的人一律拒绝，且不暴露命令能力细节。
    """
    target_ref = management_commands.clear_group_memory_target(user_text)
    if target_ref is None:
        return None
    if not permissions._can("clear_memory", event):
        return permissions._capability_denial("clear_memory", event, management_commands.UNAVAILABLE)
    requester = permissions._requester(event)

    # 无参数：群聊直接清当前群；私聊给出可清理列表。
    if not target_ref:
        group_id = permissions._as_qq_id(getattr(event, "group_id", None))
        if group_id is not None:
            return management_commands.current_group_cleared(*_clear_group_memory_namespace(group_id))
        scope_denied = capability.scope_deny_reason("clear_memory", requester, None)
        if scope_denied:
            # 私聊里没有「本群」，群主的作用域为空；这份清单也不该给他看。
            return scope_denied
        return await _clear_group_memory_list_text(bot)

    # 带参数：解析目标群（复用主动发送的目标解析，支持群名/别名/显式群号）。
    target, error = await proactive._resolve_proactive_target(
        bot, requester, "group", target_ref, capability_key="clear_memory",
    )
    if target is None:
        # 附带可清理群列表，方便管理员纠正群名。名单之外的人拿不到这份清单。
        if not capability.may_see_target_roster(requester):
            return error or "目标群解析失败。"
        list_hint = await _clear_group_memory_list_text(bot)
        return (error or "目标群解析失败。") + "\n\n" + list_hint
    scope_denied = proactive._target_scope_denied("clear_memory", requester, target)
    if scope_denied:
        return scope_denied
    return management_commands.named_group_cleared(
        identity._sanitize_name(target.label, max_len=40), *_clear_group_memory_namespace(int(target.target_id)),
    )


_DREAM_RE = management_commands.DREAM_RE


async def _maybe_handle_dream_command(
    *,
    event: Event,
    user_text: str,
    conversation_key: str,
) -> str | None:
    """处理 /整理记忆：手动跑一次记忆整理，摘要由引擎跑完后推回本会话。"""
    return await management_commands.dream(
        user_text, gate=permissions._gate(event), client=state._adapter.client, conversation_key=conversation_key,
    )


_DEAD_LETTER_RE = management_commands.DEAD_LETTER_RE


def _dead_letter_target_label(key: str) -> str:
    """把幂等 key 还原成人类可读的目标标签，不查 bot API（NapCat 断线也要能打印）。"""
    target = target_from_idempotency_key(key)
    if target.startswith("group:"):
        return f"群{target.split(':', 1)[1]}"
    if target.startswith("private:"):
        return f"私聊{target.split(':', 1)[1]}"
    return "未知目标"


async def _maybe_handle_dead_letter_command(*, event: Event, user_text: str) -> str | None:
    """处理 /发送死信。只挂在私聊入口：清单里带真实群号，群里打出来等于把别的群号广播给群成员。"""
    return await management_commands.dead_letter(
        user_text, gate=permissions._gate(event),
        store=state._adapter.outbound_idempotency, label_of=_dead_letter_target_label,
    )
