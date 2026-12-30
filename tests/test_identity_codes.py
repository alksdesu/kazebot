"""自助认人的一次性码：发码、验码、过期、只能用一次，以及猜不中几次就先停手。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from engine.identity_links import Member  # noqa: E402
from supervisor.identity_codes import (  # noqa: E402
    CODE_DIGITS,
    CODE_TTL_SEC,
    MAX_FAILED_REDEEMS,
    BindingCodes,
    CodeError,
)

QQ_A = Member("UserA", "qq")
FS_K = Member("UserK", "feishu")
FS_M = Member("UserM", "feishu")


class _Clock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock()


def _codes(clock: _Clock, *drawn: str) -> BindingCodes:
    queue = list(drawn)
    return BindingCodes(clock=clock, draw=(lambda: queue.pop(0)) if queue else None)


def test_a_code_is_all_digits_of_the_declared_length(clock: _Clock) -> None:
    code = _codes(clock).issue(QQ_A)

    assert len(code) == CODE_DIGITS and code.isdecimal()


def test_redeeming_names_whoever_asked_for_the_code(clock: _Clock) -> None:
    codes = _codes(clock, "12345678")

    assert codes.redeem(codes.issue(QQ_A), FS_K) == QQ_A


def test_a_code_works_only_once(clock: _Clock) -> None:
    codes = _codes(clock, "12345678")
    codes.redeem(codes.issue(QQ_A), FS_K)

    with pytest.raises(CodeError, match="不对"):
        codes.redeem("12345678", FS_M)


def test_spaces_typed_into_the_code_do_not_matter(clock: _Clock) -> None:
    codes = _codes(clock, "12345678")
    codes.issue(QQ_A)

    assert codes.redeem(" 1234 5678 ", FS_K) == QQ_A


def test_a_code_expires(clock: _Clock) -> None:
    codes = _codes(clock, "12345678")
    codes.issue(QQ_A)
    clock.now += CODE_TTL_SEC

    with pytest.raises(CodeError, match="过期"):
        codes.redeem("12345678", FS_K)


def test_asking_again_voids_the_code_handed_out_before(clock: _Clock) -> None:
    # 手里同时有几个能用的码，等于多给了几次被蒙中的机会。
    codes = _codes(clock, "11111111", "22222222")
    codes.issue(QQ_A)
    codes.issue(QQ_A)

    with pytest.raises(CodeError):
        codes.redeem("11111111", FS_K)
    assert codes.redeem("22222222", FS_K) == QQ_A


def test_handing_the_code_back_where_it_was_issued_is_refused_and_keeps_it(clock: _Clock) -> None:
    codes = _codes(clock, "12345678")
    codes.issue(QQ_A)

    with pytest.raises(CodeError, match="另一个渠道"):
        codes.redeem("12345678", QQ_A)
    assert codes.redeem("12345678", FS_K) == QQ_A


def test_two_people_never_hold_the_same_code(clock: _Clock) -> None:
    codes = _codes(clock, "12345678", "12345678", "87654321")

    assert (codes.issue(QQ_A), codes.issue(FS_K)) == ("12345678", "87654321")


def test_too_many_wrong_guesses_lock_the_guesser_out_even_with_the_right_code(clock: _Clock) -> None:
    codes = _codes(clock, "12345678")
    codes.issue(QQ_A)
    for _ in range(MAX_FAILED_REDEEMS):
        with pytest.raises(CodeError, match="不对"):
            codes.redeem("00000000", FS_K)

    with pytest.raises(CodeError, match="次数太多"):
        codes.redeem("12345678", FS_K)
    # 锁的是猜的那个人，别人照常能交。
    assert codes.redeem("12345678", FS_M) == QQ_A


def test_the_lockout_lifts_after_the_window(clock: _Clock) -> None:
    codes = _codes(clock, "12345678", "22222222")
    codes.issue(QQ_A)
    for _ in range(MAX_FAILED_REDEEMS):
        with pytest.raises(CodeError):
            codes.redeem("00000000", FS_K)
    clock.now += CODE_TTL_SEC + 1
    codes.issue(QQ_A)

    assert codes.redeem("22222222", FS_K) == QQ_A


def test_a_successful_redeem_clears_earlier_misses(clock: _Clock) -> None:
    codes = _codes(clock, "12345678", "22222222")
    codes.issue(QQ_A)
    for _ in range(MAX_FAILED_REDEEMS - 1):
        with pytest.raises(CodeError):
            codes.redeem("00000000", FS_K)
    codes.redeem("12345678", FS_K)
    codes.issue(QQ_A)

    for _ in range(MAX_FAILED_REDEEMS - 1):
        with pytest.raises(CodeError, match="不对"):
            codes.redeem("00000000", FS_K)
    assert codes.redeem("22222222", FS_K) == QQ_A
