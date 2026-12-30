"""按人资料的加载。

这份文件只喂给模型、不授予权限，读错了没有任何硬性信号：`address_as: no` 被 YAML 1.1
读成布尔，bot 就会一直管人叫「False」，而日志里什么都没有。
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters._shared.inbound_text import identity_lines  # noqa: E402
from adapters._shared.user_profiles import ProfileBook, load_profiles  # noqa: E402


def _profiles(tmp_path: Path, text: str, suffix: str = ".yaml") -> dict[str, dict[str, str]]:
    path = tmp_path / f"user_profiles{suffix}"
    path.write_text(text, encoding="utf-8")
    return load_profiles(path)


class TestBooleanLiteralsStayText:
    def test_an_address_of_no_is_not_a_boolean(self, tmp_path: Path) -> None:
        profiles = _profiles(tmp_path, 'users:\n  "10001":\n    display_name: on\n    address_as: no\n')

        assert profiles["10001"] == {"display_name": "on", "address_as": "no"}

    def test_a_title_of_off_is_not_a_boolean(self, tmp_path: Path) -> None:
        profiles = _profiles(tmp_path, 'users:\n  "10001":\n    title: off\n    note: yes\n')

        assert profiles["10001"] == {"title": "off", "note": "yes"}

    def test_json_profiles_are_unaffected(self, tmp_path: Path) -> None:
        """JSON 没有 on/off 这层歧义，换 loader 不该动到这条分支。"""
        profiles = _profiles(tmp_path, '{"users": {"10001": {"address_as": "no"}}}', suffix=".json")

        assert profiles["10001"] == {"address_as": "no"}


class TestTheRestOfTheContractHolds:
    def test_a_flat_mapping_without_users_still_works(self, tmp_path: Path) -> None:
        profiles = _profiles(tmp_path, '"10001":\n  display_name: 张三\n')

        assert profiles == {"10001": {"display_name": "张三"}}

    def test_the_older_field_names_are_still_read(self, tmp_path: Path) -> None:
        profiles = _profiles(
            tmp_path, 'users:\n  "10001":\n    name: 张三\n    call_as: 老张\n    role: 群主\n    style_note: 爱开玩笑\n',
        )

        assert profiles["10001"] == {"display_name": "张三", "address_as": "老张", "title": "群主", "note": "爱开玩笑"}

    def test_the_current_field_name_wins_over_the_older_one(self, tmp_path: Path) -> None:
        profiles = _profiles(tmp_path, 'users:\n  "10001":\n    display_name: 张三\n    name: 旧名\n')

        assert profiles["10001"] == {"display_name": "张三"}

    def test_blank_fields_and_malformed_entries_are_dropped(self, tmp_path: Path) -> None:
        profiles = _profiles(tmp_path, 'users:\n  "10001":\n    title: "  "\n  "10002": 张三\n  "": {note: x}\n')

        assert profiles == {"10001": {}}

    def test_keys_are_taken_as_written(self, tmp_path: Path) -> None:
        # 按账号分 ID 的平台，键和别名表一样带着机器人账号。
        profiles = _profiles(tmp_path, 'users:\n  "app-1/u1":\n    address_as: 老板\n')

        assert profiles == {"app-1/u1": {"address_as": "老板"}}

    def test_a_missing_file_is_not_an_error(self, tmp_path: Path) -> None:
        assert load_profiles(tmp_path / "nope.yaml") == {}

    def test_a_platform_without_profiles_reads_nothing(self) -> None:
        assert load_profiles(None) == {}

    def test_a_broken_file_yields_nothing_and_says_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="adapters._shared.user_profiles"):
            assert _profiles(tmp_path, "users: [oops\n") == {}

        assert "failed to load user profiles" in caplog.text

    @pytest.mark.parametrize("text,kind", [
        pytest.param("- 10001\n- 10002\n", "list", id="list"),
        pytest.param("张三\n", "str", id="scalar"),
    ])
    def test_a_file_that_is_not_a_mapping_yields_nothing_and_says_so(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, text: str, kind: str,
    ) -> None:
        # 不说一声的话，只会看到资料悄悄没生效。
        with caplog.at_level(logging.WARNING, logger="adapters._shared.user_profiles"):
            assert _profiles(tmp_path, text) == {}

        assert f"the top level is a {kind}, not a mapping" in caplog.text

    def test_users_that_is_not_a_mapping_is_reported(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING, logger="adapters._shared.user_profiles"):
            profiles = _profiles(tmp_path, 'users:\n  - "10001"\n"10002":\n  display_name: 张三\n')

        assert profiles == {"10002": {"display_name": "张三"}}
        assert "users is a list, not a mapping" in caplog.text

    @pytest.mark.parametrize("text", ["", "# 先空着\n"])
    def test_an_empty_file_is_not_a_problem(self, tmp_path: Path, caplog: pytest.LogCaptureFixture, text: str) -> None:
        with caplog.at_level(logging.WARNING, logger="adapters._shared.user_profiles"):
            assert _profiles(tmp_path, text) == {}

        assert caplog.text == ""


_ONE = 'users:\n  "10001":\n    display_name: 张三\n    address_as: 老张\n'


class TestTheProfileBook:
    def test_it_is_empty_until_it_has_looked(self, tmp_path: Path) -> None:
        path = tmp_path / "people.yaml"
        path.write_text(_ONE, encoding="utf-8")
        book = ProfileBook(lambda: path)

        assert len(book) == 0 and book.reload_if_changed() and len(book) == 1

    def test_someone_written_up_is_found_by_their_id(self, tmp_path: Path) -> None:
        path = tmp_path / "people.yaml"
        path.write_text(_ONE, encoding="utf-8")
        book = ProfileBook(lambda: path)
        book.reload_if_changed()

        assert book.of(10001) == {"display_name": "张三", "address_as": "老张"}
        assert book.display_name("10001") == "张三"

    def test_someone_not_written_up_has_an_empty_profile(self, tmp_path: Path) -> None:
        book = ProfileBook(lambda: tmp_path / "missing.yaml")
        book.reload_if_changed()

        assert book.of("10002") == {} and book.display_name("") == ""

    def test_an_untouched_file_is_not_read_again(self, tmp_path: Path) -> None:
        path = tmp_path / "people.yaml"
        path.write_text(_ONE, encoding="utf-8")
        book = ProfileBook(lambda: path)

        assert book.reload_if_changed() and not book.reload_if_changed()

    def test_an_edit_replaces_the_whole_book(self, tmp_path: Path) -> None:
        path = tmp_path / "people.yaml"
        path.write_text(_ONE, encoding="utf-8")
        book = ProfileBook(lambda: path)
        book.reload_if_changed()

        path.write_text('users:\n  "10002":\n    display_name: 李四\n', encoding="utf-8")

        assert book.reload_if_changed()
        assert book.of("10001") == {} and book.display_name("10002") == "李四"

    def test_a_deleted_file_empties_it(self, tmp_path: Path) -> None:
        path = tmp_path / "people.yaml"
        path.write_text(_ONE, encoding="utf-8")
        book = ProfileBook(lambda: path)
        book.reload_if_changed()

        path.unlink()

        assert book.reload_if_changed() and len(book) == 0

    def test_a_moved_file_is_followed(self, tmp_path: Path) -> None:
        old, new = tmp_path / "old.yaml", tmp_path / "new.yaml"
        old.write_text(_ONE, encoding="utf-8")
        new.write_text('users:\n  "10002":\n    display_name: 李四\n', encoding="utf-8")
        where = [old]
        book = ProfileBook(lambda: where[0])
        book.reload_if_changed()

        where[0] = new

        assert book.reload_if_changed() and book.display_name("10002") == "李四"

    def test_a_platform_without_a_profile_file_simply_has_none(self) -> None:
        book = ProfileBook(lambda: None)

        assert not book.reload_if_changed() and book.of("10001") == {}


def _lines(**given: object) -> list[str]:
    return identity_lines(alias="User1", display_name="张三", is_admin=False, **given)  # type: ignore[arg-type]


class TestWhatTheModelIsToldAboutSomeone:
    def test_without_a_profile_only_the_plain_facts_are_given(self) -> None:
        lines = _lines()

        assert lines[:2] == ["稳定用户标识: User1", "显示名: 张三"]
        assert not any(line.startswith(("称呼要求", "身份标签", "称呼/语气备注")) for line in lines)

    def test_a_profile_adds_how_to_address_them(self) -> None:
        lines = _lines(profile={"address_as": "老张", "title": "群主", "note": "爱开玩笑"})

        assert "称呼要求: 请称呼该用户为「老张」" in lines
        assert "身份标签: 群主" in lines and "称呼/语气备注: 爱开玩笑" in lines

    def test_a_title_in_a_profile_is_spelled_out_as_granting_nothing(self) -> None:
        lines = _lines(profile={"title": "管理员"})

        assert "Clonoth 管理员: 否" in lines
        assert lines[-1] == "权限说明: 管理员权限仅由系统配置判定，以上称呼配置不授予任何权限。"

    def test_an_anonymous_sender_is_never_an_admin(self) -> None:
        lines = identity_lines(alias="Anon1", display_name="匿名成员", is_admin=True, anonymous=True)

        assert "Clonoth 管理员: 否" in lines and lines[-1] == "身份说明: 群匿名消息，发送者身份无法核验"

    def test_a_note_is_cut_before_it_takes_over_the_prompt(self) -> None:
        [note] = [line for line in _lines(profile={"note": "长" * 500}) if line.startswith("称呼/语气备注")]

        assert len(note) < 120
