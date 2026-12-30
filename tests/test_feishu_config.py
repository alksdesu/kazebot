"""飞书的平台登记、启动设置、热载配置键和控制台分区。"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config_layout  # noqa: E402
from adapters._shared import console_schema as cs  # noqa: E402
from adapters._shared import features  # noqa: E402
from adapters._shared.conversation_hash import ConversationKeys, secret_file  # noqa: E402
from adapters._shared.live_config import (  # noqa: E402
    LAYER_PLATFORM,
    SOURCE_DEFAULT,
    SOURCE_GLOBAL,
    SOURCE_PLATFORM,
    grant_name,
)
from adapters._shared.trigger_policy import TriggerConfig  # noqa: E402
from adapters.feishu import console_layout  # noqa: E402
from adapters.feishu.api import FEISHU_BASE_URL, LARK_BASE_URL  # noqa: E402
from adapters.feishu.config import (  # noqa: E402
    DEFAULT_ENTRY_NODE_ID,
    DEFAULT_SUPERVISOR_URL,
    SettingsError,
    load_settings,
    secret_warnings,
)
from adapters.feishu.live_config import (  # noqa: E402
    CAPABILITIES,
    CHAT_ID_PATTERN,
    LIVE_KEYS,
    OPEN_ID_PATTERN,
    new_live_config,
)
from platforms.builtin import BUILTIN_PLATFORMS, FEISHU, QQ_NAPCAT  # noqa: E402
from platforms.descriptor import (  # noqa: E402
    CHANNEL_GROUP,
    CHANNEL_PRIVATE,
    HOOK_ACCOUNT_OPS,
    HOOK_CONSOLE_SCHEMA,
    ID_SCOPE_ACCOUNT,
)
from platforms.protection import is_instance_env, is_process_env, owned_file_patterns  # noqa: E402
from platforms.registry import (  # noqa: E402
    PLATFORM_ENV,
    conversation_channel,
    find_platform,
    platform_data_dir,
    platform_hook,
    platform_named,
    required_config_path,
    running_platforms,
)

_APP_ID = "cli_a1b2c3d4e5f60708"
_ENV = {"FEISHU_APP_ID": _APP_ID, "FEISHU_APP_SECRET": "from-env"}


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _secrets_file(workspace: Path, text: str) -> None:
    _write(workspace / config_layout.PLATFORM_SECRETS_FILE, text)


class TestRegistration:
    def test_it_ships_with_the_repository_after_qq(self) -> None:
        assert BUILTIN_PLATFORMS == (QQ_NAPCAT, FEISHU)

    def test_lark_is_the_same_platform(self) -> None:
        assert platform_named("lark") is FEISHU
        assert find_platform("feishu_group") is FEISHU

    def test_an_instance_can_run_it_next_to_qq(self) -> None:
        assert running_platforms({PLATFORM_ENV: "qq,feishu"}) == (QQ_NAPCAT, FEISHU)
        assert running_platforms({PLATFORM_ENV: "lark"}) == (FEISHU,)

    def test_conversations_are_recognised_by_their_prefix(self) -> None:
        kinds = {
            name: conversation_channel(f"{name}:{'0' * 24}")[1].kind
            for name in ("feishu_group", "feishu_private")
        }

        assert kinds == {"feishu_group": CHANNEL_GROUP, "feishu_private": CHANNEL_PRIVATE}

    def test_ids_belong_to_the_app_that_issued_them(self) -> None:
        """open_id 按应用发：别名表的键和会话键都得带上账号，换了应用不会把两个人认成一个。"""
        assert FEISHU.id_scope == ID_SCOPE_ACCOUNT
        with pytest.raises(ValueError):
            ConversationKeys(FEISHU, "secret").stable_key("feishu_group:oc_1", bot_scope="")

    def test_the_app_is_the_instance_identity(self) -> None:
        for name in ("FEISHU_APP_ID", "FEISHU_DOMAIN", "FEISHU_APP_SECRET", "FEISHU_CONVERSATION_HASH_SECRET"):
            assert is_instance_env(name), name

    def test_the_generated_key_secret_lives_in_the_protected_data_directory(self, tmp_path: Path) -> None:
        path = secret_file(FEISHU, tmp_path)

        assert path.parent == platform_data_dir(FEISHU, tmp_path)
        assert path.relative_to(tmp_path).as_posix() in owned_file_patterns(FEISHU)

    def test_it_declares_only_what_the_driver_does(self) -> None:
        capabilities = FEISHU.capabilities

        assert capabilities.markdown and capabilities.quote and capabilities.mention_everyone
        assert capabilities.reactions == {CHANNEL_GROUP, CHANNEL_PRIVATE}
        assert capabilities.images is not None and capabilities.images.upload_first
        assert not capabilities.images.inline_with_text
        assert not (capabilities.recall or capabilities.edit or capabilities.progress_edit or capabilities.typing)

    def test_startup_settings_are_read_from_the_process_only(self) -> None:
        assert is_process_env("FEISHU_ENTRY_NODE_ID")

    def test_there_is_no_account_to_log_in_from_the_console(self) -> None:
        assert HOOK_ACCOUNT_OPS not in FEISHU.hooks
        assert FEISHU.instance_ports == ()

    def test_the_entry_script_is_declared(self) -> None:
        assert FEISHU.entrypoints == ("feishu_bot.py",)


class TestSettings:
    def test_the_app_credentials_come_from_the_instance_environment(self, tmp_path: Path) -> None:
        settings = load_settings(tmp_path, _ENV)

        assert (settings.app_id, settings.app_secret) == (_APP_ID, "from-env")
        assert settings.base_url == FEISHU_BASE_URL
        assert settings.entry_node_id == DEFAULT_ENTRY_NODE_ID
        assert settings.supervisor_url == DEFAULT_SUPERVISOR_URL
        assert settings.data_dir == platform_data_dir(FEISHU, tmp_path)

    def test_the_secrets_file_wins_over_the_environment(self, tmp_path: Path) -> None:
        _secrets_file(tmp_path, "feishu:\n  app_secret: from-file\n")

        assert load_settings(tmp_path, _ENV).app_secret == "from-file"

    def test_the_secret_never_shows_in_a_repr(self, tmp_path: Path) -> None:
        assert "from-env" not in repr(load_settings(tmp_path, _ENV))

    @pytest.mark.parametrize("domain, base_url", [("lark", LARK_BASE_URL), (" Feishu ", FEISHU_BASE_URL)])
    def test_the_domain_picks_the_open_platform_host(self, tmp_path: Path, domain: str, base_url: str) -> None:
        assert load_settings(tmp_path, {**_ENV, "FEISHU_DOMAIN": domain}).base_url == base_url

    def test_an_unknown_domain_is_refused_instead_of_guessed(self, tmp_path: Path) -> None:
        with pytest.raises(SettingsError, match="FEISHU_DOMAIN"):
            load_settings(tmp_path, {**_ENV, "FEISHU_DOMAIN": "example.com"})

    def test_a_missing_app_id_says_where_to_put_it(self, tmp_path: Path) -> None:
        with pytest.raises(SettingsError, match="FEISHU_APP_ID"):
            load_settings(tmp_path, {"FEISHU_APP_SECRET": "x"})

    def test_an_app_id_that_cannot_key_files_is_refused(self, tmp_path: Path) -> None:
        with pytest.raises(SettingsError, match="不像"):
            load_settings(tmp_path, {**_ENV, "FEISHU_APP_ID": "cli/../x"})

    def test_a_missing_secret_names_both_places_without_leaking_anything(self, tmp_path: Path) -> None:
        with pytest.raises(SettingsError) as raised:
            load_settings(tmp_path, {"FEISHU_APP_ID": _APP_ID})

        assert "FEISHU_APP_SECRET" in str(raised.value) and "app_secret" in str(raised.value)

    def test_the_supervisor_and_entry_node_can_be_moved(self, tmp_path: Path) -> None:
        settings = load_settings(tmp_path, {
            **_ENV, "CLONOTH_SUPERVISOR_URL": "http://127.0.0.1:9000", "FEISHU_ENTRY_NODE_ID": "feishu.custom",
        })

        assert (settings.supervisor_url, settings.entry_node_id) == ("http://127.0.0.1:9000", "feishu.custom")

    def test_the_entry_node_is_not_the_one_qq_uses(self, tmp_path: Path) -> None:
        """同一个实例两个渠道都在跑，QQ 认的那个变量不能把飞书也带到 QQ 的入口节点上。"""
        settings = load_settings(tmp_path, {**_ENV, "CLONOTH_ENTRY_NODE": "qq.orchestrator"})

        assert settings.entry_node_id == DEFAULT_ENTRY_NODE_ID


class TestSecretWarnings:
    def test_a_clean_setup_is_quiet(self, tmp_path: Path) -> None:
        assert secret_warnings(tmp_path, _ENV) == ()

    def test_a_misspelt_key_is_named(self, tmp_path: Path) -> None:
        _secrets_file(tmp_path, "feishu:\n  app_secert: oops\n")

        assert any("app_secert" in warning for warning in secret_warnings(tmp_path, _ENV))

    def test_a_shadowed_environment_value_is_named_but_never_shown(self, tmp_path: Path) -> None:
        _secrets_file(tmp_path, "feishu:\n  app_secret: from-file\n")
        warnings = secret_warnings(tmp_path, _ENV)

        assert any("FEISHU_APP_SECRET" in warning for warning in warnings)
        assert not any("from-file" in warning or "from-env" in warning for warning in warnings)


class TestLiveKeys:
    def test_out_of_the_box_nobody_is_shut_out(self, tmp_path: Path) -> None:
        live = new_live_config(tmp_path).live

        assert live.allowed_chats == () and live.allowed_private_users == () and live.admin_users == ()
        assert live.private_denied_reply == ""

    def test_the_file_lives_where_the_descriptor_says(self, tmp_path: Path) -> None:
        assert new_live_config(tmp_path).path() == required_config_path(FEISHU, tmp_path) == tmp_path / "config/feishu.yaml"

    def test_lists_keep_only_ids_of_the_right_kind(self, tmp_path: Path) -> None:
        _write(tmp_path / "config/feishu.yaml", "\n".join([
            "channels:",
            "  allowed_chats: [oc_aaa, ou_wrong, oc_aaa, 12345]",
            "  allowed_private_users: 'ou_one, oc_wrong ,ou_two'",
            "permissions:",
            "  admin_users: [ou_admin, 'not an id']",
        ]))
        live = new_live_config(tmp_path).live

        assert live.allowed_chats == ("oc_aaa",)
        assert live.allowed_private_users == ("ou_one", "ou_two")
        assert live.admin_users == ("ou_admin",)

    def test_the_console_is_told_the_same_rule(self, tmp_path: Path) -> None:
        rules = new_live_config(tmp_path).state_payload()["input_rules"]

        assert rules["allowed_chats"] == {"kind": "word", "trim": True, "pattern": CHAT_ID_PATTERN}
        assert rules["admin_users"] == rules["allowed_private_users"] == {
            "kind": "word", "trim": True, "pattern": OPEN_ID_PATTERN,
        }

    def test_shared_keys_fall_back_to_the_global_file(self, tmp_path: Path) -> None:
        _write(tmp_path / "config/features.yaml", "trigger:\n  cooldown:\n    per_group_sec: 7\n")
        config = new_live_config(tmp_path)
        values, sources = config.resolved()

        assert (values["cooldown_group_sec"], sources["cooldown_group_sec"]) == (7.0, SOURCE_GLOBAL)
        assert sources["admin_users"] == SOURCE_DEFAULT

        config.save(config.document_from({"cooldown_group_sec": 3.0}))
        values, sources = config.resolved()
        assert (values["cooldown_group_sec"], sources["cooldown_group_sec"]) == (3.0, SOURCE_PLATFORM)

    def test_the_trigger_policy_can_be_assembled_from_it(self, tmp_path: Path) -> None:
        _write(tmp_path / "config/feishu.yaml", "trigger:\n  signals: {name: true}\n  name: {words: [咪啪]}\n")
        config = TriggerConfig.from_live(new_live_config(tmp_path).live)

        assert config.at and config.reply and config.name and config.name_words == ("咪啪",)
        assert not config.all_messages and not config.llm_intent

    def test_a_slash_triggers_but_is_never_stripped(self, tmp_path: Path) -> None:
        live = new_live_config(tmp_path).live

        assert "/" in live.trigger_prefixes and "／" in live.trigger_prefixes
        assert live.trigger_prefixes_strippable == ("!", "！")

    def test_no_key_reads_an_environment_variable(self) -> None:
        """实例两个渠道共用一份 .env，飞书的开关要是认了环境变量，就分不清那一行是写给谁的。"""
        assert [key.name for key in LIVE_KEYS if key.env or key.derive_default is not None] == []

    def test_every_key_can_be_written_to_the_platform_file(self) -> None:
        assert [key.name for key in LIVE_KEYS if LAYER_PLATFORM not in key.layers] == []


class TestConsolePage:
    def test_the_registry_hook_serves_the_layout(self) -> None:
        assert platform_hook(FEISHU, HOOK_CONSOLE_SCHEMA) is console_layout

    def test_it_builds(self) -> None:
        schema = console_layout.schema()

        assert [part["id"] for part in schema["sections"]] == [
            "channels", "trigger", "permissions", "input", "output", "interaction", "sticker", "link",
        ]

    def test_only_the_legacy_mode_and_the_capability_grants_go_without_a_control(self) -> None:
        # 档位由能力清单那个组件按适配器公布的清单画，键自己不带控件。
        grants = {grant_name(cap.key) for cap in CAPABILITIES}

        assert {key.name for key in LIVE_KEYS if key.ui is None} == {"group_trigger"} | grants

    def test_every_key_with_a_control_is_placed_exactly_once(self) -> None:
        placed = Counter(cs.field_keys(console_layout.SECTIONS))

        assert {name for name, count in placed.items() if count > 1} == set()
        assert set(placed) == {key.name for key in LIVE_KEYS if key.ui is not None}

    def test_every_key_falls_under_some_section(self) -> None:
        claimed = [path for part in console_layout.SECTIONS for path in part.paths]

        assert [key.name for key in LIVE_KEYS if not cs.covers(claimed, key.path)] == []

    def test_no_section_claims_a_path_nobody_reads(self) -> None:
        """认领了没人读的配置段，那一段里手写的键会被算成这个分区的待应用。"""
        paths = [key.path for key in LIVE_KEYS]
        idle = [
            claim for part in console_layout.SECTIONS for claim in part.paths
            if not any(cs.covers((claim,), path) for path in paths)
        ]

        assert idle == []

    def test_shared_keys_look_the_same_as_on_the_global_page(self) -> None:
        feishu = console_layout.schema()["fields"]
        shared = features.schema()["fields"]
        common = feishu.keys() & shared.keys()

        assert common and {name: feishu[name] for name in common} == {name: shared[name] for name in common}

    def test_id_lists_are_edited_as_words(self) -> None:
        """号码表控件只收数字，open_id 和 chat_id 是字符串。"""
        fields = console_layout.schema()["fields"]

        assert {fields[name]["kind"] for name in ("allowed_chats", "allowed_private_users", "admin_users")} == {"words"}

    def test_the_frontend_draws_only_what_cannot_be_a_field(self) -> None:
        # 试听、能力档位、排队实况：每多一个都要前端的飞书页跟着登记组件，漏了那一块就是空的。
        names = {
            node.name for part in console_layout.SECTIONS for node in cs.walk(part.nodes) if isinstance(node, cs.Custom)
        }

        assert names == {"audition", "capabilities", "queueFacts"}
