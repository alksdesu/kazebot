"""稳定会话键到真实会话键的对照。核心靠它给记忆目录起名，适配器重启后靠它找回发送目标。"""
from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_VERSION = 1
# 和已有平台的路由文件同一个键名，核心按它读。
_REAL_KEYS = "real_conversation_keys"
# 用户的 open_id 到他和机器人那个单聊会话，只有适配器自己读。
_PRIVATE_CHATS = "private_chats"


def _read(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        # 读不懂就从空表开始：对照会随下一条消息重新记下，缺的只是还没人说话的会话。
        logger.warning("feishu route file is unreadable, starting empty: %s", path, exc_info=True)
        return {}


def _table(document: Any, key: str) -> dict[str, str]:
    known: Any = document.get(key) if isinstance(document, dict) else None
    if not isinstance(known, dict):
        return {}
    return {str(name): str(value) for name, value in known.items() if name and value}


class RouteBook:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        document = _read(self._path)
        self._real_keys = _table(document, _REAL_KEYS)
        self._private_chats = _table(document, _PRIVATE_CHATS)

    def __len__(self) -> int:
        return len(self._real_keys)

    def real_key(self, stable_key: str) -> str:
        return self._real_keys.get(stable_key, "")

    def items(self) -> list[tuple[str, str]]:
        return list(self._real_keys.items())

    def remember(self, stable_key: str, real_key: str) -> None:
        """记下一条对照，变了才落盘。同一个会话每条消息都会来一次。"""
        if not stable_key or not real_key or self._real_keys.get(stable_key) == real_key:
            return
        self._real_keys[stable_key] = real_key
        self._save()

    def private_chat(self, open_id: str) -> str:
        """这个人和机器人的单聊会话，还没聊过的给空串。"""
        return self._private_chats.get(open_id, "")

    def remember_private_chat(self, open_id: str, chat_id: str) -> None:
        if not open_id or not chat_id or self._private_chats.get(open_id) == chat_id:
            return
        self._private_chats[open_id] = chat_id
        self._save()

    def _save(self) -> None:
        payload = {
            "version": _VERSION,
            _REAL_KEYS: dict(sorted(self._real_keys.items())),
            _PRIVATE_CHATS: dict(sorted(self._private_chats.items())),
        }
        tmp = self._path.with_name(f"{self._path.name}.{os.getpid()}.tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError:
            # 落盘失败不拦消息：内存里那份照用，只是重启后要等对方再说话才找得回来。
            logger.error("cannot persist feishu routes: %s", self._path, exc_info=True)
            with contextlib.suppress(OSError):
                tmp.unlink()
