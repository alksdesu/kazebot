"""新消息接进同会话正在跑的入口任务：判定和注入在这里，注入之后的善后由适配器做。"""
from __future__ import annotations

import logging
from typing import Any, Callable, Iterable, Iterator, Mapping, TypeVar

logger = logging.getLogger(__name__)

# 触发的平台数据里记着这一轮路由提示的那个键。
ROUTE_HINTS = "_route_hints"

Task = TypeVar("Task")
Trigger = TypeVar("Trigger")


def route_hints_of(trigger: Any) -> Mapping[str, Any]:
    if not trigger:
        return {}
    return trigger.platform_data.get(ROUTE_HINTS) or {}


def preempt_candidates(
    running_tasks: Iterable[Task],
    *,
    trigger_of: Callable[[Task], Trigger | None],
    is_dm: bool,
    same_sender: Callable[[Trigger], bool],
    route_hints: Mapping[str, Any],
) -> Iterator[tuple[Task, Trigger]]:
    """按原顺序给出可以接过这条新消息的入口任务，连同它登记的触发。

    trigger_of 只能给这条任务自己登记的触发：查不到就不接，拿会话里别的触发顶上等于把消息注进别人的任务。
    群聊里多人共用一个会话键：确认不了是同一个人发的就不接，免得一个人打断另一个人的任务。
    响应方式变了也不接，那是另一件事。主动插话的那件也不接直接找 bot 的消息：那一轮 engine 仍当它是插话，
    可以选择不发言，接进去的正式请求就没人回了。
    """
    current_action = route_hints.get("response_action", "reply")
    current_purpose = route_hints.get("delivery_purpose", "direct")
    for task in running_tasks:
        if not task.task_id or not task.is_user_entry:
            continue
        trigger = trigger_of(task)
        if trigger is None or (not is_dm and not same_sender(trigger)):
            continue
        previous = route_hints_of(trigger)
        if previous.get("response_action", "reply") != current_action:
            continue
        if previous.get("delivery_purpose", "direct") == "ambient" and current_purpose != "ambient":
            continue
        yield task, trigger


async def preempt_running(
    client: Any,
    session_state: Any,
    conversation_key: str,
    *,
    is_dm: bool,
    same_sender: Callable[[Any], bool],
    route_hints: Mapping[str, Any],
    message: str,
    attachments: Any = None,
    memory_hints: Callable[[], Mapping[str, Any]] | None = None,
    output_guide: Mapping[str, Any] | None = None,
) -> tuple[Any, Any] | None:
    """把新消息注入这个会话正在跑的入口任务，让它打断并接续，而不是并发另开一件。

    接上了给 (那件任务, 它登记的触发)，没有可接的或者核心没收下给 None。memory_hints 到真要注入时才算。
    """
    session_id = session_state.get_session_id(conversation_key)
    if not session_id:
        return None
    try:
        running = await client.get_running_tasks(session_id)
    except Exception:
        logger.exception("preempt: running tasks unavailable")
        return None

    def trigger_of(task: Any) -> Any:
        source_seq = task.source_inbound_seq or 0
        return session_state.get_trigger(source_seq) if source_seq else None

    for task, trigger in preempt_candidates(
        running, trigger_of=trigger_of, is_dm=is_dm, same_sender=same_sender, route_hints=route_hints,
    ):
        arguments: dict[str, Any] = {"message": message, "attachments": attachments}
        if memory_hints is not None:
            arguments["memory_hints"] = memory_hints()
        if output_guide is not None:
            arguments["output_guide"] = output_guide
        try:
            accepted = await client.preempt_task(task.task_id, **arguments)
        except Exception:
            logger.exception("preempt: task refused the injection")
            continue
        if accepted:
            logger.info("preempt: injected into task %s", task.task_id[:8])
            return task, trigger
    return None
