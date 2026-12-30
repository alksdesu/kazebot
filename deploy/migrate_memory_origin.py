"""给一个实例加第二个渠道之前跑一次：把还没记来源的记忆标成原来那个平台，并补记每个人的私聊记忆目录。离线、可 dry-run。

加渠道之前实例只跑一个平台，没记来源的记忆全出自它；加了之后就分不清了，所以要趁还分得清的时候标上。
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 会话键摘要必须和运行时算出同一个，所以直接用共享层的模块。
from adapters._shared.active_account import ActiveAccountStore  # noqa: E402
from adapters._shared.conversation_hash import ConversationKeys, current_secret  # noqa: E402
from clonoth_runtime import offline_workspace  # noqa: E402
from engine import memory_subjects  # noqa: E402
from engine.builtin.knowledge_inject import (  # noqa: E402
    MemoryBookUnreadable,
    _invalidate_cache,
    _load_book,
    _memory_write_lock,
    _save_book,
)
from engine.memory_namespace import (  # noqa: E402
    conversation_namespace,
    memory_book_files,
    memory_dir,
    memory_root,
    namespace_dirs,
)
from engine.memory_origin import ORIGIN_FIELD, private_origin  # noqa: E402
from platforms.descriptor import ID_SCOPE_ACCOUNT, STATE_ALIASES, PlatformDescriptor, normalize_name  # noqa: E402
from platforms.ids import split_identity_key  # noqa: E402
from platforms.registry import all_platforms, find_platform, platform_state_path  # noqa: E402

_MANUAL_SOURCE = "manual"


@dataclass
class Report:
    apply: bool
    stamped: dict[str, int] = field(default_factory=dict)
    unreadable: list[str] = field(default_factory=list)
    private: dict[str, str] = field(default_factory=dict)
    unplaced: list[str] = field(default_factory=list)


def _books(workspace: Path) -> list[tuple[str, Path]]:
    """(namespace, 记忆本)。空串是 data/memory 根下没有归属的历史记忆本。"""
    root = memory_root(workspace)
    found = [("", path) for path in (memory_book_files(root) if root.is_dir() else [])]
    for directory in namespace_dirs(workspace):
        found.extend((directory.name, path) for path in memory_book_files(directory))
    return found


def stamp_origin(workspace: Path, platform: PlatformDescriptor, report: Report) -> None:
    """没记来源的自动记忆标成这个平台。管理员在控制台手写的不标：那不是在哪个渠道上聊出来的。"""
    with _memory_write_lock(workspace):
        for namespace, path in _books(workspace):
            try:
                data = _load_book(path)
            except MemoryBookUnreadable as error:
                report.unreadable.append(f"{namespace or '(根目录)'}/{path.name}：{error.reason}")
                continue
            pending = [
                entry for entry in data["entries"]
                if isinstance(entry, dict) and not entry.get(ORIGIN_FIELD)
                and str(entry.get("source") or "").strip() != _MANUAL_SOURCE
            ]
            if not pending:
                continue
            report.stamped[namespace] = report.stamped.get(namespace, 0) + len(pending)
            if report.apply:
                for entry in pending:
                    entry[ORIGIN_FIELD] = platform.id
                _save_book(path, data)
                _invalidate_cache(workspace, memory_book=namespace)


def _real_ids(workspace: Path, platform: PlatformDescriptor) -> dict[str, tuple[str, str]]:
    """别名 → (登记它的机器人账号, 原始 ID)。按账号分 ID 的平台才有账号，其余是空串。"""
    try:
        document = json.loads(platform_state_path(platform, STATE_ALIASES, workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    users = document.get("users") if isinstance(document, dict) else None
    found: dict[str, tuple[str, str]] = {}
    for key, entry in (users.items() if isinstance(users, dict) else ()):
        alias = str(entry.get("alias") or "").strip() if isinstance(entry, dict) else ""
        if alias:
            found[alias] = split_identity_key(platform, str(key))
    return found


def _bot_scopes(workspace: Path, platform: PlatformDescriptor, account: str) -> list[str]:
    """这个人的私聊可能记在哪些机器人账号名下：现在登着的号排最前，老平台还要试没加账号隔离时的写法。"""
    if platform.id_scope == ID_SCOPE_ACCOUNT:
        return [account] if account else []
    store = ActiveAccountStore(platform, workspace)
    scopes = list(dict.fromkeys(scope for scope in (store.load(), *reversed(store.accounts())) if scope))
    return [*scopes, ""] if platform.legacy_conversation_keys else scopes


def backfill_private(workspace: Path, platform: PlatformDescriptor, report: Report) -> None:
    """给建过档、还没记私聊目录的人补上。只认盘上真有记忆的目录；几个账号名下都有时认最近登录的那个号。"""
    channel = private_origin(platform.id)
    # 没有私聊通道的平台谈不上私聊记忆，也不一定声明了摘要密钥。
    if channel == platform.id:
        return
    secret = current_secret(platform, workspace)
    # 密钥要到平台首次启动才定，现在算出来的目录名和它将来用的对不上。
    if not secret.settled:
        return
    keys = ConversationKeys(platform, secret.value)
    real_ids = _real_ids(workspace, platform)
    for alias, entry in memory_subjects.load_roster(workspace).items():
        if alias not in real_ids or memory_subjects.private_namespace_of(entry):
            continue
        account, real = real_ids[alias]
        namespaces = (
            conversation_namespace(keys.stable_key(f"{channel}:{real}", bot_scope=scope))
            for scope in _bot_scopes(workspace, platform, account)
        )
        found = next((name for name in namespaces if memory_book_files(memory_dir(workspace, name))), "")
        if not found:
            report.unplaced.append(alias)
            continue
        report.private[alias] = found
        if report.apply:
            memory_subjects.record_private_namespace(workspace, alias, found)


def run(workspace: Path, platform: PlatformDescriptor, *, apply: bool) -> Report:
    report = Report(apply=apply)
    stamp_origin(workspace, platform, report)
    backfill_private(workspace, platform, report)
    return report


def _print_report(report: Report, platform: PlatformDescriptor) -> None:
    mode = "[APPLY]" if report.apply else "[DRY-RUN]"
    total = sum(report.stamped.values())
    print(f"{mode} 没记来源的记忆标成 {platform.display_name}：{total} 条，分布在 {len(report.stamped)} 个目录")
    for namespace, count in sorted(report.stamped.items()):
        print(f"    {namespace or '(根目录)'}: {count}")
    for problem in report.unreadable:
        print(f"    读不了、没动：{problem}")
    print(f"{mode} 补记私聊记忆目录：{len(report.private)} 人")
    for alias, namespace in sorted(report.private.items()):
        print(f"    {alias} -> {namespace}")
    if report.unplaced:
        print(f"    没找到私聊记忆、没记：{'、'.join(sorted(report.unplaced))}")
    if not report.apply:
        print("这是预演，什么都没改。确认无误后加 --apply。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--workspace", default="", help="实例工作区；不给则按环境变量和当前目录找。")
    parser.add_argument("--platform", required=True, help="这个实例加渠道之前跑的那个平台的 id，比如 qq。")
    parser.add_argument("--apply", action="store_true", help="真正执行；不加则只 dry-run。")
    args = parser.parse_args(argv)
    platform = find_platform(args.platform)
    if platform is None or normalize_name(args.platform) not in {platform.id, *platform.aliases}:
        known = "、".join(sorted(item.id for item in all_platforms()))
        print(f"不认识的平台 {args.platform!r}，认得的有：{known}", file=sys.stderr)
        return 2
    _print_report(run(offline_workspace(args.workspace), platform, apply=args.apply), platform)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
