"""飞书进程的装配：接口会话、长连接、事件路由和状态发布跑在同一个事件循环里。"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from typing import Any, Awaitable, Callable

import aiohttp

from adapters._shared.sticker_delivery import settle_forever
from clonoth_sdk import BotConfig, ClonothClient, EventRouter
from workspace import CONFIG_ERROR_EXIT_CODE

from . import im, scopes
from .adapter import FeishuAdapter
from .api import FAULT_APP_BLOCKED, FAULT_MISCONFIGURED, ApiError, FeishuApi, HttpFailed, MalformedReply
from .config import FeishuSettings
from .long_connection import ConnectFailed, ConnectRefused, LongConnection
from .targets import GROUP_CHANNEL, PRIVATE_CHANNEL
from .transport import AiohttpHttp, AiohttpTransport

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_LINK_LOST = 1
_PUBLISH_INTERVAL_SEC = 2.0
_IDENTIFY_BACKOFF_SEC = (2.0, 5.0, 15.0, 30.0, 60.0)
_API_FAILURES = (ApiError, HttpFailed, MalformedReply)
# 刚发现有权限没开时操作者多半正在后台开，查得勤；一直没动静多半是有意不开，越查越稀。
_SCOPES_PENDING_SEC = (60.0, 60.0, 60.0, 120.0, 300.0, 600.0)
_SCOPES_SETTLED_SEC = 3600.0
_ROUTER_POLL_SEC = 1.0
_ADMIN_TOKEN_ENV = "CLONOTH_ADMIN_TOKEN"
_IDENTITY = "identity"


def identity_blocker(error: BaseException) -> str:
    """问不到机器人是谁的原因，写给运营者看。"""
    if isinstance(error, ApiError) and error.fault == FAULT_APP_BLOCKED:
        return (
            f"开放平台的策略不给这个应用发凭证（{error.code}：{error.message}），消息收得到、一条也发不出。"
            "多半是建应用的飞书账号用的是豆包账号的身份：重置密钥、在它名下另建应用都没用，"
            "换一个用手机号或邮箱注册的飞书账号建企业，在那里重建应用；不是的话带着日志里的 log_id 找飞书客服"
        )
    if isinstance(error, ApiError) and error.fault == FAULT_MISCONFIGURED:
        return (
            f"开放平台不让这个应用以机器人的身份调接口（{error.code}：{error.message}）。"
            "多半是没开机器人能力，或者开了还没发布版本"
        )
    if isinstance(error, ApiError):
        return f"开放平台拒绝了查询机器人信息的请求（{error.code}：{error.message}）"
    if isinstance(error, MalformedReply):
        return f"开放平台的应答里没有机器人的信息（{error}）。多半是应用没开机器人能力"
    return f"暂时问不到机器人的信息：{error}"


async def _identify(
    adapter: FeishuAdapter, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """问平台机器人自己是谁，问到为止。

    长连接不等这一步：开放平台要看到连接在线才让保存订阅方式，而机器人能力要等应用发布了才生效。
    """
    attempt = 0
    while True:
        try:
            info = await im.bot_info(adapter.api)
        except _API_FAILURES as error:
            reason = identity_blocker(error)
            # 同一个原因只在头一回报成告警：没发布的应用会在这里转上很久。
            report = logger.debug if reason == adapter.identity_blocker else logger.warning
            report("feishu bot identity unavailable, retrying: %s", error)
            adapter.identity_blocker = reason
        else:
            adapter.identify(info.open_id, info.name)
            logger.info("feishu bot identified: name=%s", info.name)
            return
        await sleep(_IDENTIFY_BACKOFF_SEC[min(attempt, len(_IDENTIFY_BACKOFF_SEC) - 1)])
        attempt += 1


async def _watch_scopes(
    adapter: FeishuAdapter, *, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """定期查应用开了哪些权限，没开的写进状态给操作者看。查不到就留着上一次的结论。"""
    quiet_rounds = 0
    while True:
        complete = False
        try:
            missing = scopes.lacking(await scopes.granted(adapter.api))
        except _API_FAILURES as error:
            logger.debug("feishu granted scopes unavailable: %s", error)
        except Exception:
            logger.warning("feishu scope check failed", exc_info=True)
        else:
            if missing != adapter.missing_scopes:
                if missing:
                    logger.warning("feishu app lacks scopes: %s", ", ".join(missing))
                else:
                    logger.info("feishu app has every scope it needs")
                adapter.missing_scopes = missing
                quiet_rounds = 0
            complete = not missing
        if complete:
            quiet_rounds = 0
            await sleep(_SCOPES_SETTLED_SEC)
        else:
            await sleep(_SCOPES_PENDING_SEC[min(quiet_rounds, len(_SCOPES_PENDING_SEC) - 1)])
            quiet_rounds += 1


async def _publish_forever(adapter: FeishuAdapter, connection: LongConnection) -> None:
    """把连接状态和生效配置定期写给 supervisor，顺手把要重建运行期对象的配置对齐。"""
    while True:
        adapter.connected = connection.connected
        try:
            adapter.reconcile()
            await adapter.reconcile_queue()
            adapter.publish_live()
        except Exception:
            logger.warning("feishu live state round failed", exc_info=True)
        await asyncio.sleep(_PUBLISH_INTERVAL_SEC)


def _router(adapter: FeishuAdapter, client: ClonothClient) -> EventRouter:
    settings = adapter.settings
    config = BotConfig(
        base_url=settings.supervisor_url,
        entry_node_id=settings.entry_node_id,
        conversation_key_prefix=GROUP_CHANNEL,
        # 私聊的会话键是另一个前缀：不声明的话私聊触发的审批会被当成别人的丢掉。
        extra_conversation_key_prefixes=[PRIVATE_CHANNEL],
        workspace_root=settings.workspace,
        outbound_store_path=settings.data_dir / "sdk_outbound.sqlite3",
    )
    return EventRouter(
        client, adapter.session_state, adapter.callbacks, config,
        entry_node_id=settings.entry_node_id, poll_interval=_ROUTER_POLL_SEC,
    )


def _stop_on_signal(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for name in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(name, stop.set)


def _settled(name: str, task: asyncio.Task[Any]) -> bool:
    """这个任务是不是正常做完的。只有问机器人是谁的那个有做完的一天，别的都该一直跑着。"""
    return name == _IDENTITY and not task.cancelled() and task.exception() is None


def _exit_code(ended: dict[str, asyncio.Task[Any]]) -> int:
    code = EXIT_OK
    for name, task in ended.items():
        error = None if task.cancelled() else task.exception()
        if name == "stop":
            logger.info("feishu adapter stopping on signal")
        elif isinstance(error, ConnectRefused):
            logger.error("飞书拒绝了长连接：%s。检查应用凭证、事件订阅方式是否选了长连接、应用是否已发布", error)
            code = CONFIG_ERROR_EXIT_CODE
        elif isinstance(error, ConnectFailed):
            logger.error("飞书长连接重连次数用完：%s", error)
            code = code or EXIT_LINK_LOST
        else:
            logger.error("feishu %s task ended unexpectedly", name, exc_info=error)
            code = code or EXIT_LINK_LOST
    return code


async def _until_one_ends(tasks: dict[str, asyncio.Task[Any]]) -> int:
    """等到有一个任务收场，返回进程退出码。"""
    waiting = dict(tasks)
    while True:
        done, _pending = await asyncio.wait(waiting.values(), return_when=asyncio.FIRST_COMPLETED)
        ended = {name: task for name, task in waiting.items() if task in done and not _settled(name, task)}
        if ended:
            return _exit_code(ended)
        waiting = {name: task for name, task in waiting.items() if task not in done}


async def serve(settings: FeishuSettings) -> int:
    """跑到被叫停或者链路没法恢复为止，返回进程退出码。"""
    stop = asyncio.Event()
    _stop_on_signal(stop)
    client = ClonothClient(
        settings.supervisor_url,
        admin_token=os.environ.get(_ADMIN_TOKEN_ENV, "").strip(),
        admin_token_path=str(settings.workspace / "data" / ".admin_token"),
    )
    async with aiohttp.ClientSession() as session:
        api = FeishuApi(
            AiohttpHttp(session), app_id=settings.app_id, app_secret=settings.app_secret, base_url=settings.base_url,
        )
        adapter = FeishuAdapter(settings, api=api, client=client)
        tasks: dict[str, asyncio.Task[Any]] = {}
        try:
            adapter.publish_live(force=True)
            router = _router(adapter, client)
            adapter.event_router = router
            connection = LongConnection(
                AiohttpTransport(
                    session, base_url=settings.base_url, app_id=settings.app_id, app_secret=settings.app_secret,
                ),
                adapter.handle_event,
            )
            tasks = {
                "stop": asyncio.ensure_future(stop.wait()),
                _IDENTITY: asyncio.ensure_future(_identify(adapter)),
                "connection": asyncio.ensure_future(connection.run()),
                "router": asyncio.ensure_future(router.run()),
                "features": asyncio.ensure_future(adapter.features.poll()),
                "scopes": asyncio.ensure_future(_watch_scopes(adapter)),
                "publish": asyncio.ensure_future(_publish_forever(adapter, connection)),
                "stickers": asyncio.ensure_future(settle_forever(adapter.stickers.settle)),
            }
            code = await _until_one_ends(tasks)
            router.stop()
            return code
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            adapter.connected = False
            adapter.publish_live(force=True)
            await adapter.close()
            await client.close()
