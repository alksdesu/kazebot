"""自助认人用的一次性码：在一个渠道的私聊里要一个，到另一个渠道的私聊里交回来，证明两边是同一个人。

只放在内存里：十分钟就过期，supervisor 重启丢了重新要一个就行，不值得落盘。
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable

from engine.identity_links import Member

CODE_DIGITS = 8
CODE_TTL_SEC = 600.0
# 八位数字十分钟内猜五次，蒙中的机会是两千万分之一。
MAX_FAILED_REDEEMS = 5


class CodeError(ValueError):
    """这个码用不了，str 是能直接回给用户的原因。"""


@dataclass(frozen=True)
class _Issued:
    code: str
    issuer: Member
    expires_at: float


class BindingCodes:
    def __init__(self, *, clock: Callable[[], float] = time.time, draw: Callable[[], str] | None = None) -> None:
        self._clock = clock
        self._draw = draw or (lambda: f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}")
        self._lock = threading.Lock()
        self._issued: dict[str, _Issued] = {}
        self._failures: dict[str, list[float]] = {}

    def issue(self, issuer: Member) -> str:
        """给这个身份发一个码。它名下还没用掉的旧码当场作废：手里同时有几个能用的码，等于多给了几次被蒙中的机会。"""
        with self._lock:
            now = self._clock()
            self._drop_expired_locked(now)
            taken = {issued.code for alias, issued in self._issued.items() if alias != issuer.alias}
            code = self._draw()
            while code in taken:
                code = self._draw()
            self._issued[issuer.alias] = _Issued(code, issuer, now + CODE_TTL_SEC)
            return code

    def redeem(self, code: str, redeemer: Member) -> Member:
        """交回一个码，返回当初要码的那个身份；码随即作废。用不了时抛 CodeError。"""
        text = "".join(str(code or "").split())
        with self._lock:
            now = self._clock()
            self._drop_expired_locked(now)
            failures = self._failures.setdefault(redeemer.alias, [])
            if len(failures) >= MAX_FAILED_REDEEMS:
                raise CodeError("试错的次数太多了，过十分钟再来")
            found = next(
                (issued for issued in self._issued.values() if hmac.compare_digest(issued.code, text)), None,
            )
            if found is None:
                failures.append(now)
                raise CodeError("这个码不对，或者已经过期了。回到要码的那个渠道重新要一个")
            if found.issuer.alias == redeemer.alias:
                raise CodeError("这个码就是在这边要的，要拿到另一个渠道上发给我")
            del self._issued[found.issuer.alias]
            self._failures.pop(redeemer.alias, None)
            return found.issuer

    def _drop_expired_locked(self, now: float) -> None:
        self._issued = {alias: issued for alias, issued in self._issued.items() if issued.expires_at > now}
        cutoff = now - CODE_TTL_SEC
        self._failures = {
            alias: kept for alias, stamps in self._failures.items()
            if (kept := [stamp for stamp in stamps if stamp > cutoff])
        }
