"""一个实例接几个渠道时的建实例、加渠道和 root 侧脚本。

账号写在 .env 里的平台（飞书的 App ID）没有登录这一步：建实例时照填的写进 .env，supervisor 启动时照 .env 记进清单。
部署脚本按 tests/test_rt_provisioning.py 的路子：静态检查，加上把内嵌的 bash、Python 抠出来真跑。
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config_layout  # noqa: E402
from platforms.builtin import FEISHU, QQ_NAPCAT  # noqa: E402
from platforms.descriptor import PlatformDescriptor  # noqa: E402
from platforms.registry import PLATFORM_ENV, declared_account  # noqa: E402
from supervisor import instances, provisioning  # noqa: E402
from supervisor.instances import instances_file, load_instances, record_platforms, save_instance  # noqa: E402

DEPLOY = _ROOT / "deploy"
SYSTEMD = DEPLOY / "systemd"
PROVISION = DEPLOY / "provision_instance.sh"
INSTALLER = DEPLOY / "install_provision.sh"
BOOTSTRAP = DEPLOY / "bootstrap.sh"
DEPLOY_SCRIPT = DEPLOY / "deploy.sh"
NEW_INSTANCE = DEPLOY / "new_instance.sh"
ADD_CHANNEL = DEPLOY / "add_channel.sh"
_BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(_BASH is None, reason="没有 bash")
needs_posix_modes = pytest.mark.skipif(os.name == "nt", reason="Windows 没有属主读写位")

APP_ID = "cli_a1b2c3d4e5f6"
OTHER_APP_ID = "cli_ffffeeeedddd"
# 序号 1 的实例照端口表落在这几个口上。
QQ_LINES = [
    "HOST=0.0.0.0",
    "PORT=8090",
    "ONEBOT_FORWARD_BRIDGE_PORT=8779",
    "NAPCAT_WEBUI_URL=http://127.0.0.1:6199",
]


def _code(path: Path) -> list[str]:
    """去掉注释和空行的正文：写在解释里的词不算。"""
    return [
        line.strip() for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def _function(path: Path, name: str) -> str:
    """脚本里一个 shell 函数的完整定义，顶格的右花括号收尾。"""
    lines = path.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith(f"{name}() {{"))
    end = next(i for i in range(start, len(lines)) if lines[i] == "}")
    return "\n".join(lines[start:end + 1]) + "\n"


def _one_liner(path: Path, name: str) -> str:
    """写在一行里的 shell 函数。"""
    return next(
        line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(f"{name}() {{")
    ) + "\n"


def _heredoc(path: Path, marker: str, contains: str) -> str:
    body, blocks = "", []
    for line in path.read_text(encoding="utf-8").splitlines():
        if body and line.strip() == marker:
            blocks.append(body)
            body = ""
        elif body:
            body += line + "\n"
        elif line.rstrip().endswith(f"<<'{marker}'"):
            body = "\n"
    return next(block for block in blocks if contains in block)


def _bash(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(_BASH), "-c", "set -euo pipefail\n" + script],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "kazebot-data"
    root.mkdir()
    monkeypatch.setenv(config_layout.INSTANCES_FILE_ENV, str(root / "instances.yaml"))
    monkeypatch.delenv("CLONOTH_URL_PREFIX", raising=False)
    monkeypatch.setattr(instances, "port_in_use", lambda *_args, **_kwargs: False)
    main = tmp_path / "workspace"
    main.mkdir()
    return main


def _extra_instance(workspace: Path, env: str, *, accounts: dict[str, str] | None = None) -> Path:
    """清单里登记一个序号 1 的多开实例 koki，连同它的 .env；返回它的工作区。"""
    save_instance(workspace, instance_id="rong", label="主号", idx=0, accounts={"qq": "1000000001"})
    save_instance(workspace, instance_id="koki", label="小号", idx=1, accounts=accounts or {"qq": "1000000002"})
    home = provisioning.data_root(workspace) / "koki"
    home.mkdir()
    (home / ".env").write_text(env, encoding="utf-8")
    return home


def _env_lines(home: Path) -> list[str]:
    return (home / ".env").read_text(encoding="utf-8").splitlines()


QQ_ENV = "# 实例 koki (小号)\nCLONOTH_PLATFORM=qq\nCLONOTH_PORT=8775\nPORT=8090\nONEBOT_ACCESS_TOKEN=abc123\n"


# ---------------------------------------------------------------------------
#  账号写在哪
# ---------------------------------------------------------------------------

class TestWhereAnAccountLives:
    def test_feishu_names_the_app_id_and_qq_names_nothing(self) -> None:
        # QQ 的号登录之后才知道；飞书接的是哪个应用，建实例那一刻就定了。
        assert FEISHU.account_env == "FEISHU_APP_ID"
        assert QQ_NAPCAT.account_env == ""

    def test_the_account_variable_must_be_instance_identity(self) -> None:
        # 没列进 instance_env 的话，共享组会把一个实例的账号连同配置抄给组里别的实例。
        with pytest.raises(ValueError, match="account env must be one of its instance env names"):
            PlatformDescriptor(id="x", display_name="X", short_name="X", instance_env=("X_PORT",), account_env="X_APP")

    def test_a_platform_may_declare_one(self) -> None:
        platform = PlatformDescriptor(
            id="x", display_name="X", short_name="X", instance_env=("X_APP", "X_PORT"), account_env="X_APP",
        )

        assert platform.account_env == "X_APP"

    def test_the_declared_account_is_read_from_the_env(self) -> None:
        assert declared_account(FEISHU, {"FEISHU_APP_ID": f"  {APP_ID}  "}) == APP_ID

    @pytest.mark.parametrize("environ", [{}, {"FEISHU_APP_ID": ""}, {"FEISHU_APP_ID": "not an id"}, {"FEISHU_APP_ID": "a/b"}])
    def test_a_missing_or_malformed_account_is_no_account(self, environ: dict[str, str]) -> None:
        # 不合形状的值记进清单，别的实例就会被一个不存在的账号拦住。
        assert declared_account(FEISHU, environ) == ""

    def test_a_platform_that_logs_in_has_nothing_to_declare(self) -> None:
        assert declared_account(QQ_NAPCAT, {"FEISHU_APP_ID": APP_ID, "PORT": "8080"}) == ""


# ---------------------------------------------------------------------------
#  新实例的 .env
# ---------------------------------------------------------------------------

class TestTheEnvOfANewInstance:
    def _body(self, workspace: Path, monkeypatch: pytest.MonkeyPatch, accounts: dict[str, str]) -> list[str]:
        monkeypatch.setattr(provisioning, "allocate_index", lambda *_a, **_k: 1)
        plan = provisioning.plan_instance(workspace, instance_id="koki", label="", accounts=accounts)
        return provisioning._env_body(plan).splitlines()

    def test_a_feishu_instance_gets_the_app_id_it_was_opened_with(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        lines = self._body(workspace, monkeypatch, {"feishu": APP_ID})

        assert lines[1] == "CLONOTH_PLATFORM=feishu"
        assert f"FEISHU_APP_ID={APP_ID}" in lines

    def test_an_app_id_left_for_later_still_gets_its_line(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 留一行空的：人打开 .env 就知道该填哪个变量。
        assert "FEISHU_APP_ID=" in self._body(workspace, monkeypatch, {"feishu": ""})

    def test_a_feishu_only_instance_carries_no_qq_lines(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        lines = self._body(workspace, monkeypatch, {"feishu": APP_ID})

        assert not [line for line in lines if line.startswith(("PORT=", "HOST=", "NAPCAT_", "ONEBOT_"))]

    def test_an_instance_on_both_channels_gets_both_sets_in_the_declared_order(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        lines = self._body(workspace, monkeypatch, {"qq": "1000000002", "feishu": APP_ID})

        assert lines[1] == "CLONOTH_PLATFORM=qq,feishu"
        assert all(line in lines for line in QQ_LINES)
        assert lines.index("PORT=8090") < lines.index(f"FEISHU_APP_ID={APP_ID}")
        # 挂载前缀仍然排在各平台的行之后。
        assert lines[-1] == "CLONOTH_URL_PREFIX=i/koki"

    def test_the_qq_number_is_not_written_into_the_env(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # QQ 的号扫码之后才算数，写进 .env 只会留下一个没人读的值。
        lines = self._body(workspace, monkeypatch, {"qq": "1000000002"})

        assert not [line for line in lines if "1000000002" in line]

    def test_a_malformed_app_id_is_refused_before_anything_is_planned(self, workspace: Path) -> None:
        with pytest.raises(provisioning.ProvisionError, match="账号写法不对"):
            provisioning.plan_instance(workspace, instance_id="koki", label="", accounts={"feishu": "cli a1"})

    def test_an_app_another_instance_holds_is_refused(self, workspace: Path) -> None:
        # 同一个应用两个实例一起连，飞书把消息随机分给其中一个。
        save_instance(workspace, instance_id="rong", label="主号", idx=0, accounts={"qq": "1000000001", "feishu": APP_ID})

        with pytest.raises(provisioning.ProvisionError, match="已经归实例 主号 管了"):
            provisioning.plan_instance(workspace, instance_id="koki", label="", accounts={"feishu": APP_ID})


# ---------------------------------------------------------------------------
#  启动时的上报
# ---------------------------------------------------------------------------

class TestTheStartupReport:
    def test_an_account_declared_in_the_env_lands_on_the_roster(self, workspace: Path) -> None:
        # 飞书没有登录这一步，没人替它调 record_account；不在这里记，清单里它永远是「还没配」。
        save_instance(workspace, instance_id="koki", label="小号", idx=1, accounts={"qq": "1000000002"})

        changed = record_platforms(
            workspace, prefix="/i/koki", platform_ids=["qq", "feishu"], declared={"qq": "", "feishu": APP_ID},
        )

        assert changed is True
        assert load_instances(workspace)[0]["accounts"] == {"qq": "1000000002", "feishu": APP_ID}

    def test_a_changed_app_id_replaces_the_recorded_one(self, workspace: Path) -> None:
        save_instance(workspace, instance_id="koki", label="小号", idx=1, accounts={"feishu": OTHER_APP_ID})

        record_platforms(workspace, prefix="/i/koki", platform_ids=["feishu"], declared={"feishu": APP_ID})

        assert load_instances(workspace)[0]["accounts"] == {"feishu": APP_ID}

    def test_an_empty_declaration_keeps_what_was_recorded(self, workspace: Path) -> None:
        # .env 里那行被人删了或写歪了：清单里记着的号还是比空着有用。
        save_instance(workspace, instance_id="koki", label="小号", idx=1, accounts={"feishu": APP_ID})

        assert record_platforms(workspace, prefix="/i/koki", platform_ids=["feishu"], declared={"feishu": ""}) is False
        assert load_instances(workspace)[0]["accounts"] == {"feishu": APP_ID}

    def test_an_account_for_a_channel_that_is_not_running_is_ignored(self, workspace: Path) -> None:
        save_instance(workspace, instance_id="koki", label="小号", idx=1, accounts={"qq": "1000000002"})

        record_platforms(workspace, prefix="/i/koki", platform_ids=["qq"], declared={"feishu": APP_ID})

        assert load_instances(workspace)[0]["accounts"] == {"qq": "1000000002"}

    def test_the_same_report_again_does_not_rewrite(self, workspace: Path) -> None:
        save_instance(workspace, instance_id="koki", label="小号", idx=1, accounts={"qq": "1000000002", "feishu": APP_ID})
        before = instances_file(workspace).read_bytes()

        changed = record_platforms(
            workspace, prefix="/i/koki", platform_ids=["qq", "feishu"], declared={"qq": "", "feishu": APP_ID},
        )

        assert changed is False
        assert instances_file(workspace).read_bytes() == before


# ---------------------------------------------------------------------------
#  给已有实例加渠道
# ---------------------------------------------------------------------------

class TestAddingAChannel:
    def test_the_env_declares_the_new_channel_and_gets_its_account(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV)

        added = provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=f" {APP_ID} ")

        assert (added.instance_id, added.idx, added.workspace, added.channels) == ("koki", 1, home, ("qq", "feishu"))
        lines = _env_lines(home)
        assert "CLONOTH_PLATFORM=qq,feishu" in lines
        assert f"FEISHU_APP_ID={APP_ID}" in lines

    def test_what_an_instance_declares_can_be_read_without_changing_it(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV)
        before = (home / ".env").read_bytes()

        assert provisioning.declared_channels(workspace, instance_id="koki") == ("qq",)
        assert (home / ".env").read_bytes() == before

    def test_the_added_channel_is_declared_from_then_on(self, workspace: Path) -> None:
        _extra_instance(workspace, QQ_ENV)

        provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        assert provisioning.declared_channels(workspace, instance_id="koki") == ("qq", "feishu")

    def test_an_env_that_declares_nothing_reads_as_qq(self, workspace: Path) -> None:
        _extra_instance(workspace, "CLONOTH_PORT=8775\nPORT=8090\n")

        assert provisioning.declared_channels(workspace, instance_id="koki") == ("qq",)

    def test_an_instance_off_the_roster_has_nothing_to_read(self, workspace: Path) -> None:
        _extra_instance(workspace, QQ_ENV)

        with pytest.raises(provisioning.ProvisionError, match="不在清单里"):
            provisioning.declared_channels(workspace, instance_id="yu")

    def test_lines_that_were_already_there_stay_as_they_were(self, workspace: Path) -> None:
        # 协议端和平台进程正照着这些端口和令牌连着，换掉就是把在跑的渠道打断。
        home = _extra_instance(workspace, QQ_ENV)

        provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        lines = _env_lines(home)
        assert lines[0] == "# 实例 koki (小号)"
        assert all(line in lines for line in ("CLONOTH_PORT=8775", "PORT=8090", "ONEBOT_ACCESS_TOKEN=abc123"))

    def test_adding_it_twice_changes_nothing_the_second_time(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV)
        provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)
        before = (home / ".env").read_bytes()

        added = provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        assert added.channels == ("qq", "feishu")
        assert (home / ".env").read_bytes() == before

    def test_an_env_from_before_platforms_were_declared_counts_as_qq(self, workspace: Path) -> None:
        home = _extra_instance(workspace, "CLONOTH_PORT=8775\nPORT=8090\n")

        added = provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        assert added.channels == ("qq", "feishu")
        assert "CLONOTH_PLATFORM=qq,feishu" in _env_lines(home)

    def test_the_channel_can_be_named_by_its_alias(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV)

        provisioning.add_channel(workspace, instance_id="koki", platform="Lark", account=APP_ID)

        assert "CLONOTH_PLATFORM=qq,feishu" in _env_lines(home)

    def test_without_an_account_the_one_in_the_env_is_kept(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV + f"FEISHU_APP_ID={APP_ID}\n")

        provisioning.add_channel(workspace, instance_id="koki", platform="feishu")

        assert f"FEISHU_APP_ID={APP_ID}" in _env_lines(home)

    def test_without_an_account_anywhere_the_line_is_left_to_fill_in(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV)

        provisioning.add_channel(workspace, instance_id="koki", platform="feishu")

        assert "FEISHU_APP_ID=" in _env_lines(home)

    def test_a_given_account_replaces_the_one_in_the_env(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV + f"FEISHU_APP_ID={OTHER_APP_ID}\n")

        provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        lines = _env_lines(home)
        assert f"FEISHU_APP_ID={APP_ID}" in lines and f"FEISHU_APP_ID={OTHER_APP_ID}" not in lines

    def test_an_app_another_instance_holds_is_refused_and_nothing_is_written(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV)
        save_instance(workspace, instance_id="rong", label="主号", idx=0, accounts={"qq": "1000000001", "feishu": APP_ID})

        with pytest.raises(provisioning.ProvisionError, match="已经归实例 主号 管了"):
            provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        assert (home / ".env").read_text(encoding="utf-8") == QQ_ENV

    def test_the_account_it_already_holds_is_not_somebody_else(self, workspace: Path) -> None:
        home = _extra_instance(workspace, QQ_ENV, accounts={"qq": "1000000002", "feishu": APP_ID})

        provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        assert f"FEISHU_APP_ID={APP_ID}" in _env_lines(home)

    def test_qq_can_be_added_to_a_feishu_only_instance(self, workspace: Path) -> None:
        home = _extra_instance(
            workspace, f"CLONOTH_PLATFORM=feishu\nCLONOTH_PORT=8775\nFEISHU_APP_ID={APP_ID}\n", accounts={"feishu": APP_ID},
        )

        added = provisioning.add_channel(workspace, instance_id="koki", platform="qq")

        lines = _env_lines(home)
        assert added.channels == ("feishu", "qq")
        assert "CLONOTH_PLATFORM=feishu,qq" in lines
        # 端口按这个实例的序号给，和建实例时写的是同一组。
        assert all(line in lines for line in QQ_LINES)
        token = next(line for line in lines if line.startswith("ONEBOT_ACCESS_TOKEN="))
        assert len(token.removeprefix("ONEBOT_ACCESS_TOKEN=")) == 48
        assert f"FEISHU_APP_ID={APP_ID}" in lines

    def test_the_main_instance_is_edited_in_its_own_workspace(self, workspace: Path) -> None:
        save_instance(workspace, instance_id="rong", label="主号", idx=0, accounts={"qq": "1000000001"})
        (workspace / ".env").write_text("CLONOTH_PLATFORM=qq\nPORT=8080\n", encoding="utf-8")

        added = provisioning.add_channel(workspace, instance_id="rong", platform="feishu", account=APP_ID)

        assert (added.idx, added.workspace) == (0, workspace)
        assert _env_lines(workspace) == ["CLONOTH_PLATFORM=qq,feishu", "PORT=8080", f"FEISHU_APP_ID={APP_ID}"]

    def test_a_single_instance_deployment_has_no_roster_to_look_in(self, workspace: Path) -> None:
        # 没启用多开就没有清单，代码目录里就这一个实例，名字写什么都是它。
        (workspace / ".env").write_text("CLONOTH_PLATFORM=qq\n", encoding="utf-8")

        added = provisioning.add_channel(workspace, instance_id="whatever", platform="feishu", account=APP_ID)

        assert (added.idx, added.workspace, added.channels) == (0, workspace, ("qq", "feishu"))
        assert not instances_file(workspace).exists()

    def test_a_name_that_is_not_on_the_roster_is_refused(self, workspace: Path) -> None:
        _extra_instance(workspace, QQ_ENV)

        with pytest.raises(provisioning.ProvisionError, match="yu 不在清单里"):
            provisioning.add_channel(workspace, instance_id="yu", platform="feishu", account=APP_ID)

    def test_an_instance_whose_workspace_is_gone_is_refused(self, workspace: Path) -> None:
        save_instance(workspace, instance_id="rong", label="主号", idx=0)
        save_instance(workspace, instance_id="koki", label="小号", idx=1)

        with pytest.raises(provisioning.ProvisionError, match="还没建好"):
            provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

    @pytest.mark.parametrize(("platform", "account", "reason"), [
        ("telegram", "", "不认识的平台"),
        ("feishu", "cli a1", "账号写法不对"),
        ("qq", "abc", "账号写法不对"),
    ])
    def test_a_bad_request_is_refused_before_the_env_is_touched(
        self, workspace: Path, platform: str, account: str, reason: str,
    ) -> None:
        home = _extra_instance(workspace, QQ_ENV)

        with pytest.raises(provisioning.ProvisionError, match=reason):
            provisioning.add_channel(workspace, instance_id="koki", platform=platform, account=account)

        assert (home / ".env").read_text(encoding="utf-8") == QQ_ENV

    def test_an_unreadable_roster_stops_it(self, workspace: Path) -> None:
        # 当成没有清单的话，改的就成了代码目录里主实例的 .env。
        (workspace / ".env").write_text("CLONOTH_PLATFORM=qq\n", encoding="utf-8")
        instances_file(workspace).write_text("instances: [ this is: not: valid\n", encoding="utf-8")

        with pytest.raises(provisioning.RosterUnreadable):
            provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        assert _env_lines(workspace) == ["CLONOTH_PLATFORM=qq"]

    @needs_posix_modes
    def test_the_env_stays_owner_only(self, workspace: Path) -> None:
        # 里面有连接令牌：换一个文件顶上去的写法不能顺手把权限放回 umask 给的那一档。
        home = _extra_instance(workspace, QQ_ENV)
        os.chmod(home / ".env", 0o600)

        provisioning.add_channel(workspace, instance_id="koki", platform="feishu", account=APP_ID)

        assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600


# ---------------------------------------------------------------------------
#  root 侧按渠道搭
# ---------------------------------------------------------------------------

@needs_bash
class TestTheRootSideReadsTheChannels:
    def _read(self, tmp_path: Path, env: str) -> subprocess.CompletedProcess[str]:
        (tmp_path / ".env").write_text(env, encoding="utf-8")
        return _bash(
            f'WS="{tmp_path.as_posix()}"\n'
            'fail() { echo "FAIL: $*"; exit 1; }\n'
            + _function(PROVISION, "read_channels")
            + 'read_channels\necho "CHANNELS=$CHANNELS"\n'
        )

    @pytest.mark.parametrize(("env", "channels"), [
        ("CLONOTH_PLATFORM=qq\n", "qq"),
        ("CLONOTH_PLATFORM=feishu\n", "feishu"),
        ("CLONOTH_PORT=8775\nCLONOTH_PLATFORM=qq,feishu\n", "qq,feishu"),
        ('CLONOTH_PLATFORM="feishu,qq"\r\n', "feishu,qq"),
        # 没有这一行的实例跑的是 QQ。
        ("CLONOTH_PORT=8775\n", "qq"),
    ])
    def test_the_declared_channels_are_read_in_order(self, tmp_path: Path, env: str, channels: str) -> None:
        done = self._read(tmp_path, env)

        assert done.returncode == 0, done.stdout + done.stderr
        assert done.stdout.strip() == f"CHANNELS={channels}"

    @pytest.mark.parametrize(("env", "reason"), [
        ("CLONOTH_PLATFORM=telegram\n", "实例声明接 telegram，root 侧还没有这个渠道的建实例流程"),
        ("CLONOTH_PLATFORM=qq,telegram\n", "实例声明接 telegram，root 侧还没有这个渠道的建实例流程"),
        ("CLONOTH_PLATFORM=qq, feishu\n", "CLONOTH_PLATFORM 的值不合形状"),
        ("CLONOTH_PLATFORM=qq;id\n", "CLONOTH_PLATFORM 的值不合形状"),
        ("CLONOTH_PLATFORM=$(id)\n", "CLONOTH_PLATFORM 的值不合形状"),
        ("CLONOTH_PLATFORM=QQ\n", "CLONOTH_PLATFORM 的值不合形状"),
    ])
    def test_anything_it_cannot_build_stops_before_half_an_instance_exists(
        self, tmp_path: Path, env: str, reason: str,
    ) -> None:
        # .env 归 kazebot 写，到了 root 手里只能当数据看：认不出的值一律拦下，不拿去拼命令。
        done = self._read(tmp_path, env)

        assert done.returncode == 1
        assert reason in done.stdout

    def _units(self, channels: str) -> tuple[list[str], list[str]]:
        done = _bash(
            f'INSTANCE=koki\nCHANNELS="{channels}"\n'
            + _one_liner(PROVISION, "has_channel")
            + _function(PROVISION, "plan_units")
            + 'plan_units\nprintf "%s\\n" "${TEMPLATES[*]}" "${STARTED[*]}"\n'
        )
        assert done.returncode == 0, done.stderr
        templates, started = done.stdout.splitlines()
        return templates.split(), started.split()

    def test_a_qq_instance_gets_the_qq_adapter_and_its_account_trigger(self) -> None:
        templates, started = self._units("qq")

        assert templates == [
            "kazebot@.service", "kazebot-cleanup@.service", "kazebot-cleanup@.timer",
            "kazebot-qq@.service", "napcat-account@.path", "napcat-account@.service",
        ]
        assert started == [
            "kazebot@koki.service", "kazebot-cleanup@koki.timer", "kazebot-qq@koki.service", "napcat-account@koki.path",
        ]

    def test_a_feishu_only_instance_gets_nothing_of_the_qq_side(self) -> None:
        # 给它装上 QQ 适配单元，那个进程会以 78 退出并在 systemd 里留下一条失败的记录。
        templates, started = self._units("feishu")

        assert templates == ["kazebot@.service", "kazebot-cleanup@.service", "kazebot-cleanup@.timer", "kazebot-feishu@.service"]
        assert started == ["kazebot@koki.service", "kazebot-cleanup@koki.timer", "kazebot-feishu@koki.service"]

    def test_an_instance_on_both_gets_both_adapters(self) -> None:
        _templates, started = self._units("qq,feishu")

        assert {"kazebot-qq@koki.service", "kazebot-feishu@koki.service"} <= set(started)

    def test_a_channel_name_does_not_match_inside_another(self) -> None:
        done = _bash(
            'CHANNELS="qqx,feishu2"\n' + _one_liner(PROVISION, "has_channel")
            + 'has_channel qq && echo qq; has_channel feishu && echo feishu; echo end\n'
        )

        assert done.stdout.split() == ["end"]

    def test_stopping_skips_units_whose_template_was_never_installed(self, tmp_path: Path) -> None:
        units = tmp_path / "units"
        units.mkdir()
        for name in ("kazebot@.service", "kazebot-cleanup@.timer"):
            (units / name).write_text("", encoding="utf-8")
        done = _bash(
            # 换成同名函数：这段绝不能碰到真的 systemctl。
            'systemctl() { echo "systemctl $*"; }\n'
            f'UNIT_DIR="{units.as_posix()}"\nLOG="{(tmp_path / "log").as_posix()}"\n'
            + _function(PROVISION, "stop_unit")
            + 'for unit in kazebot@koki.service kazebot-feishu@koki.service kazebot-cleanup@koki.timer; do stop_unit "$unit"; done\n'
        )

        assert done.returncode == 0, done.stderr
        assert done.stdout.splitlines() == [
            "systemctl disable --now kazebot@koki.service",
            "systemctl disable --now kazebot-cleanup@koki.timer",
        ]

    def _feishu_adapter(self, alive_for: int) -> tuple[str, int, int]:
        """适配进程前 alive_for 次被问到时还活着：结论、问了几次、等几秒算数。"""
        settle = next(line for line in _code(PROVISION) if line.startswith("FEISHU_SETTLE_SEC="))
        done = _bash(
            # 换成同名函数：这段绝不能碰到真的 systemctl，也不真的等。
            "asked=0\n"
            f'systemctl() {{ asked=$((asked + 1)); [ "$asked" -le {alive_for} ]; }}\n'
            "sleep() { :; }\n"
            f"INSTANCE=koki\n{settle}\n"
            + _function(PROVISION, "feishu_adapter_stays_up")
            + 'if feishu_adapter_stays_up; then echo "up $asked"; else echo "down $asked"; fi\n'
        )
        assert done.returncode == 0, done.stderr
        verdict, asked = done.stdout.split()
        return verdict, int(asked), int(settle.split("=", 1)[1])

    def test_a_feishu_adapter_still_running_after_the_wait_counts_as_up(self) -> None:
        verdict, asked, settle = self._feishu_adapter(alive_for=1000)

        assert (verdict, asked) == ("up", settle + 1)

    def test_a_feishu_adapter_that_quits_over_its_credentials_counts_as_down(self) -> None:
        # 凭证没配的适配进程头一两秒看着是好的。
        verdict, asked, settle = self._feishu_adapter(alive_for=2)

        assert (verdict, asked) == ("down", 3) and asked <= settle


class TestTheRootScript:
    def test_creating_installs_and_starts_exactly_what_was_planned(self) -> None:
        create = _function(PROVISION, "do_create")

        assert "read_channels" in create and "plan_units" in create
        assert 'install -m 0644 -o root -g root "$UNITS/$unit" "$UNIT_DIR/"' in create
        assert 'systemctl enable --now "${STARTED[@]}"' in create

    def test_a_template_missing_from_the_root_owned_copies_stops_the_build(self) -> None:
        # 旧版 install_provision.sh 装出来的机器上没有飞书那份模板：说清要重装，别装出半个实例。
        create = _function(PROVISION, "do_create")

        assert '[ -f "$UNITS/$unit" ] || fail "$UNITS 里没有 $unit，重跑一遍 install_provision.sh"' in create

    def test_the_container_is_only_made_for_an_instance_on_qq(self) -> None:
        create = _function(PROVISION, "do_create")

        assert "if has_channel qq; then\n    create_napcat\n  fi" in create
        assert "docker " not in create
        assert "napcat_run " in _function(PROVISION, "create_napcat")

    def test_an_instance_that_already_has_its_container_never_needs_an_image(self) -> None:
        # 回来补飞书的 QQ 实例，容器停着、镜像定不下来都不该拦住它：镜像只有新建容器才用得上。
        kept, built = _function(PROVISION, "create_napcat").split("\n  else\n", 1)

        assert "已存在，跳过创建" in kept and "napcat_image" not in kept and "docker " not in kept.split("跳过创建", 1)[1]
        assert 'image="$(napcat_image)"' in built
        assert built.index('image="$(napcat_image)"') < built.index("napcat_run ")

    def test_creating_lets_the_feishu_adapter_settle_before_judging_it(self) -> None:
        create = _function(PROVISION, "do_create")

        assert "if feishu_adapter_stays_up; then" in create and "is-active" not in create

    def test_removing_stops_the_feishu_adapter_too(self) -> None:
        remove = _function(PROVISION, "do_remove")

        assert '"kazebot-feishu@$INSTANCE.service"' in remove.split("stop_unit", 1)[0]

    def test_the_root_side_never_reads_the_app_secret(self) -> None:
        # 它只告诉人该往哪写；密钥用不着经 root 的手。
        code = "\n".join(_code(PROVISION))

        assert "FEISHU_APP_SECRET" not in code.replace("App Secret 写进 FEISHU_APP_SECRET", "")
        assert "env_get FEISHU" not in code and "env_opt FEISHU" not in code


# ---------------------------------------------------------------------------
#  飞书适配单元
# ---------------------------------------------------------------------------

class TestTheFeishuUnits:
    @staticmethod
    def _shape(unit: str) -> list[str]:
        return [line for line in _code(SYSTEMD / unit) if not line.startswith(("Description=", "ExecStart="))]

    @pytest.mark.parametrize(("qq", "feishu"), [
        ("kazebot-qq.service", "kazebot-feishu.service"),
        ("kazebot-qq@.service", "kazebot-feishu@.service"),
    ])
    def test_it_differs_from_the_qq_adapter_only_in_what_it_runs(self, qq: str, feishu: str) -> None:
        # 沙箱、数据根、共享目录的权限两边要一样：漏一行就是飞书这边打不开表情包库，或者认不出共享配置。
        assert self._shape(feishu) == self._shape(qq)

    @pytest.mark.parametrize(("unit", "command"), [
        ("kazebot-feishu.service", "ExecStart=/opt/kazebot/.venv/bin/python feishu_bot.py"),
        ("kazebot-feishu@.service", "ExecStart=/opt/kazebot/.venv/bin/python /opt/kazebot/feishu_bot.py"),
    ])
    def test_it_runs_the_feishu_entry_point(self, unit: str, command: str) -> None:
        assert command in _code(SYSTEMD / unit)

    @pytest.mark.parametrize(("unit", "supervisor"), [
        ("kazebot-feishu.service", "kazebot.service"),
        ("kazebot-feishu@.service", "kazebot@%i.service"),
    ])
    def test_it_goes_down_and_comes_back_with_its_supervisor(self, unit: str, supervisor: str) -> None:
        # 重启 supervisor 才认得出新加的渠道，适配进程得跟着一起重启。
        code = _code(SYSTEMD / unit)

        assert f"BindsTo={supervisor}" in code
        assert any(line.startswith("After=") and supervisor in line for line in code)

    @pytest.mark.parametrize("unit", ["kazebot-feishu.service", "kazebot-feishu@.service"])
    def test_it_stays_down_when_the_credentials_are_wrong(self, unit: str) -> None:
        assert "RestartPreventExitStatus=78" in _code(SYSTEMD / unit)

    def test_the_entry_point_is_the_one_the_platform_declares(self) -> None:
        assert FEISHU.entrypoints == ("feishu_bot.py",)
        assert (_ROOT / "feishu_bot.py").is_file()


class TestInstallingTheFeishuUnits:
    def test_the_installer_keeps_a_root_owned_copy_of_the_template(self) -> None:
        code = _code(INSTALLER)
        template = code.index('"$REPO/deploy/systemd/kazebot-feishu@.service" \\')

        assert template < code.index('"$LIB/units/"')

    def test_the_installer_lays_the_main_unit_down_without_enabling_it(self) -> None:
        # 接不接飞书是 add_channel.sh 的事：装机就启用，没配凭证的机器上平白多一个失败的单元。
        code = _code(INSTALLER)

        assert 'install -m 0644 -o root -g root "$REPO/deploy/systemd/kazebot-feishu.service" /etc/systemd/system/' in code
        assert not [line for line in code if "systemctl" in line and "kazebot-feishu" in line]

    def test_the_installer_gives_every_main_adapter_the_same_drop_ins(self) -> None:
        code = _code(INSTALLER)
        loop = code.index("for adapter in kazebot-qq kazebot-feishu; do")
        end = code.index("done", loop)

        body = code[loop:end]
        for name in ("10-stickers.conf", "20-shared-config.conf", "10-instances.conf"):
            assert f'cat >"/etc/systemd/system/$adapter.service.d/{name}" <<EOF' in body

    def test_bootstrap_lays_the_main_unit_down_without_enabling_it(self) -> None:
        code = _code(BOOTSTRAP)

        assert '"$REPO/deploy/systemd/kazebot-feishu.service" \\' in code
        assert not [line for line in code if "systemctl" in line and "kazebot-feishu" in line]

    def test_deploy_reports_the_feishu_adapter_with_the_other_processes(self) -> None:
        line = next(line for line in _code(DEPLOY_SCRIPT) if line.startswith("pgrep -af"))

        assert "python bot.py" in line and "python feishu_bot.py" in line


# ---------------------------------------------------------------------------
#  命令行入口
# ---------------------------------------------------------------------------

@needs_bash
class TestNamingChannelsOnTheCommandLine:
    def _parse(self, instance: str, *args: str) -> subprocess.CompletedProcess[str]:
        quoted = " ".join(f"'{arg}'" for arg in args)
        return _bash(
            f"INSTANCE='{instance}'\n"
            + _one_liner(NEW_INSTANCE, "usage")
            + _function(NEW_INSTANCE, "parse_channels")
            + f'parse_channels {quoted}\nprintf "%s\\n" "${{CHANNELS[@]}}"\n'
        )

    @pytest.mark.parametrize(("instance", "args", "channels"), [
        ("koki", [], ["qq="]),
        ("koki", ["1000000002"], ["qq=1000000002"]),
        ("koki", ["1000000002", f"feishu={APP_ID}"], ["qq=1000000002", f"feishu={APP_ID}"]),
        ("koki", [f"feishu={APP_ID}"], [f"feishu={APP_ID}"]),
        ("koki", ["feishu="], ["feishu="]),
        ("koki", ["qq=", "feishu="], ["qq=", "feishu="]),
        # 老写法给过空的 QQ 号占位。
        ("koki", ["", f"feishu={APP_ID}"], [f"feishu={APP_ID}"]),
        # 纯数字的实例名又没另给号：它就是这个实例的 QQ 号。
        ("1000000002", [], ["qq=1000000002"]),
        # 点名了别的渠道就不再猜。
        ("1000000002", [f"feishu={APP_ID}"], [f"feishu={APP_ID}"]),
    ])
    def test_the_arguments_become_the_channels_to_open(
        self, instance: str, args: list[str], channels: list[str],
    ) -> None:
        done = self._parse(instance, *args)

        assert done.returncode == 0, done.stderr
        assert done.stdout.splitlines() == channels

    @pytest.mark.parametrize(("args", "reason"), [
        (["abc"], "QQ 号必须是数字"),
        (["1000000002", "1000000003"], "用法:"),
        (["1000000002", "Feishu=cli"], "用法:"),
    ])
    def test_what_it_cannot_read_is_refused_before_anything_is_built(self, args: list[str], reason: str) -> None:
        done = self._parse("koki", *args)

        assert done.returncode == 2
        assert reason in done.stderr


class TestTheCommandLineHandsTheChannelsOver:
    def _run(self, tmp_path: Path, *pairs: str) -> subprocess.CompletedProcess[str]:
        env = {
            **os.environ,
            "CLONOTH_INSTANCES_FILE": str(tmp_path / "instances.yaml"),
            "PYTHONIOENCODING": "utf-8",
        }
        env.pop("CLONOTH_URL_PREFIX", None)
        return subprocess.run(
            [sys.executable, "-c", _heredoc(NEW_INSTANCE, "PY", "plan_instance"), str(_ROOT), "koki", "小号", *pairs],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=120,
        )

    def test_a_channel_written_twice_is_refused(self, tmp_path: Path) -> None:
        # 后写的盖掉先写的，人以为登的是另一个号。
        done = self._run(tmp_path, "qq=1000000002", "qq=1000000003")

        assert done.returncode == 1 and "渠道 qq 写了两遍" in done.stderr
        assert not (tmp_path / "koki").exists()

    def test_an_unknown_channel_is_a_plain_refusal(self, tmp_path: Path) -> None:
        done = self._run(tmp_path, "telegram=@yu")

        assert done.returncode == 1
        assert "不认识的平台" in done.stderr and "Traceback" not in done.stderr
        assert not (tmp_path / "koki").exists()


class TestTheAddChannelScript:
    def test_it_checks_who_runs_it_and_what_it_was_given_before_it_touches_anything(self) -> None:
        code = _code(ADD_CHANNEL)
        root_check = next(i for i, line in enumerate(code) if '"$(id -u)" -eq 0' in line)
        shape = next(i for i, line in enumerate(code) if "^([a-z][a-z0-9_]{1,31}|[1-9][0-9]{4,10})$" in line)
        reserved = next(i for i, line in enumerate(code) if line.startswith("case "))
        asked = next(i for i, line in enumerate(code) if line.startswith('read -r -p "继续吗？[y/N] "'))
        first_action = next(i for i, line in enumerate(code) if line.startswith('echo "==> '))

        assert root_check < shape < reserved < asked < first_action
        assert "stickers|shared)" in code[reserved]
        for risky in ("sudo ", "systemctl ", "install ", '"$LIB/provision_instance.sh"'):
            assert all(i > asked for i, line in enumerate(code) if line.startswith(risky)), risky

    def test_a_channel_nobody_can_build_is_refused_up_front(self) -> None:
        code = _code(ADD_CHANNEL)
        guard = code.index('case "$CHANNEL" in')

        assert code[guard + 1] == "qq|feishu) ;;"
        assert "exit 2" in code[guard + 2]

    def test_the_main_instance_only_takes_feishu(self) -> None:
        # 它的 QQ 那一套是装机时搭的 host 网络容器，这里搭不出第二套。
        code = _code(ADD_CHANNEL)

        assert '[ "$CHANNEL" = feishu ] \\' in code

    def test_an_extra_instance_is_built_by_the_root_owned_copy(self) -> None:
        # 代码目录归 kazebot 写：root 从那里跑建实例脚本，等于让 agent 定 root 跑什么。
        body = "\n".join(_code(ADD_CHANNEL))

        assert '"$LIB/provision_instance.sh" create "$INSTANCE"' in body
        assert "$REPO/deploy/provision_instance.sh" not in body
        assert '[ -f "$LIB/units/kazebot-$CHANNEL@.service" ]' in body

    def test_it_never_treats_the_env_as_code(self) -> None:
        body = "\n".join(_code(ADD_CHANNEL))

        for forbidden in ("source ", '. "$WS/.env"', "eval "):
            assert forbidden not in body

    def test_old_memories_are_stamped_before_the_env_changes(self) -> None:
        # 标到一半失败了重跑，.env 还只声明着一个渠道，脚本才认得出这是头一回加。
        code = _code(ADD_CHANNEL)
        stamp = next(i for i, line in enumerate(code) if "migrate_memory_origin.py" in line)

        assert stamp < code.index('echo "==> 改 .env"')
        assert code[stamp].startswith('sudo -u "$OWNER" "$PYTHON" "$REPO/deploy/migrate_memory_origin.py" ')
        assert code[stamp].endswith('--workspace "$WS" --platform "$DECLARED" --apply')
        assert (_ROOT / "deploy" / "migrate_memory_origin.py").is_file()

    def test_only_an_instance_with_a_single_other_channel_is_stamped(self) -> None:
        # 已经接着两个渠道的，没记来源的记忆分不清是谁的；重跑加同一个渠道的，也没什么可标。
        code = _code(ADD_CHANNEL)

        assert 'if [[ "$DECLARED" != *,* && "$DECLARED" != "$CHANNEL" ]]; then' in code

    def test_what_the_instance_declares_is_checked_before_it_is_used(self) -> None:
        code = _code(ADD_CHANNEL)
        shape = next(i for i, line in enumerate(code) if line.startswith('[[ "$DECLARED" =~ '))
        used = next(i for i, line in enumerate(code) if "migrate_memory_origin.py" in line)

        assert "^[a-z][a-z0-9_]*(,[a-z][a-z0-9_]*)*$" in code[shape] and shape < used
        assert "exit 1" in code[shape + 1]

    def test_the_supervisor_restarts_after_the_unit_is_in_place_and_before_the_adapter_starts(self) -> None:
        code = _code(ADD_CHANNEL)
        reload_ = code.index("systemctl daemon-reload")
        restart = code.index('systemctl restart "$SUPERVISOR"')
        start = code.index('systemctl enable --now "$ADAPTER"')

        assert reload_ < restart < start

    def test_the_secret_is_read_without_echo_and_never_put_on_a_command_line(self) -> None:
        code = _code(ADD_CHANNEL)
        asked = next(line for line in code if "App Secret（不回显" in line)

        assert asked.startswith("read -r -s -p ")
        assert 'printf \'%s\' "$secret" | write_secret "$FEISHU_SECRET_ENV"' in code
        # sudo 的参数同机谁都读得到，密钥只能从标准输入过去。
        assert not [line for line in code if "sudo " in line and "secret" in line.lower() and "SECRET_WRITER" not in line]
        assert "unset secret" in code

    def test_the_secret_is_only_asked_for_at_a_terminal(self) -> None:
        code = _code(ADD_CHANNEL)

        assert 'if [ "$CHANNEL" = feishu ] && [ -t 0 ]; then' in code

    def _write_secret(self, home: Path, secret: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", _heredoc(ADD_CHANNEL, "PY", "edit_env_file"), str(_ROOT), str(home), "FEISHU_APP_SECRET"],
            input=secret, capture_output=True, text=True, encoding="utf-8", timeout=120,
        )

    def test_the_secret_lands_in_the_env_beside_what_was_there(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text(f"CLONOTH_PLATFORM=qq,feishu\nFEISHU_APP_ID={APP_ID}\n", encoding="utf-8")

        done = self._write_secret(tmp_path, "0123456789abcdefABCDEF0123456789\n")

        assert done.returncode == 0, done.stderr
        assert done.stdout == ""
        assert (tmp_path / ".env").read_text(encoding="utf-8").splitlines() == [
            "CLONOTH_PLATFORM=qq,feishu", f"FEISHU_APP_ID={APP_ID}", "FEISHU_APP_SECRET=0123456789abcdefABCDEF0123456789",
        ]

    def test_writing_the_secret_again_replaces_it(self, tmp_path: Path) -> None:
        (tmp_path / ".env").write_text("FEISHU_APP_SECRET=old0old0old0old0\nPORT=8080\n", encoding="utf-8")

        self._write_secret(tmp_path, "new1new1new1new1")

        assert (tmp_path / ".env").read_text(encoding="utf-8").splitlines() == ["FEISHU_APP_SECRET=new1new1new1new1", "PORT=8080"]

    @needs_posix_modes
    def test_an_env_others_could_read_is_closed_before_the_secret_goes_in(self, tmp_path: Path) -> None:
        # 改写沿用文件原来的权限，手建的 .env 多半是 0644。
        (tmp_path / ".env").write_text("PORT=8080\n", encoding="utf-8")
        os.chmod(tmp_path / ".env", 0o644)

        self._write_secret(tmp_path, "0123456789abcdef")

        assert stat.S_IMODE((tmp_path / ".env").stat().st_mode) == 0o600


class TestTheAddChannelScriptEditsThroughTheSupervisor:
    """脚本里改 .env 的那段 Python，在临时清单和临时工作区上真跑。"""

    @pytest.fixture
    def home(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        root = tmp_path / "kazebot-data"
        root.mkdir()
        monkeypatch.setenv(config_layout.INSTANCES_FILE_ENV, str(root / "instances.yaml"))
        monkeypatch.delenv("CLONOTH_URL_PREFIX", raising=False)
        return _extra_instance(tmp_path / "workspace", QQ_ENV)

    def _run(self, home: Path, *args: str, part: str = "add_channel") -> subprocess.CompletedProcess[str]:
        """part 是脚本里哪一段 Python：按它用到的函数名认。"""
        roster = home.parent / "instances.yaml"
        # 清单空着的话这段代码会把代码目录当成唯一的实例去改它的 .env：这里只许动临时目录。
        assert len(load_instances(_ROOT)) == 2
        env = {**os.environ, "CLONOTH_INSTANCES_FILE": str(roster), "PYTHONIOENCODING": "utf-8"}
        env.pop("CLONOTH_URL_PREFIX", None)
        return subprocess.run(
            [sys.executable, "-c", _heredoc(ADD_CHANNEL, "PY", part), str(_ROOT), *args],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=120,
        )

    def test_root_is_told_which_channels_are_declared_and_nothing_else(self, home: Path) -> None:
        done = self._run(home, "koki", part="declared_channels")

        assert done.returncode == 0, done.stderr
        assert done.stdout == "qq\n"
        assert (home / ".env").read_text(encoding="utf-8") == QQ_ENV

    def test_after_the_channel_is_added_root_sees_both(self, home: Path) -> None:
        self._run(home, "koki", "feishu", APP_ID)

        assert self._run(home, "koki", part="declared_channels").stdout == "qq,feishu\n"

    def test_asking_about_an_instance_off_the_roster_is_one_plain_line(self, home: Path) -> None:
        done = self._run(home, "yu", part="declared_channels")

        assert done.returncode == 1 and done.stdout == ""
        assert done.stderr.strip() == "yu 不在清单里"

    def test_it_prints_the_index_for_root_and_the_rest_for_the_person(self, home: Path) -> None:
        done = self._run(home, "koki", "feishu", APP_ID)

        assert done.returncode == 0, done.stderr
        # root 侧只拿这一行当数据：别的话混进来，序号就读不出来了。
        assert done.stdout == "1\n"
        assert "现在声明接 qq、feishu" in done.stderr
        assert f"FEISHU_APP_ID={APP_ID}" in _env_lines(home)

    def test_a_refusal_is_one_plain_line_and_changes_nothing(self, home: Path) -> None:
        done = self._run(home, "yu", "feishu", APP_ID)

        assert done.returncode == 1 and done.stdout == ""
        assert done.stderr.strip() == "yu 不在清单里"
        assert (home / ".env").read_text(encoding="utf-8") == QQ_ENV
