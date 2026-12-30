"""加第二个渠道之前的离线补记：没记来源的记忆标成原来那个平台，每个人的私聊记忆目录补进名册。"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters._shared import conversation_hash as ch  # noqa: E402
from adapters._shared.active_account import ActiveAccountStore  # noqa: E402
from engine import memory_subjects  # noqa: E402
from engine.builtin.knowledge_inject import load_memory_catalog  # noqa: E402
from engine.memory_namespace import conversation_namespace  # noqa: E402
from platforms.builtin import QQ_NAPCAT  # noqa: E402
from platforms.descriptor import (  # noqa: E402
    CHANNEL_GROUP,
    CHANNEL_OTHER,
    STATE_ALIASES,
    ChannelDescriptor,
    PlatformDescriptor,
)
from platforms.registry import platform_state_path, register_platform, unregister_platform  # noqa: E402

_spec = importlib.util.spec_from_file_location("_test_migrate_memory_origin", _ROOT / "deploy" / "migrate_memory_origin.py")
assert _spec and _spec.loader
migrate = importlib.util.module_from_spec(_spec)
sys.modules["_test_migrate_memory_origin"] = migrate
_spec.loader.exec_module(migrate)

_SECRET = "a" * 64
_BOT = "10000001"
_OLD_BOT = "10000002"
_QQ_ENVS = (
    "ONEBOT_CONVERSATION_HASH_SECRET", "ONEBOT_CONVERSATION_HASH_SECRET_FILE", *QQ_NAPCAT.state_env.values(),
)
_GROUP_NS = "conv_" + "1" * 24


@pytest.fixture(autouse=True)
def _no_deployment_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # 密钥和状态文件的位置都认 env；离线工具还会把工作区的 .env 灌进进程，测完一并撤掉。
    for name in (*_QQ_ENVS, "CLONOTH_WORKSPACE", "ONEBOT_WORKSPACE_ROOT"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONEBOT_CONVERSATION_HASH_SECRET", _SECRET)


def _book(root: Path, namespace: str, book: str = "profile") -> Path:
    directory = root / "data" / "memory"
    return (directory / namespace if namespace else directory) / f"{book}.yaml"


def _write(root: Path, namespace: str, entries: list[dict[str, Any]], book: str = "profile") -> Path:
    path = _book(root, namespace, book)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"book": book, "entries": entries}, allow_unicode=True), encoding="utf-8")
    return path


def _origins(root: Path, namespace: str, book: str = "profile") -> dict[str, Any]:
    entries = yaml.safe_load(_book(root, namespace, book).read_text(encoding="utf-8"))["entries"]
    return {entry["id"]: entry.get("origin") for entry in entries}


def _aliases(root: Path, users: dict[str, str], platform: PlatformDescriptor = QQ_NAPCAT) -> None:
    path = platform_state_path(platform, STATE_ALIASES, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"users": {real: {"alias": alias} for real, alias in users.items()}}), encoding="utf-8")


def _private_namespace(real: str, bot_scope: str) -> str:
    keys = ch.ConversationKeys(QQ_NAPCAT, _SECRET)
    return conversation_namespace(keys.stable_key(f"qq_private:{real}", bot_scope=bot_scope))


def _recorded(root: Path, alias: str) -> str:
    return memory_subjects.private_namespace_of(memory_subjects.load_roster(root).get(alias))


class TestStampingTheOrigin:
    @pytest.fixture
    def books(self, tmp_path: Path) -> Path:
        _write(tmp_path, _GROUP_NS, [
            {"id": "plain", "content": "x", "keywords": ["k"], "source": "auto"},
            {"id": "early", "content": "早期没写 source 的", "keywords": ["k"]},
            {"id": "known", "content": "y", "keywords": ["k"], "source": "auto", "origin": "qq_private"},
            {"id": "typed", "content": "管理员手写的", "keywords": ["k"], "source": "manual"},
        ])
        _write(tmp_path, "user_UserA", [{"id": "a", "content": "z", "source": "auto"}])
        _write(tmp_path, "", [{"id": "rootless", "content": "w", "keywords": ["k"], "source": "auto"}], book="legacy")
        return tmp_path

    def test_a_dry_run_counts_and_touches_nothing(self, books: Path) -> None:
        before = {path: path.read_bytes() for path in (books / "data" / "memory").rglob("*.yaml")}

        report = migrate.run(books, QQ_NAPCAT, apply=False)

        assert report.stamped == {_GROUP_NS: 2, "user_UserA": 1, "": 1}
        assert {path: path.read_bytes() for path in before} == before

    def test_applying_stamps_only_what_had_no_origin(self, books: Path) -> None:
        report = migrate.run(books, QQ_NAPCAT, apply=True)

        assert report.stamped == {_GROUP_NS: 2, "user_UserA": 1, "": 1}
        # 管理员在控制台手写的不是在哪个渠道上聊出来的，不标。
        assert _origins(books, _GROUP_NS) == {"plain": "qq", "early": "qq", "known": "qq_private", "typed": None}
        assert _origins(books, "user_UserA") == {"a": "qq"}
        assert _origins(books, "", "legacy") == {"rootless": "qq"}

    def test_a_second_run_finds_nothing_left(self, books: Path) -> None:
        migrate.run(books, QQ_NAPCAT, apply=True)
        before = _book(books, _GROUP_NS).read_bytes()

        assert migrate.run(books, QQ_NAPCAT, apply=True).stamped == {}
        assert _book(books, _GROUP_NS).read_bytes() == before

    def test_the_rest_of_each_entry_is_left_as_it_was(self, books: Path) -> None:
        migrate.run(books, QQ_NAPCAT, apply=True)

        entries = yaml.safe_load(_book(books, _GROUP_NS).read_text(encoding="utf-8"))["entries"]
        assert entries[0] == {"id": "plain", "content": "x", "keywords": ["k"], "source": "auto", "origin": "qq"}
        assert entries[3] == {"id": "typed", "content": "管理员手写的", "keywords": ["k"], "source": "manual"}

    def test_what_was_stamped_is_read_back_as_that_platform(self, books: Path) -> None:
        migrate.run(books, QQ_NAPCAT, apply=True)

        loaded = {entry["id"]: entry["origin"] for entry in load_memory_catalog(books, memory_book=_GROUP_NS)}
        assert loaded == {"plain": "qq", "early": "qq", "known": "qq_private", "typed": ""}

    def test_a_book_that_cannot_be_read_is_reported_and_left_alone(self, books: Path) -> None:
        broken = _book(books, "user_UserB")
        broken.parent.mkdir(parents=True)
        broken.write_text("entries: not-a-list\n", encoding="utf-8")

        report = migrate.run(books, QQ_NAPCAT, apply=True)

        assert len(report.unreadable) == 1 and report.unreadable[0].startswith("user_UserB/profile.yaml：")
        assert broken.read_text(encoding="utf-8") == "entries: not-a-list\n"
        assert _origins(books, "user_UserA") == {"a": "qq"}


@pytest.mark.usefixtures("settled")
class TestBackfillingThePrivateChat:
    @pytest.fixture
    def workspace(self, tmp_path: Path) -> Path:
        _aliases(tmp_path, {"10001": "UserA", "10002": "UserB"})
        ActiveAccountStore(QQ_NAPCAT, tmp_path).save(_OLD_BOT)
        ActiveAccountStore(QQ_NAPCAT, tmp_path).save(_BOT)
        memory_subjects.record_interaction(tmp_path, "UserA")
        return tmp_path

    def test_a_dry_run_finds_the_directory_and_records_nothing(self, workspace: Path) -> None:
        namespace = _private_namespace("10001", _BOT)
        _write(workspace, namespace, [{"id": "m", "content": "x", "keywords": ["k"]}])

        report = migrate.run(workspace, QQ_NAPCAT, apply=False)

        assert report.private == {"UserA": namespace}
        assert _recorded(workspace, "UserA") == ""

    def test_applying_records_it_on_the_roster(self, workspace: Path) -> None:
        namespace = _private_namespace("10001", _BOT)
        _write(workspace, namespace, [{"id": "m", "content": "x", "keywords": ["k"]}])

        migrate.run(workspace, QQ_NAPCAT, apply=True)

        assert _recorded(workspace, "UserA") == namespace
        assert migrate.run(workspace, QQ_NAPCAT, apply=True).private == {}

    def test_somebody_who_never_chatted_privately_is_listed_and_left_alone(self, workspace: Path) -> None:
        report = migrate.run(workspace, QQ_NAPCAT, apply=True)

        assert report.private == {} and report.unplaced == ["UserA"]
        assert _recorded(workspace, "UserA") == ""

    def test_the_account_logged_in_now_wins_over_an_earlier_one(self, workspace: Path) -> None:
        for scope in (_OLD_BOT, _BOT):
            _write(workspace, _private_namespace("10001", scope), [{"id": "m", "content": "x", "keywords": ["k"]}])

        assert migrate.run(workspace, QQ_NAPCAT, apply=False).private == {"UserA": _private_namespace("10001", _BOT)}

    def test_an_earlier_account_is_found_when_the_current_one_has_nothing(self, workspace: Path) -> None:
        namespace = _private_namespace("10001", _OLD_BOT)
        _write(workspace, namespace, [{"id": "m", "content": "x", "keywords": ["k"]}])

        assert migrate.run(workspace, QQ_NAPCAT, apply=False).private == {"UserA": namespace}

    def test_memory_from_before_accounts_were_kept_apart_is_found_last(self, workspace: Path) -> None:
        namespace = _private_namespace("10001", "")
        _write(workspace, namespace, [{"id": "m", "content": "x", "keywords": ["k"]}])

        assert migrate.run(workspace, QQ_NAPCAT, apply=False).private == {"UserA": namespace}

    def test_only_people_on_the_roster_are_looked_at(self, workspace: Path) -> None:
        # UserB 没主动找过 bot，没有档案，认了人也没有记忆可带。
        _write(workspace, _private_namespace("10002", _BOT), [{"id": "m", "content": "x", "keywords": ["k"]}])

        report = migrate.run(workspace, QQ_NAPCAT, apply=True)

        assert "UserB" not in report.private and "UserB" not in report.unplaced
        assert "UserB" not in memory_subjects.load_roster(workspace)

    def test_a_person_this_platform_never_named_is_skipped(self, workspace: Path) -> None:
        memory_subjects.record_interaction(workspace, "UserK")

        report = migrate.run(workspace, QQ_NAPCAT, apply=True)

        assert "UserK" not in report.private and "UserK" not in report.unplaced

    def test_what_is_already_on_the_roster_is_not_looked_up_again(self, workspace: Path) -> None:
        memory_subjects.record_interaction(workspace, "UserA", private_conversation="qq_private:" + "f" * 24)
        _write(workspace, _private_namespace("10001", _BOT), [{"id": "m", "content": "x", "keywords": ["k"]}])

        report = migrate.run(workspace, QQ_NAPCAT, apply=True)

        assert report.private == {} and report.unplaced == []
        assert _recorded(workspace, "UserA") == conversation_namespace("qq_private:" + "f" * 24)


class TestPlatformsThatCannotBeBackfilled:
    def test_a_platform_that_never_started_has_no_keys_to_derive(self, tmp_path: Path) -> None:
        # 摘要密钥要到首次启动才定：现在算出来的目录名和它将来用的对不上。
        _aliases(tmp_path, {"10001": "UserA"})
        memory_subjects.record_interaction(tmp_path, "UserA")

        report = migrate.run(tmp_path, QQ_NAPCAT, apply=True)

        assert report.private == {} and report.unplaced == []

    def test_a_platform_without_private_chats_is_skipped(self, tmp_path: Path) -> None:
        board = PlatformDescriptor(
            id="board", display_name="公告板", short_name="公告板", legacy_conversation_keys=True,
            channels=(ChannelDescriptor("board_group", CHANNEL_GROUP), ChannelDescriptor("board_unknown", CHANNEL_OTHER)),
        )
        register_platform(board)
        try:
            _aliases(tmp_path, {"u1": "UserA"}, board)
            memory_subjects.record_interaction(tmp_path, "UserA")

            report = migrate.run(tmp_path, board, apply=True)
        finally:
            unregister_platform(board.id)

        assert report.private == {} and report.unplaced == []


class TestCommandLine:
    @pytest.mark.parametrize("name", ["somewhere", "qq_private", ""])
    def test_only_a_platform_name_is_accepted(self, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str) -> None:
        # 通道名不是平台：标成 qq_private 等于谎称所有旧记忆都出自私聊。
        _write(tmp_path, _GROUP_NS, [{"id": "plain", "content": "x", "keywords": ["k"], "source": "auto"}])

        assert migrate.main(["--workspace", str(tmp_path), "--platform", name, "--apply"]) == 2
        assert "不认识的平台" in capsys.readouterr().err
        assert _origins(tmp_path, _GROUP_NS) == {"plain": None}

    def test_without_apply_it_only_rehearses(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _write(tmp_path, _GROUP_NS, [{"id": "plain", "content": "x", "keywords": ["k"], "source": "auto"}])

        assert migrate.main(["--workspace", str(tmp_path), "--platform", "qq"]) == 0

        printed = capsys.readouterr().out
        assert "[DRY-RUN]" in printed and "1 条" in printed and "--apply" in printed
        assert _origins(tmp_path, _GROUP_NS) == {"plain": None}

    def test_with_apply_it_writes(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        _write(tmp_path, _GROUP_NS, [{"id": "plain", "content": "x", "keywords": ["k"], "source": "auto"}])

        assert migrate.main(["--workspace", str(tmp_path), "--platform", "onebot", "--apply"]) == 0

        assert "[APPLY]" in capsys.readouterr().out
        # 历史别名也认，标的还是平台 id。
        assert _origins(tmp_path, _GROUP_NS) == {"plain": "qq"}
