"""飞书适配器启动时读一次的设置：应用凭证、接入域名、入口节点。运营期常改的键在 live_config。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

import config_layout
from clonoth_runtime import load_platform_secrets, platform_secret, undeclared_platform_secrets
from platforms.builtin import FEISHU
from platforms.ids import normalize_id
from platforms.registry import platform_data_dir

from .api import FEISHU_BASE_URL, LARK_BASE_URL
from .process_env import ENTRY_NODE_ENV

APP_ID_ENV = "FEISHU_APP_ID"
DOMAIN_ENV = "FEISHU_DOMAIN"
# 和 supervisor、QQ 入口认同一组变量名。
SUPERVISOR_URL_ENVS = ("CLONOTH_BASE_URL", "CLONOTH_SUPERVISOR_URL")
DEFAULT_SUPERVISOR_URL = "http://127.0.0.1:8765"
DEFAULT_ENTRY_NODE_ID = "feishu.orchestrator"

APP_SECRET = "app_secret"
DOMAIN_FEISHU = "feishu"
DOMAIN_LARK = "lark"
BASE_URLS: Mapping[str, str] = MappingProxyType({DOMAIN_FEISHU: FEISHU_BASE_URL, DOMAIN_LARK: LARK_BASE_URL})

_SECRETS_SECTION = f"{config_layout.PLATFORM_SECRETS_FILE} 的 {FEISHU.id}"


class SettingsError(ValueError):
    """实例的飞书设置缺了或写错了，重启也起不来。"""


@dataclass(frozen=True)
class FeishuSettings:
    workspace: Path
    supervisor_url: str
    app_id: str
    app_secret: str = field(repr=False)
    base_url: str
    entry_node_id: str

    @property
    def data_dir(self) -> Path:
        return platform_data_dir(FEISHU, self.workspace)


def _first(environ: Mapping[str, str], names: tuple[str, ...], default: str) -> str:
    for name in names:
        value = str(environ.get(name) or "").strip()
        if value:
            return value
    return default


def _base_url(environ: Mapping[str, str]) -> str:
    domain = str(environ.get(DOMAIN_ENV) or "").strip().lower() or DOMAIN_FEISHU
    try:
        return BASE_URLS[domain]
    except KeyError:
        known = "、".join(BASE_URLS)
        raise SettingsError(f"{DOMAIN_ENV} 只认 {known}，现在写的是 {domain!r}") from None


def load_settings(workspace: Path, environ: Mapping[str, str] | None = None) -> FeishuSettings:
    """读实例的飞书设置。environ 不给就读进程环境，工作区的 .env 由入口先灌进去。"""
    source = os.environ if environ is None else environ
    root = Path(workspace)
    raw_app_id = str(source.get(APP_ID_ENV) or "").strip()
    if not raw_app_id:
        raise SettingsError(f"没有配 {APP_ID_ENV}：在开放平台的应用凭证页复制 App ID，写进实例的 .env")
    app_id = normalize_id(raw_app_id, FEISHU.id_shape)
    if not app_id:
        raise SettingsError(f"{APP_ID_ENV} 不像一个 App ID：{raw_app_id!r}")
    secret = platform_secret(root, FEISHU, APP_SECRET, environ=environ)
    if not secret.value:
        raise SettingsError(
            f"没有配 App Secret：写进 {_SECRETS_SECTION}.{APP_SECRET}，或实例 .env 的 {FEISHU.secret(APP_SECRET).env}"
        )
    return FeishuSettings(
        workspace=root,
        supervisor_url=_first(source, SUPERVISOR_URL_ENVS, DEFAULT_SUPERVISOR_URL),
        app_id=app_id,
        app_secret=secret.value,
        base_url=_base_url(source),
        entry_node_id=_first(source, (ENTRY_NODE_ENV,), DEFAULT_ENTRY_NODE_ID),
    )


def secret_warnings(workspace: Path, environ: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """密钥文件里拼错被无视的键，和被它盖住的环境变量。只说名字和生效的是哪一份，值不进告警。"""
    root = Path(workspace)
    secrets = load_platform_secrets(root)
    warnings: list[str] = []
    unknown = undeclared_platform_secrets(root, FEISHU, secrets=secrets)
    if unknown:
        warnings.append(f"{_SECRETS_SECTION} 段里有飞书不读的键：{'、'.join(unknown)}")
    for spec in FEISHU.secrets:
        if platform_secret(root, FEISHU, spec.name, secrets=secrets, environ=environ).env_shadowed:
            warnings.append(f"{spec.env} 没有生效：{_SECRETS_SECTION}.{spec.name} 优先")
    return tuple(warnings)
