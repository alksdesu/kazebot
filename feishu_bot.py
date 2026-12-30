"""飞书 Bot 启动入口：长连接收事件，经 Clonoth SDK 和 Supervisor 对话。

需先启动 Supervisor（python main.py），本进程只负责飞书侧收发。
"""
from __future__ import annotations

import asyncio
import logging
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# supervisor 冷启动约需半分钟，留足余量；等不到也照常起，卡死更难查。
_SUPERVISOR_WAIT_SEC = 180.0
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

logger = logging.getLogger("feishu_bot")


def _require_feishu_instance() -> None:
    """实例声明的渠道里没有飞书就别起：这个工作区的会话和记忆不该混进一个没人要它接的平台。"""
    from platforms.builtin import FEISHU
    from platforms.registry import PLATFORM_ENV, UnknownPlatform, join_platform_names, running_platforms
    from workspace import CONFIG_ERROR_EXIT_CODE

    try:
        running = running_platforms()
    except UnknownPlatform as exc:
        logger.error("[feishu] %s；改 .env 里的 %s 后再启动", exc, PLATFORM_ENV)
        sys.exit(CONFIG_ERROR_EXIT_CODE)
    if FEISHU.id not in {platform.id for platform in running}:
        logger.error(
            "[feishu] 这个实例声明跑的是 %s（%s=%s），里面没有飞书，feishu_bot.py 不起",
            "、".join(platform.display_name for platform in running),
            PLATFORM_ENV, join_platform_names(platform.id for platform in running),
        )
        sys.exit(CONFIG_ERROR_EXIT_CODE)


def main() -> None:
    import clonoth_runtime
    import config_layout
    from workspace import CONFIG_ERROR_EXIT_CODE

    logging.basicConfig(level=logging.INFO, format=_LOG_FORMAT)
    # 先定工作区、灌它的 .env：应用凭证和要跑哪些渠道都写在里面。
    root = clonoth_runtime.process_workspace()
    _require_feishu_instance()
    try:
        config_layout.ensure_layout(root)
    except Exception:
        logger.exception("[feishu] 配置搬进 config/ 失败，先修好再启动")
        sys.exit(CONFIG_ERROR_EXIT_CODE)

    from adapters.feishu.config import SettingsError, load_settings, secret_warnings
    from adapters.feishu.runner import serve

    try:
        settings = load_settings(root)
    except SettingsError as exc:
        logger.error("[feishu] %s", exc)
        sys.exit(CONFIG_ERROR_EXIT_CODE)
    for warning in secret_warnings(root):
        logger.warning("[feishu] %s", warning)

    # 先等 supervisor：它没起来的那十几秒里收到的消息全部交不出去。
    clonoth_runtime.wait_supervisor(settings.supervisor_url, label="feishu", max_wait_sec=_SUPERVISOR_WAIT_SEC)
    try:
        code = asyncio.run(serve(settings))
    except SettingsError as exc:
        logger.error("[feishu] %s", exc)
        code = CONFIG_ERROR_EXIT_CODE
    sys.exit(code)


if __name__ == "__main__":
    main()
