"""应用权限的核对：哪些算开了、更宽的权限顶不顶得上、手册里那段导入用的 JSON 是不是同一份。"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters.feishu import scopes  # noqa: E402

_SUGGESTED = [need.scope for need in scopes.NEEDS]
_EVERYTHING = frozenset(_SUGGESTED)
_HANDBOOK = _ROOT / "deploy" / "FEISHU.md"


class _Api:
    def __init__(self, data: dict[str, Any]) -> None:
        self._data = data
        self.calls: list[tuple[str, str]] = []

    async def call(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append((method, path))
        return self._data


class TestWhatIsGranted:
    def test_only_authorised_scopes_count(self) -> None:
        api = _Api({"scopes": [
            {"scope_name": "im:resource", "grant_status": 1},
            {"scope_name": "im:chat:readonly", "grant_status": 2},
        ]})

        assert asyncio.run(scopes.granted(api)) == {"im:resource"}  # type: ignore[arg-type]
        assert api.calls == [("GET", "/open-apis/application/v6/scopes")]

    def test_a_scope_granted_only_for_acting_as_a_user_does_not_count(self) -> None:
        api = _Api({"scopes": [
            {"scope_name": "im:resource", "grant_status": 1, "scope_type": "tenant"},
            {"scope_name": "im:message", "grant_status": 1, "scope_type": "user"},
        ]})

        assert asyncio.run(scopes.granted(api)) == {"im:resource"}  # type: ignore[arg-type]

    @pytest.mark.parametrize("data", [{}, {"scopes": None}, {"scopes": [None, {"grant_status": 1}]}])
    def test_an_answer_with_nothing_usable_reads_as_nothing_granted(self, data: dict[str, Any]) -> None:
        assert asyncio.run(scopes.granted(_Api(data))) == frozenset()  # type: ignore[arg-type]


class TestWhatIsLacking:
    def test_nothing_is_lacking_once_every_suggested_scope_is_granted(self) -> None:
        assert scopes.lacking(_EVERYTHING) == {}

    def test_a_bare_app_lacks_everything_in_the_order_the_handbook_lists_it(self) -> None:
        lacking = scopes.lacking(())

        assert list(lacking) == _SUGGESTED
        assert lacking["im:message:send_as_bot"] == "一个字都发不出去"

    def test_one_missing_scope_is_named_alone_with_what_it_costs(self) -> None:
        assert scopes.lacking(_EVERYTHING - {"cardkit:card:write"}) == {
            "cardkit:card:write": "审批卡片发不出去，需要审批的操作一律被拒",
        }

    @pytest.mark.parametrize("wider,covered", [
        ("im:message", {"im:message:send_as_bot", "im:message:readonly", "im:message.reactions:write_only"}),
        ("im:chat", {"im:chat:readonly", "im:chat.members:read", "im:chat.members:bot_access"}),
        ("im:chat:readonly", {"im:chat:readonly", "im:chat.members:read", "im:chat.members:bot_access"}),
        ("im:message.group_msg", {"im:message.group_msg", "im:message.group_at_msg:readonly"}),
        ("im:message.group_msg.include_bot:read", {"im:message.group_msg", "im:message.group_at_msg:readonly"}),
        ("im:message.group_at_msg.include_bot:readonly", {"im:message.group_at_msg:readonly"}),
        ("im:resource:upload", {"im:resource"}),
    ])
    def test_a_wider_scope_stands_in_for_the_ones_it_covers(self, wider: str, covered: set[str]) -> None:
        assert set(scopes.lacking({wider})) == _EVERYTHING - covered


class TestTheHandbook:
    def test_the_import_snippet_lists_exactly_the_suggested_scopes(self) -> None:
        [snippet] = re.findall(r"```json\n(.*?)```", _HANDBOOK.read_text(encoding="utf-8"), flags=re.DOTALL)

        assert json.loads(snippet) == {"scopes": {"tenant": _SUGGESTED, "user": []}}

    @pytest.mark.parametrize("scope", _SUGGESTED)
    def test_every_suggested_scope_has_a_row_in_the_permission_table(self, scope: str) -> None:
        assert f"| `{scope}` |" in _HANDBOOK.read_text(encoding="utf-8")
