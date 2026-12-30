"""/v1/identity：控制台手动关联和解除，适配器替私聊里的用户发码、验码。

认成一个人以后两边的记忆互通，所以这里钉住的是「谁能被认成谁」「码只在私聊里走」和「认了、解了都查得到」。
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import supervisor.admin_api as admin_api  # noqa: E402
from engine import identity_links, memory_subjects  # noqa: E402
from platforms.builtin import QQ_NAPCAT  # noqa: E402
from platforms.descriptor import (  # noqa: E402
    CHANNEL_GROUP,
    CHANNEL_PRIVATE,
    STATE_ALIASES,
    ChannelDescriptor,
    PlatformDescriptor,
)
from platforms.registry import platform_state_path, register_platform, unregister_platform  # noqa: E402
from supervisor.api import create_app  # noqa: E402
from supervisor.config_store import ConfigStore  # noqa: E402
from supervisor.eventlog import EventLog  # noqa: E402
from supervisor.identity_api import alias_platforms  # noqa: E402
from supervisor.identity_codes import CODE_DIGITS, CODE_TTL_SEC, MAX_FAILED_REDEEMS  # noqa: E402
from supervisor.policy import PolicyEngine  # noqa: E402
from supervisor.state import SupervisorState  # noqa: E402

_TOKEN = "identity-admin-token"
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}
_QQ_PRIVATE = "qq_private:" + "a" * 24
_QQ_GROUP = "qq_group:" + "b" * 24
_OTHER_PRIVATE = "otherchat_private:" + "c" * 24
_ROUTES = (
    ("GET", "/v1/identity/links"),
    ("POST", "/v1/identity/links"),
    ("DELETE", "/v1/identity/links/UserA"),
    ("POST", "/v1/identity/codes"),
    ("POST", "/v1/identity/codes/redeem"),
)


@pytest.fixture(autouse=True)
def otherchat():
    platform = PlatformDescriptor(
        id="otherchat", display_name="别的平台", short_name="别的平台",
        channels=(
            ChannelDescriptor("otherchat_private", CHANNEL_PRIVATE),
            ChannelDescriptor("otherchat_group", CHANNEL_GROUP),
        ),
    )
    register_platform(platform)
    try:
        yield platform
    finally:
        unregister_platform(platform.id)


def _write_aliases(root: Path, platform: PlatformDescriptor, aliases: dict[str, str]) -> None:
    path = platform_state_path(platform, STATE_ALIASES, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"users": {real: {"alias": alias} for real, alias in aliases.items()}, "groups": {}}),
        encoding="utf-8",
    )


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, otherchat: PlatformDescriptor) -> Path:
    for name in QQ_NAPCAT.state_env.values():
        monkeypatch.delenv(name, raising=False)
    _write_aliases(tmp_path, QQ_NAPCAT, {"10001": "UserA", "10002": "UserB"})
    _write_aliases(tmp_path, otherchat, {"ou_k": "UserK", "ou_m": "UserM"})
    for alias, name in (("UserA", "阿甲"), ("UserB", ""), ("UserK", "Kay")):
        memory_subjects.record_interaction(tmp_path, alias, now="2026-11-29T00:00:00+00:00", display_name=name)
    return tmp_path


@pytest.fixture
def call(workspace: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLONOTH_ADMIN_TOKEN", _TOKEN)
    monkeypatch.setattr(admin_api, "_admin_token", "")
    monkeypatch.setattr(admin_api, "_auth_failures", type(admin_api._auth_failures)())
    app = create_app(
        state=SupervisorState(
            workspace_root=workspace,
            eventlog=EventLog(workspace / "data" / "events.jsonl", run_id="run-identity"),
            policy=PolicyEngine(workspace_root=workspace),
        ),
        process_manager=None,
        config_store=ConfigStore(path=workspace / "config" / "models.yaml", workspace_root=workspace),
    )

    def request(method: str, url: str, **kwargs: Any) -> httpx.Response:
        async def go() -> httpx.Response:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
                return await http.request(method, url, headers=kwargs.pop("headers", _AUTH), **kwargs)

        return asyncio.run(go())

    return request


def _events(root: Path, type_: str) -> list[dict[str, Any]]:
    path = root / "data" / "events.jsonl"
    if not path.exists():
        return []
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [row["payload"] for row in rows if row["type"] == type_]


def _linked(root: Path) -> list[tuple[str, ...]]:
    return [person.aliases for person in identity_links.load_persons(root)]


def _issue(call, alias: str = "UserA", conversation_key: str = _QQ_PRIVATE) -> httpx.Response:
    return call("POST", "/v1/identity/codes", json={"alias": alias, "conversation_key": conversation_key})


def _redeem(call, code: str, alias: str = "UserK", conversation_key: str = _OTHER_PRIVATE) -> httpx.Response:
    return call(
        "POST", "/v1/identity/codes/redeem",
        json={"alias": alias, "conversation_key": conversation_key, "code": code},
    )


class TestAdminToken:
    @pytest.mark.parametrize("method,url", _ROUTES, ids=lambda value: str(value))
    def test_every_route_needs_the_admin_token(self, call, workspace: Path, method: str, url: str) -> None:
        response = call(method, url, headers={}, json={"aliases": ["UserA", "UserK"]})

        assert response.status_code == 401
        assert _linked(workspace) == []


class TestWhoseAliasItIs:
    def test_each_alias_belongs_to_the_platform_that_issued_it(self, workspace: Path) -> None:
        assert alias_platforms(workspace) == {
            "UserA": "qq", "UserB": "qq", "UserK": "otherchat", "UserM": "otherchat",
        }

    def test_an_alias_two_platforms_both_list_belongs_to_neither(
        self, workspace: Path, otherchat: PlatformDescriptor,
    ) -> None:
        # 认不出归属的别名宁可不给认，也不猜一个平台。
        _write_aliases(workspace, otherchat, {"ou_k": "UserK", "ou_a": "UserA"})

        assert "UserA" not in alias_platforms(workspace)

    def test_an_unreadable_alias_file_lists_nobody(self, workspace: Path, otherchat: PlatformDescriptor) -> None:
        platform_state_path(otherchat, STATE_ALIASES, workspace).write_text("{broken", encoding="utf-8")

        assert alias_platforms(workspace) == {"UserA": "qq", "UserB": "qq"}


class TestOverview:
    def test_everybody_on_file_is_a_candidate_until_linked(self, call) -> None:
        body = call("GET", "/v1/identity/links").json()

        assert body["persons"] == []
        # UserM 没主动找过 bot，没有档案可共享，不在候选里。
        assert body["candidates"] == [
            {"alias": "UserA", "platform": "qq", "display_name": "阿甲",
             "last_seen": "2026-11-29T00:00:00+00:00", "linked": False},
            {"alias": "UserB", "platform": "qq", "display_name": "",
             "last_seen": "2026-11-29T00:00:00+00:00", "linked": False},
            {"alias": "UserK", "platform": "otherchat", "display_name": "Kay",
             "last_seen": "2026-11-29T00:00:00+00:00", "linked": False},
        ]

    def test_a_linked_person_lists_each_identity_with_its_name(self, call) -> None:
        body = call("POST", "/v1/identity/links", json={"aliases": ["UserA", "UserK"]}).json()

        [person] = body["persons"]
        assert person["by"] == "admin" and person["linked_at"]
        assert person["members"] == [
            {"alias": "UserA", "platform": "qq", "display_name": "阿甲"},
            {"alias": "UserK", "platform": "otherchat", "display_name": "Kay"},
        ]
        assert {row["alias"]: row["linked"] for row in body["candidates"]} == {
            "UserA": True, "UserB": False, "UserK": True,
        }


class TestManualLinking:
    def test_linking_writes_the_record_and_leaves_an_audit_trail(self, call, workspace: Path) -> None:
        response = call("POST", "/v1/identity/links", json={"aliases": ["UserA", "UserK"]})

        assert response.status_code == 200
        assert _linked(workspace) == [("UserA", "UserK")]
        assert _events(workspace, "identity_linked") == [{"aliases": ["UserA", "UserK"], "by": "admin"}]

    def test_the_platform_comes_from_the_alias_tables_not_from_the_request(self, call, workspace: Path) -> None:
        call("POST", "/v1/identity/links", json={"aliases": ["UserK", "UserA"]})

        [person] = identity_links.load_persons(workspace)
        assert (person.platform_of("UserK"), person.platform_of("UserA")) == ("otherchat", "qq")

    def test_two_identities_on_one_platform_can_be_one_person(self, call, workspace: Path) -> None:
        # 换了号的人：同一个平台上的两个身份。
        assert call("POST", "/v1/identity/links", json={"aliases": ["UserA", "UserB"]}).status_code == 200
        assert _linked(workspace) == [("UserA", "UserB")]

    @pytest.mark.parametrize("aliases", [[], ["UserA"], ["UserA", "UserB", "UserK"]])
    def test_a_link_takes_exactly_two_identities(self, call, workspace: Path, aliases: list[str]) -> None:
        response = call("POST", "/v1/identity/links", json={"aliases": aliases})

        assert response.status_code == 400
        assert _linked(workspace) == []

    def test_an_alias_nobody_issued_is_refused(self, call, workspace: Path) -> None:
        response = call("POST", "/v1/identity/links", json={"aliases": ["UserA", "UserZ"]})

        assert response.status_code == 404
        assert "UserZ" in response.json()["detail"]
        assert _linked(workspace) == [] and _events(workspace, "identity_linked") == []

    def test_linking_somebody_to_themselves_is_refused(self, call, workspace: Path) -> None:
        response = call("POST", "/v1/identity/links", json={"aliases": ["UserA", "UserA"]})

        assert response.status_code == 400
        assert _linked(workspace) == []

    def test_unlinking_splits_them_and_leaves_an_audit_trail(self, call, workspace: Path) -> None:
        call("POST", "/v1/identity/links", json={"aliases": ["UserA", "UserK"]})

        response = call("DELETE", "/v1/identity/links/UserK")

        assert response.status_code == 200 and response.json()["persons"] == []
        assert _linked(workspace) == []
        assert _events(workspace, "identity_unlinked") == [{"alias": "UserK"}]

    def test_unlinking_somebody_who_is_not_linked_is_a_404(self, call, workspace: Path) -> None:
        response = call("DELETE", "/v1/identity/links/UserB")

        assert response.status_code == 404
        assert _events(workspace, "identity_unlinked") == []


class TestSelfServiceCodes:
    def test_a_code_from_one_private_chat_redeemed_in_another_links_the_two(self, call, workspace: Path) -> None:
        issued = _issue(call).json()

        redeemed = _redeem(call, issued["code"])

        assert len(issued["code"]) == CODE_DIGITS and issued["expires_in"] == int(CODE_TTL_SEC)
        assert redeemed.status_code == 200
        assert redeemed.json() == {"ok": True, "members": [
            {"alias": "UserA", "platform": "qq"}, {"alias": "UserK", "platform": "otherchat"},
        ]}
        [person] = identity_links.load_persons(workspace)
        assert person.aliases == ("UserA", "UserK") and person.by == "code"
        assert _events(workspace, "identity_linked") == [{"aliases": ["UserA", "UserK"], "by": "code"}]

    def test_a_code_cannot_be_used_twice(self, call, workspace: Path) -> None:
        code = _issue(call).json()["code"]
        _redeem(call, code)

        again = _redeem(call, code, alias="UserM")

        assert again.status_code == 400
        assert _linked(workspace) == [("UserA", "UserK")]

    def test_a_wrong_code_links_nobody(self, call, workspace: Path) -> None:
        code = _issue(call).json()["code"]
        wrong = f"{(int(code) + 1) % 10 ** CODE_DIGITS:0{CODE_DIGITS}d}"

        response = _redeem(call, wrong)

        assert response.status_code == 400 and "不对" in response.json()["detail"]
        assert _linked(workspace) == []

    def test_guessing_is_cut_off(self, call, workspace: Path) -> None:
        code = _issue(call).json()["code"]
        wrong = f"{(int(code) + 1) % 10 ** CODE_DIGITS:0{CODE_DIGITS}d}"
        for _ in range(MAX_FAILED_REDEEMS):
            _redeem(call, wrong)

        response = _redeem(call, code)

        assert response.status_code == 400 and "次数太多" in response.json()["detail"]
        assert _linked(workspace) == []

    @pytest.mark.parametrize("conversation_key", [_QQ_GROUP, "console:operator", ""])
    def test_a_code_is_only_handed_out_in_a_private_chat(self, call, conversation_key: str) -> None:
        # 码发在群里，全群的人都看得见。
        assert _issue(call, conversation_key=conversation_key).status_code == 403

    def test_a_code_is_only_taken_back_in_a_private_chat(self, call, workspace: Path) -> None:
        code = _issue(call).json()["code"]

        response = _redeem(call, code, conversation_key="otherchat_group:" + "d" * 24)

        assert response.status_code == 403
        assert _linked(workspace) == []
        # 群里那一下没验码，码还在。
        assert _redeem(call, code).status_code == 200

    def test_an_identity_cannot_ask_from_another_platforms_chat(self, call) -> None:
        # 适配器传错了也不能让一个平台替另一个平台上的人要码。
        assert _issue(call, alias="UserK", conversation_key=_QQ_PRIVATE).status_code == 403

    def test_an_alias_nobody_issued_gets_no_code(self, call) -> None:
        assert _issue(call, alias="UserZ").status_code == 404

    def test_a_code_handed_back_where_it_came_from_is_refused(self, call, workspace: Path) -> None:
        code = _issue(call).json()["code"]

        response = _redeem(call, code, alias="UserA", conversation_key=_QQ_PRIVATE)

        assert response.status_code == 400 and "另一个渠道" in response.json()["detail"]
        assert _linked(workspace) == []

    def test_somebody_who_never_enrolled_can_still_be_linked_by_code(self, call, workspace: Path) -> None:
        # 认人不看有没有档案：UserM 之后一开口就建档，那时两边已经是一个人。
        code = _issue(call).json()["code"]

        assert _redeem(call, code, alias="UserM").status_code == 200
        assert _linked(workspace) == [("UserA", "UserM")]
