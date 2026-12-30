"""两个「配了但从来不跑」的维护任务。

signals.jsonl 的轮转和整个 data_cleanup 都只挂在 systemd timer 上，Windows 部署上
一次都没执行过 —— 日志无界增长，所有标称的保留策略全都没生效，而外部看不出区别。
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config_layout
import engine.data_cleanup as cleanup
import engine.signals.bridge as bridge
from engine.eventlog_rotation import SIGNALS_BACKUPS, SIGNALS_MAX_BYTES
from engine.signals.bus import SignalBus
from engine.signals.types import Signal
from platforms.maintenance import SCOPE_HOST, SCOPE_WORKSPACE


class TestSignalsRotation:
    @pytest.fixture(autouse=True)
    def _reset_bridge(self, monkeypatch: pytest.MonkeyPatch):
        # 前面的测试还排着的信号写完时也会给轮转计数加一
        assert bridge.flush_signal_writes()
        monkeypatch.setattr(bridge, "_bridge_installed", False)
        monkeypatch.setattr(bridge, "_SIGNALS_LOG", None)
        monkeypatch.setattr(bridge, "_writes_since_rotate_check", 0)
        monkeypatch.setattr(bridge, "_bridge_patterns", None)
        monkeypatch.setattr(bridge, "_bridge_exclude_patterns", None)

    def _install(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, max_bytes: int, every: int = 1):
        monkeypatch.setattr(bridge, "SIGNALS_MAX_BYTES", max_bytes)
        monkeypatch.setattr(bridge, "SIGNALS_BACKUPS", 2)
        monkeypatch.setattr(bridge, "_ROTATE_CHECK_EVERY", every)
        bus = SignalBus()
        bridge.install_event_bridge(bus, log_dir=tmp_path)
        return bus

    def test_the_active_log_rotates_once_it_is_too_big(self, tmp_path: Path, monkeypatch) -> None:
        bus = self._install(tmp_path, monkeypatch, max_bytes=200)

        for i in range(40):
            bus.emit(Signal(name="test.event", payload={"i": i, "pad": "x" * 40}))
        assert bridge.flush_signal_writes()

        assert (tmp_path / "signals.jsonl.1").exists()
        # 轮转把 active 改名走了，下一条信号会重建它 —— 关键是它不再背着全部历史。
        bus.emit(Signal(name="test.event", payload={"i": "after"}))
        assert bridge.flush_signal_writes()
        assert (tmp_path / "signals.jsonl").stat().st_size < 200

    def test_rotated_content_is_not_lost(self, tmp_path: Path, monkeypatch) -> None:
        bus = self._install(tmp_path, monkeypatch, max_bytes=200)

        for i in range(40):
            bus.emit(Signal(name="test.event", payload={"i": i, "pad": "x" * 40}))
        assert bridge.flush_signal_writes()

        rotated = (tmp_path / "signals.jsonl.1").read_text(encoding="utf-8")
        assert "test.event" in rotated

    def test_no_rotation_below_the_threshold(self, tmp_path: Path, monkeypatch) -> None:
        bus = self._install(tmp_path, monkeypatch, max_bytes=10 * 1024 * 1024)

        bus.emit(Signal(name="test.event", payload={"i": 1}))
        assert bridge.flush_signal_writes()

        assert not (tmp_path / "signals.jsonl.1").exists()

    def test_backups_are_capped(self, tmp_path: Path, monkeypatch) -> None:
        bus = self._install(tmp_path, monkeypatch, max_bytes=150)

        for i in range(200):
            bus.emit(Signal(name="test.event", payload={"i": i, "pad": "x" * 40}))
        assert bridge.flush_signal_writes()

        assert not (tmp_path / "signals.jsonl.3").exists()

    def test_a_size_check_does_not_run_on_every_write(self, tmp_path: Path, monkeypatch) -> None:
        """signals 是高频写入路径，每条都 stat 一次不值。"""
        checks: list[int] = []
        monkeypatch.setattr(bridge, "SIGNALS_MAX_BYTES", 1)
        monkeypatch.setattr(bridge, "SIGNALS_BACKUPS", 2)
        monkeypatch.setattr(bridge, "_ROTATE_CHECK_EVERY", 10)
        monkeypatch.setattr(bridge, "rotate_event_log", lambda *a, **k: checks.append(1))
        bus = SignalBus()
        bridge.install_event_bridge(bus, log_dir=tmp_path)
        assert bridge.flush_signal_writes()
        checks.clear()

        for i in range(9):
            bus.emit(Signal(name="test.event", payload={"i": i}))
        assert bridge.flush_signal_writes()

        assert checks == []
        bus.emit(Signal(name="test.event", payload={"i": 9}))
        assert bridge.flush_signal_writes()
        assert len(checks) == 1

    def test_install_checks_the_size_left_by_the_previous_process(self, tmp_path: Path, monkeypatch) -> None:
        # 重启前积累的体积不该等到再写 512 条才被发现。
        (tmp_path / "signals.jsonl").write_text("x" * 500, encoding="utf-8")

        self._install(tmp_path, monkeypatch, max_bytes=200, every=10_000)
        assert bridge.flush_signal_writes()

        assert (tmp_path / "signals.jsonl.1").exists()

    def test_a_rotation_failure_is_visible_and_not_fatal(self, tmp_path: Path, monkeypatch, caplog) -> None:
        """信号写入的外层 except 只 log.debug，轮转一直失败会完全无声。

        文件会持续变大，而唯一的线索藏在默认不输出的日志级别里。
        """
        def _boom(*args: Any, **kwargs: Any):
            raise OSError("locked")

        monkeypatch.setattr(bridge, "SIGNALS_MAX_BYTES", 1)
        monkeypatch.setattr(bridge, "SIGNALS_BACKUPS", 2)
        monkeypatch.setattr(bridge, "_ROTATE_CHECK_EVERY", 1)
        monkeypatch.setattr(bridge, "rotate_event_log", _boom)
        bus = SignalBus()
        bridge.install_event_bridge(bus, log_dir=tmp_path)

        with caplog.at_level(logging.WARNING):
            bus.emit(Signal(name="test.event", payload={"i": 1}))
            bus.emit(Signal(name="test.event", payload={"i": 2}))
            assert bridge.flush_signal_writes()

        assert any("rotation failed" in r.getMessage() for r in caplog.records)
        # 两条都要落盘：轮转坏了不等于信号丢了。
        assert (tmp_path / "signals.jsonl").read_text(encoding="utf-8").count("test.event") == 2

    def test_both_rotation_paths_share_one_threshold(self) -> None:
        """离线脚本和在线 bridge 取不同阈值就会互相踩掉备份编号。"""
        assert bridge.SIGNALS_MAX_BYTES == SIGNALS_MAX_BYTES
        assert bridge.SIGNALS_BACKUPS == SIGNALS_BACKUPS

    def test_the_offline_script_uses_the_locked_implementation(self) -> None:
        # 原来那份是裸 rename：没有锁、没有事务，和在线轮转并发时会丢备份。
        import ast

        tree = ast.parse((_ROOT / "engine/data_cleanup.py").read_text(encoding="utf-8"))
        fn = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "rotate_signals"
        )
        body = ast.unparse(fn)

        assert "rotate_event_log" in body
        assert ".rename(" not in body


class TestDryRun:
    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.setattr(cleanup, "DATA_DIR", tmp_path / "data")
        monkeypatch.setattr(cleanup, "DRY_RUN", False)

    def test_a_dry_run_reports_instead_of_deleting(self, tmp_path: Path, monkeypatch, caplog) -> None:
        target = tmp_path / "data" / "artifacts" / "old.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
        import os as _os
        _os.utime(target, (0, 0))

        monkeypatch.setattr(cleanup, "DRY_RUN", True)
        with caplog.at_level(logging.INFO):
            cleanup.purge_dir(target.parent, 3600, "artifacts")

        assert target.exists()
        assert any("would delete file" in r.getMessage() for r in caplog.records)

    def test_without_dry_run_it_really_deletes(self, tmp_path: Path) -> None:
        target = tmp_path / "data" / "artifacts" / "old.txt"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")
        import os as _os
        _os.utime(target, (0, 0))

        cleanup.purge_dir(target.parent, 3600, "artifacts")

        assert not target.exists()

    def _book(self, tmp_path: Path, entries: list[dict[str, Any]]) -> Path:
        book = tmp_path / "data" / "memory" / "conv_abc" / "profile.yaml"
        book.parent.mkdir(parents=True, exist_ok=True)
        book.write_text(
            yaml.safe_dump({"book": "profile", "entries": entries}, allow_unicode=True), encoding="utf-8",
        )
        return book

    def _old(self) -> str:
        return datetime.now(timezone.utc).replace(year=2020).isoformat()

    def _fresh(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def test_a_dry_run_keeps_an_expired_entry_in_a_surviving_book(self, tmp_path: Path, monkeypatch) -> None:
        """部分过期走的是「重写整本」，和「删空本」是两条不同的写路径。

        记忆是最不该被静默删掉的东西，两条路径都得受 dry-run 管。
        """
        book = self._book(tmp_path, [
            {"id": "m1", "content": "旧的", "source": "auto", "updated_at": self._old()},
            {"id": "m2", "content": "留下", "source": "auto", "updated_at": self._fresh()},
        ])

        monkeypatch.setattr(cleanup, "DRY_RUN", True)
        cleanup.purge_expired_memory_entries()

        assert [e["id"] for e in yaml.safe_load(book.read_text(encoding="utf-8"))["entries"]] == ["m1", "m2"]

    def test_a_real_run_rewrites_a_surviving_book(self, tmp_path: Path) -> None:
        book = self._book(tmp_path, [
            {"id": "m1", "content": "旧的", "source": "auto", "updated_at": self._old()},
            {"id": "m2", "content": "留下", "source": "auto", "updated_at": self._fresh()},
        ])

        cleanup.purge_expired_memory_entries()

        assert [e["id"] for e in yaml.safe_load(book.read_text(encoding="utf-8"))["entries"]] == ["m2"]

    def test_a_dry_run_keeps_a_book_that_would_be_emptied(self, tmp_path: Path, monkeypatch) -> None:
        book = self._book(tmp_path, [
            {"id": "m1", "content": "旧的", "source": "auto", "updated_at": self._old()},
        ])

        monkeypatch.setattr(cleanup, "DRY_RUN", True)
        cleanup.purge_expired_memory_entries()

        assert book.exists()

    def test_a_real_run_removes_an_emptied_book(self, tmp_path: Path) -> None:
        book = self._book(tmp_path, [
            {"id": "m1", "content": "旧的", "source": "auto", "updated_at": self._old()},
        ])

        cleanup.purge_expired_memory_entries()

        assert not book.exists()

    def test_the_flag_comes_from_the_command_line(self) -> None:
        import ast

        tree = ast.parse((_ROOT / "engine/data_cleanup.py").read_text(encoding="utf-8"))
        main = next(
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "main"
        )

        assert cleanup._parse_args(["--dry-run"]).dry_run is True
        assert cleanup._parse_args([]).dry_run is False
        # 解析出来没接到闸门上，演练模式照删不误。
        assert "DRY_RUN = args.dry_run" in ast.unparse(main)

    def test_every_destructive_call_goes_through_a_helper(self) -> None:
        """漏一处就是 dry-run 下仍然真删，而日志看着像什么都没干。"""
        import ast

        source = (_ROOT / "engine/data_cleanup.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        allowed = {"_unlink", "_rmdir", "_write_text"}
        offenders: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name in allowed:
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
                    continue
                if call.func.attr in ("unlink", "rmdir"):
                    offenders.append(f"{node.name}: {ast.unparse(call)}")

        assert offenders == [], f"这些删除没走 dry-run 闸门: {offenders}"

    def test_platform_maintenance_hooks_destroy_only_through_the_context(self) -> None:
        """钩子模块自己动手删，dry-run 就静默失效 —— 闸门在核心，钩子却在墙外。"""
        import ast
        import importlib.util

        from platforms.descriptor import HOOK_MAINTENANCE
        from platforms.registry import all_platforms

        destructive = {
            "unlink", "rmdir", "rmtree", "remove", "removedirs", "write_text", "write_bytes",
        }
        offenders: list[str] = []
        for platform in all_platforms():
            module_path = platform.hooks.get(HOOK_MAINTENANCE)
            if not module_path:
                continue
            origin = importlib.util.find_spec(module_path).origin
            assert origin, f"{platform.id} 的 {HOOK_MAINTENANCE} 钩子找不到源码: {module_path}"
            tree = ast.parse(Path(origin).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.FunctionDef):
                    continue
                for call in ast.walk(node):
                    if not isinstance(call, ast.Call):
                        continue
                    func = call.func
                    name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                    if name in destructive:
                        offenders.append(f"{module_path}.{node.name}: {ast.unparse(call)}")

        assert offenders == [], f"这些删除没走 context: {offenders}"


_MAINTENANCE_ENTRY = "(run_platform_maintenance, dict(scopes=CLEANUP_SCOPES[scope]))"


def _main_task_entries() -> list[str]:
    """main() 任务表里每一项的源码写法，按登记顺序。"""
    import ast

    tree = ast.parse((_ROOT / "engine/data_cleanup.py").read_text(encoding="utf-8"))
    main = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "main"
    )
    assign = next(
        node for node in ast.walk(main)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "tasks" for target in node.targets)
    )
    return [ast.unparse(element) for element in assign.value.elts]


def _platform(platform_id: str) -> Any:
    from platforms.descriptor import CHANNEL_GROUP, ChannelDescriptor, PlatformDescriptor

    return PlatformDescriptor(
        id=platform_id, display_name=platform_id, short_name=platform_id.upper(),
        channels=(ChannelDescriptor(f"{platform_id}_group", CHANNEL_GROUP),),
    )


def _wire_platforms(monkeypatch: pytest.MonkeyPatch, hooks: dict[str, Any], *running_ids: str) -> None:
    """把注册表换成给定的几个假平台；值是异常就当钩子查找时抛出来。

    running_ids 是本实例在跑的那几个，默认只跑第一个；一个平台都不给就是「有平台但没有维护钩子」。
    """
    from platforms.registry import MissingPlatformHook

    hooks = hooks or {"nohook": MissingPlatformHook("no hook")}
    platforms = {platform_id: _platform(platform_id) for platform_id in hooks}
    running = tuple(platforms[platform_id] for platform_id in running_ids or (next(iter(platforms)),))

    def lookup(platform: Any, name: str) -> Any:
        found = hooks[platform.id]
        if isinstance(found, BaseException):
            raise found
        return found

    monkeypatch.setattr(cleanup, "running_platforms", lambda: running)
    monkeypatch.setattr(cleanup, "platform_hook", lookup)


def _hook(*tasks: Any) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(maintenance_tasks=lambda: tasks)


def _task(name: str, calls: list[str], *, boom: BaseException | None = None, scope: str = SCOPE_WORKSPACE):
    from platforms.maintenance import MaintenanceTask

    def run(_context: Any) -> None:
        calls.append(name)
        if boom is not None:
            raise boom

    return MaintenanceTask(name, run, scope=scope)


class TestPlatformMaintenance:
    """平台自己的缓存清理：核心只调本实例在跑的渠道的钩子，别的平台的客户端不在这台实例底下。"""

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        monkeypatch.setattr(cleanup, "DATA_DIR", tmp_path / "data")
        monkeypatch.setattr(cleanup, "DRY_RUN", False)

    def test_only_the_platform_this_instance_runs_is_cleaned(self, monkeypatch, caplog) -> None:
        # 清别的平台的缓存目录，清的是同机另一个实例的东西。
        calls: list[str] = []
        _wire_platforms(monkeypatch, {
            "qq": _hook(_task("qq_cache", calls)),
            "elsewhere": _hook(_task("other_cache", calls)),
        }, "elsewhere")

        with caplog.at_level(logging.ERROR):
            cleanup.run_platform_maintenance()

        assert calls == ["other_cache"]
        assert caplog.records == []

    def test_every_channel_this_instance_runs_is_cleaned(self, monkeypatch, caplog) -> None:
        calls: list[str] = []
        _wire_platforms(monkeypatch, {
            "qq": _hook(_task("qq_cache", calls)),
            "elsewhere": _hook(_task("other_cache", calls)),
            "idle": _hook(_task("idle_cache", calls)),
        }, "elsewhere", "qq")

        with caplog.at_level(logging.ERROR):
            cleanup.run_platform_maintenance()

        assert calls == ["other_cache", "qq_cache"]
        assert caplog.records == []

    def test_one_channel_without_a_usable_hook_does_not_stop_the_next(self, monkeypatch, caplog) -> None:
        calls: list[str] = []
        _wire_platforms(monkeypatch, {
            "broken": RuntimeError("hook import failed"),
            "qq": _hook(_task("qq_cache", calls)),
        }, "broken", "qq")

        with caplog.at_level(logging.ERROR):
            cleanup.run_platform_maintenance()

        assert calls == ["qq_cache"]
        assert "[broken] maintenance hook unavailable" in caplog.text

    def test_the_declared_platform_decides_which_hook_runs(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """走真注册表挑平台：环境变量说跑哪几个，就只跑它们的维护钩子，没写就是 QQ。"""
        from platforms.registry import PLATFORM_ENV, register_platform, unregister_platform

        calls: list[str] = []
        elsewhere = _platform("elsewhere")
        register_platform(elsewhere)
        monkeypatch.setattr(
            cleanup, "platform_hook",
            lambda platform, name: _hook(_task(f"{platform.id}_cache", calls)),
        )
        try:
            monkeypatch.setenv(PLATFORM_ENV, "elsewhere")
            cleanup.run_platform_maintenance()
            monkeypatch.delenv(PLATFORM_ENV)
            cleanup.run_platform_maintenance()
            monkeypatch.setenv(PLATFORM_ENV, "qq,elsewhere")
            cleanup.run_platform_maintenance()
        finally:
            unregister_platform(elsewhere.id)

        assert calls == ["elsewhere_cache", "qq_cache", "qq_cache", "elsewhere_cache"]

    def test_a_platform_without_the_hook_is_skipped_quietly(self, monkeypatch, caplog) -> None:
        from platforms.registry import MissingPlatformHook

        _wire_platforms(monkeypatch, {"silent": MissingPlatformHook("no hook")})

        with caplog.at_level(logging.ERROR):
            cleanup.run_platform_maintenance()

        assert caplog.records == []

    def test_a_hook_module_that_breaks_on_import_is_reported_and_not_fatal(self, monkeypatch, caplog) -> None:
        """钩子模块自己抛的 KeyError 也是 LookupError，被当成「没声明」就永远查不出来。"""
        _wire_platforms(monkeypatch, {"broken": KeyError("napcat config")})

        with caplog.at_level(logging.ERROR):
            cleanup.run_platform_maintenance()

        assert any("[broken] maintenance hook unavailable" in r.getMessage() for r in caplog.records)

    def test_a_failing_task_does_not_stop_the_next_one(self, monkeypatch, caplog) -> None:
        calls: list[str] = []
        _wire_platforms(monkeypatch, {
            "qq": _hook(
                _task("first", calls, boom=RuntimeError("disk gone")),
                _task("second", calls),
            ),
        })

        with caplog.at_level(logging.ERROR):
            cleanup.run_platform_maintenance()

        assert calls == ["first", "second"]
        assert any("[qq.first] disk gone" in r.getMessage() for r in caplog.records)

    def test_the_context_points_at_the_configured_data_dir(self, tmp_path: Path, monkeypatch) -> None:
        from platforms.maintenance import MaintenanceTask

        seen: list[Any] = []
        _wire_platforms(monkeypatch, {"qq": _hook(MaintenanceTask("cache", seen.append))})

        cleanup.run_platform_maintenance()

        assert seen[0].data_dir == tmp_path / "data"
        assert seen[0].workspace_root == tmp_path

    def test_the_context_deletes_for_real_outside_a_dry_run(self, tmp_path: Path, monkeypatch) -> None:
        from platforms.maintenance import MaintenanceTask

        victim = tmp_path / "data" / "cache" / "idx.json"
        victim.parent.mkdir(parents=True, exist_ok=True)
        victim.write_text("x", encoding="utf-8")
        _wire_platforms(monkeypatch, {
            "qq": _hook(MaintenanceTask("cache", lambda context: context.remove_file(victim))),
        })

        cleanup.run_platform_maintenance()

        assert not victim.exists()

    def test_a_dry_run_reaches_the_platform_hooks(self, tmp_path: Path, monkeypatch, caplog) -> None:
        """平台把删除交给上下文，演练模式才拦得住；自己 unlink 就拦不住了。"""
        from platforms.maintenance import MaintenanceTask

        victim = tmp_path / "data" / "cache" / "idx.json"
        victim.parent.mkdir(parents=True, exist_ok=True)
        victim.write_text("x", encoding="utf-8")
        empty = tmp_path / "data" / "cache" / "gone"
        empty.mkdir()
        monkeypatch.setattr(cleanup, "DRY_RUN", True)

        def run(context: Any) -> None:
            assert context.dry_run is True
            context.remove_file(victim)
            context.remove_empty_dir(empty)

        _wire_platforms(monkeypatch, {"qq": _hook(MaintenanceTask("cache", run))})

        with caplog.at_level(logging.INFO):
            cleanup.run_platform_maintenance()

        assert victim.exists() and empty.exists()
        messages = [r.getMessage() for r in caplog.records]
        assert any("would delete file" in m for m in messages)
        assert any("would remove empty dir" in m for m in messages)

    def test_the_context_dry_run_flag_follows_the_module(self, tmp_path: Path, monkeypatch) -> None:
        context = cleanup._CleanupContext(workspace_root=tmp_path, data_dir=tmp_path / "data")

        assert context.dry_run is False
        monkeypatch.setattr(cleanup, "DRY_RUN", True)
        assert context.dry_run is True

    def test_the_context_purge_dir_is_the_shared_implementation(self, tmp_path: Path, monkeypatch) -> None:
        seen: list[Any] = []
        monkeypatch.setattr(cleanup, "purge_dir", lambda *args, **kwargs: seen.append((args, kwargs)))
        context = cleanup._CleanupContext(workspace_root=tmp_path, data_dir=tmp_path / "data")

        context.purge_dir(tmp_path / "x", 60.0, "x", recursive=True)

        assert seen == [((tmp_path / "x", 60.0, "x"), {"recursive": True})]

    def test_the_real_qq_hook_is_reachable_from_the_registry(self) -> None:
        # 注册表认不出钩子，这条清理就永远不跑，而日志里一句话都不会有。
        from adapters.onebot import maintenance
        from platforms.builtin import QQ_NAPCAT
        from platforms.descriptor import HOOK_MAINTENANCE
        from platforms.registry import platform_hook

        assert platform_hook(QQ_NAPCAT, HOOK_MAINTENANCE) is maintenance

    def test_it_is_wired_into_the_task_list(self) -> None:
        assert _MAINTENANCE_ENTRY in _main_task_entries()

    def test_the_qq_specific_entries_are_gone_from_the_core(self) -> None:
        """平台专属的清理留在核心里，就是下一个平台接进来时再抄一遍。"""
        entries = "\n".join(_main_task_entries())

        assert "purge_qq_internal_cache" not in entries
        # data/cache 现在只有 QQ 的引用附件索引在写，按目录整扫是核心替平台猜位置。
        assert "DATA_DIR / 'cache'" not in entries

    def test_it_runs_where_the_qq_cleanup_used_to(self) -> None:
        entries = _main_task_entries()
        attachments = next(i for i, entry in enumerate(entries) if "attachments" in entry)
        memory = next(i for i, entry in enumerate(entries) if "purge_expired_memory_entries" in entry)

        assert attachments < entries.index(_MAINTENANCE_ENTRY) < memory

    def test_every_scope_runs_by_default(self, monkeypatch, caplog) -> None:
        calls: list[str] = []
        _wire_platforms(monkeypatch, {
            "qq": _hook(
                _task("onebot_cache", calls),
                _task("qq_cache", calls, scope=SCOPE_HOST),
            ),
        })

        with caplog.at_level(logging.INFO):
            cleanup.run_platform_maintenance()

        assert calls == ["onebot_cache", "qq_cache"]
        assert not any("skipped" in r.getMessage() for r in caplog.records)

    def test_a_workspace_run_leaves_the_host_task_alone(self, monkeypatch, caplog) -> None:
        """宿主级的缓存归 root，实例的清理删不动；照跑只会每小时刷一条权限错误。"""
        calls: list[str] = []
        _wire_platforms(monkeypatch, {
            "qq": _hook(
                _task("onebot_cache", calls),
                _task("qq_cache", calls, scope=SCOPE_HOST),
            ),
        })

        with caplog.at_level(logging.INFO):
            cleanup.run_platform_maintenance(scopes=cleanup.CLEANUP_SCOPES["workspace"])

        assert calls == ["onebot_cache"]
        assert any(
            "[qq.qq_cache] skipped: host task, left to the host cleanup" == r.getMessage()
            for r in caplog.records
        )

    def test_the_real_qq_hook_puts_the_container_cache_out_of_workspace_reach(self) -> None:
        # 真钩子的 scope 标错，上面那些围栏就全落在假平台上。
        from adapters.onebot import maintenance

        scopes = {task.name: task.scope for task in maintenance.maintenance_tasks()}

        assert scopes == {"onebot_cache": SCOPE_WORKSPACE, "qq_cache": SCOPE_HOST}


class TestCleanupScopeSelection:
    """一台机器上跑着几个实例，宿主级的那份只该由宿主清理跑一次。"""

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        data = tmp_path / "data"
        monkeypatch.setattr(cleanup, "DATA_DIR", data)
        # 这几个是导入时按仓库根算死的，不改就会去轮转真的 data/events.jsonl。
        monkeypatch.setattr(cleanup, "EVENTS_FILE", data / "events.jsonl")
        monkeypatch.setattr(cleanup, "SIGNALS_FILE", data / "signals.jsonl")
        monkeypatch.setattr(cleanup, "_log_init", lambda: None)
        monkeypatch.setattr(cleanup, "DRY_RUN", False)
        monkeypatch.delenv(cleanup.CLEANUP_SCOPE_ENV, raising=False)

    def test_no_flag_and_no_env_means_everything(self) -> None:
        assert cleanup._resolve_scope(None) == "all"

    def test_the_flag_picks_the_scope(self) -> None:
        assert cleanup._resolve_scope("workspace") == "workspace"

    def test_the_env_picks_the_scope_when_no_flag_is_given(self, monkeypatch) -> None:
        # 单元文件给的是 Environment=，engine 定时拉起的那次没有命令行。
        monkeypatch.setenv(cleanup.CLEANUP_SCOPE_ENV, "workspace")

        assert cleanup._resolve_scope(None) == "workspace"

    def test_the_flag_wins_over_the_env(self, monkeypatch) -> None:
        monkeypatch.setenv(cleanup.CLEANUP_SCOPE_ENV, "workspace")

        assert cleanup._resolve_scope("all") == "all"

    def test_a_blank_env_is_the_same_as_unset(self, monkeypatch) -> None:
        monkeypatch.setenv(cleanup.CLEANUP_SCOPE_ENV, "   ")

        assert cleanup._resolve_scope(None) == "all"

    def test_a_misspelt_env_falls_back_to_everything_and_says_so(self, monkeypatch, caplog) -> None:
        """静默按 workspace 跑的话，宿主缓存就再也没人清，而日志里看不出区别。"""
        monkeypatch.setenv(cleanup.CLEANUP_SCOPE_ENV, "workspaces")

        with caplog.at_level(logging.WARNING):
            assert cleanup._resolve_scope(None) == "all"

        assert any("CLONOTH_MAINTENANCE_SCOPE" in r.getMessage() for r in caplog.records)

    # host 是 MaintenanceTask 的合法 scope，却不是能拿来跑一整轮清理的范围。
    @pytest.mark.parametrize("value", ["host", "workspaces", ""])
    def test_an_unknown_scope_on_the_command_line_is_refused(self, value: str) -> None:
        with pytest.raises(SystemExit) as raised:
            cleanup.main(["--scope", value])

        assert raised.value.code == 2

    def test_a_workspace_run_skips_the_host_task_end_to_end(self, monkeypatch, caplog) -> None:
        calls: list[str] = []
        _wire_platforms(monkeypatch, {
            "qq": _hook(
                _task("onebot_cache", calls),
                _task("qq_cache", calls, scope=SCOPE_HOST),
            ),
        })

        with caplog.at_level(logging.INFO):
            cleanup.main(["--scope", "workspace"])

        assert calls == ["onebot_cache"]
        assert any("[qq.qq_cache] skipped: host task" in r.getMessage() for r in caplog.records)

    def test_a_plain_run_still_does_the_host_task(self, monkeypatch) -> None:
        calls: list[str] = []
        _wire_platforms(monkeypatch, {
            "qq": _hook(
                _task("onebot_cache", calls),
                _task("qq_cache", calls, scope=SCOPE_HOST),
            ),
        })

        cleanup.main([])

        assert calls == ["onebot_cache", "qq_cache"]

    def test_the_env_reaches_the_tasks_without_a_flag(self, monkeypatch) -> None:
        calls: list[str] = []
        monkeypatch.setenv(cleanup.CLEANUP_SCOPE_ENV, "workspace")
        _wire_platforms(monkeypatch, {
            "qq": _hook(
                _task("onebot_cache", calls),
                _task("qq_cache", calls, scope=SCOPE_HOST),
            ),
        })

        cleanup.main([])

        assert calls == ["onebot_cache"]

    def test_the_opening_line_names_a_narrowed_scope(self, monkeypatch, caplog) -> None:
        _wire_platforms(monkeypatch, {})

        with caplog.at_level(logging.INFO):
            cleanup.main(["--scope", "workspace"])

        assert any("=== data cleanup start (scope: workspace) ===" == r.getMessage() for r in caplog.records)

    def test_the_opening_line_is_unchanged_for_a_full_run(self, monkeypatch, caplog) -> None:
        # 现役机器的日志按这一行做锚点，全量跑时多一个后缀就等于换了格式。
        _wire_platforms(monkeypatch, {})

        with caplog.at_level(logging.INFO):
            cleanup.main([])

        assert any("=== data cleanup start ===" == r.getMessage() for r in caplog.records)

    def test_a_dry_run_still_says_dry_run_alongside_the_scope(self, monkeypatch, caplog) -> None:
        _wire_platforms(monkeypatch, {})

        with caplog.at_level(logging.INFO):
            cleanup.main(["--dry-run", "--scope", "workspace"])

        assert any(
            "=== data cleanup start (dry-run) (scope: workspace) ===" == r.getMessage()
            for r in caplog.records
        )


class TestCleanupSchedule:
    def _handler(self):
        from engine.builtin.data_cleanup_schedule import DataCleanupScheduleHandler

        return DataCleanupScheduleHandler()

    def _ctx(self, tmp_path: Path, *, now: datetime, schedule_type: str = "data_cleanup") -> dict[str, Any]:
        return {
            "schedule_type": schedule_type,
            "workspace_root": tmp_path,
            "now": now,
            "now_key": now.strftime("%Y-%m-%d %H:%M"),
        }

    def _config(self, tmp_path: Path, **overrides: Any) -> None:
        cfg = {"maintenance": {"data_cleanup": {"enabled": True, "cron": "17 * * * *", "dry_run": True}}}
        cfg["maintenance"]["data_cleanup"].update(overrides)
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "config" / "runtime.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")

    def _spy(self, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
        import engine.builtin.data_cleanup_schedule as module

        calls: list[list[str]] = []

        class _Proc:
            pid = 4242

            def poll(self):
                return 0

        def _popen(args, **kwargs):
            calls.append(list(args))
            return _Proc()

        monkeypatch.setattr(module.subprocess, "Popen", _popen)
        return calls

    def test_it_spawns_at_the_cron_minute(self, tmp_path: Path, monkeypatch) -> None:
        self._config(tmp_path)
        calls = self._spy(monkeypatch)

        self._handler().on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc)))

        assert len(calls) == 1
        assert calls[0][-1] == "--dry-run"

    def test_it_starts_the_cleanup_as_a_package_module(self, tmp_path: Path, monkeypatch) -> None:
        self._config(tmp_path)
        calls = self._spy(monkeypatch)

        self._handler().on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc)))

        assert calls[0][:3] == [sys.executable, "-m", "engine.data_cleanup"]

    def test_it_stays_quiet_off_the_cron_minute(self, tmp_path: Path, monkeypatch) -> None:
        self._config(tmp_path)
        calls = self._spy(monkeypatch)

        self._handler().on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 18, tzinfo=timezone.utc)))

        assert calls == []

    def test_dry_run_false_drops_the_flag(self, tmp_path: Path, monkeypatch) -> None:
        self._config(tmp_path, dry_run=False)
        calls = self._spy(monkeypatch)

        self._handler().on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc)))

        assert "--dry-run" not in calls[0]

    def test_dry_run_defaults_to_true(self, tmp_path: Path, monkeypatch) -> None:
        # 一个从来没跑过的清理脚本第一次上线，默认必须是只报告不删。
        # 仓库那份 defaults/runtime.yaml 显式写了 dry_run: false，量的是它下面那层代码兜底。
        monkeypatch.setattr(config_layout, "CODE_ROOT", tmp_path)
        (tmp_path / "config").mkdir(parents=True, exist_ok=True)
        (tmp_path / "config" / "runtime.yaml").write_text(
            yaml.safe_dump({"maintenance": {"data_cleanup": {"cron": "17 * * * *"}}}), encoding="utf-8",
        )
        calls = self._spy(monkeypatch)

        self._handler().on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc)))

        assert calls and calls[0][-1] == "--dry-run"

    def test_disabling_it_stops_the_spawn(self, tmp_path: Path, monkeypatch) -> None:
        self._config(tmp_path, enabled=False)
        calls = self._spy(monkeypatch)

        self._handler().on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc)))

        assert calls == []

    def test_another_schedule_type_is_ignored(self, tmp_path: Path, monkeypatch) -> None:
        self._config(tmp_path)
        calls = self._spy(monkeypatch)

        self._handler().on_tick(
            self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc), schedule_type="dream"),
        )

        assert calls == []

    def test_the_same_minute_does_not_fire_twice(self, tmp_path: Path, monkeypatch) -> None:
        self._config(tmp_path)
        calls = self._spy(monkeypatch)
        handler = self._handler()
        ctx = self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc))

        handler.on_tick(ctx)
        handler.on_tick(ctx)

        assert len(calls) == 1

    def test_it_skips_while_a_previous_run_is_alive(self, tmp_path: Path, monkeypatch) -> None:
        """两个进程同时遍历同一批目录只会互相撞上「文件已被对方删掉」。"""
        import engine.builtin.data_cleanup_schedule as module

        self._config(tmp_path)
        calls: list[list[str]] = []

        class _Alive:
            pid = 1

            def poll(self):
                return None

        monkeypatch.setattr(module.subprocess, "Popen", lambda args, **kw: (calls.append(list(args)), _Alive())[1])
        handler = self._handler()

        handler.on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc)))
        handler.on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 6, 17, tzinfo=timezone.utc)))

        assert len(calls) == 1

    def test_a_spawn_failure_does_not_raise(self, tmp_path: Path, monkeypatch) -> None:
        # 这个 handler 跑在 supervisor 的 state 锁里，抛出去会拖垮整个 scheduler tick。
        import engine.builtin.data_cleanup_schedule as module

        self._config(tmp_path)

        def _boom(*args: Any, **kwargs: Any):
            raise OSError("no exec")

        monkeypatch.setattr(module.subprocess, "Popen", _boom)

        self._handler().on_tick(self._ctx(tmp_path, now=datetime(2026, 8, 17, 5, 17, tzinfo=timezone.utc)))

    def test_the_scheduler_fires_this_schedule_type(self) -> None:
        """scheduler 只 fire "dream" 的话，这个 handler 永远等不到自己的 tick。"""
        source = (_ROOT / "supervisor/scheduler.py").read_text(encoding="utf-8")

        assert '"data_cleanup"' in source

    def test_the_handler_never_runs_cleanup_inline(self) -> None:
        """清理要遍历整个 data 目录，放进串行 tick 会阻塞 dream 和所有用户定时任务。"""
        import ast

        tree = ast.parse((_ROOT / "engine/builtin/data_cleanup_schedule.py").read_text(encoding="utf-8"))
        body = ast.unparse(tree)

        assert "subprocess.Popen" in body
        assert ".wait()" not in body
        assert "subprocess.run" not in body
