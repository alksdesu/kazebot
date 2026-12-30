"""飞书服务端接口的调用：凭证什么时候取、什么时候换，哪些失败等一下再试、哪些原样报出去。网络用替身。"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Mapping

import pytest

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from adapters.feishu.api import (  # noqa: E402
    FAULT_APP_BLOCKED,
    FAULT_CONTENT_BLOCKED,
    FAULT_MISCONFIGURED,
    FAULT_REJECTED,
    FAULT_RETRY,
    FAULT_SPEECH_DENIED,
    FAULT_TARGET_GONE,
    FAULT_USER_UNREACHABLE,
    LARK_BASE_URL,
    TRANSFER_TIMEOUT_SEC,
    ApiError,
    FeishuApi,
    HttpFailed,
    HttpReply,
    MalformedReply,
    Upload,
    fault_of,
)

_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
_PATH = "/open-apis/im/v1/messages"


def _reply(document: Any, *, status: int = 200, headers: Mapping[str, str] | None = None) -> HttpReply:
    body = document if isinstance(document, bytes) else json.dumps(document).encode("utf-8")
    return HttpReply(status, dict(headers or {}), body)


def _token(value: str = "t-1", expire: int = 7200) -> HttpReply:
    return _reply({"code": 0, "msg": "ok", "tenant_access_token": value, "expire": expire})


def _ok(**data: Any) -> HttpReply:
    return _reply({"code": 0, "msg": "success", "data": data})


def _failed(code: int, msg: str = "nope", **kwargs: Any) -> HttpReply:
    return _reply({"code": code, "msg": msg}, **kwargs)


class _Http:
    """按顺序吐出预先排好的应答或异常，记下每次请求。"""

    def __init__(self, *script: HttpReply | Exception) -> None:
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    async def request(self, method: str, url: str, **kwargs: Any) -> HttpReply:
        self.requests.append({"method": method, "url": url, **kwargs})
        # 真的网络会让出执行权，并发的几个请求才交错得起来。
        await asyncio.sleep(0)
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    def calls(self) -> list[dict[str, Any]]:
        """不算取凭证的那些。"""
        return [request for request in self.requests if request["url"] != _TOKEN_URL]

    def tokens_fetched(self) -> int:
        return sum(1 for request in self.requests if request["url"] == _TOKEN_URL)


class _Time:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _api(http: _Http, time: _Time | None = None, **kwargs: Any) -> FeishuApi:
    time = time or _Time()
    return FeishuApi(http, app_id="cli_test", app_secret="s3cret", clock=time.clock, sleep=time.sleep, **kwargs)


def _call(api: FeishuApi, **kwargs: Any) -> dict[str, Any]:
    return asyncio.run(api.call("POST", _PATH, **kwargs))


class TestCredentials:
    def test_the_first_call_fetches_a_token_and_carries_it(self) -> None:
        http = _Http(_token("t-1"), _ok(message_id="om_1"))

        assert _call(_api(http), body={"x": 1}) == {"message_id": "om_1"}

        fetch, call = http.requests
        assert (fetch["method"], fetch["url"], fetch["body"]) == (
            "POST", _TOKEN_URL, {"app_id": "cli_test", "app_secret": "s3cret"},
        )
        assert call["headers"]["Authorization"] == "Bearer t-1"
        assert (call["method"], call["url"], call["body"]) == ("POST", f"https://open.feishu.cn{_PATH}", {"x": 1})

    def test_the_token_is_reused_until_shortly_before_it_expires(self) -> None:
        http = _Http(_token("t-1", expire=7200), _ok(), _ok(), _token("t-2"), _ok())
        time = _Time()
        api = _api(http, time)

        async def scenario() -> None:
            await api.call("GET", _PATH)
            time.now = 7200 - 301
            await api.call("GET", _PATH)
            # 留着余量提前换：卡在到期那一刻发出去的请求会带着一个刚失效的凭证。
            time.now = 7200 - 299
            await api.call("GET", _PATH)

        asyncio.run(scenario())

        assert [call["headers"]["Authorization"] for call in http.calls()] == ["Bearer t-1", "Bearer t-1", "Bearer t-2"]

    def test_concurrent_calls_share_one_fetch(self) -> None:
        http = _Http(_token(), _ok(), _ok(), _ok())
        api = _api(http)

        async def scenario() -> None:
            await asyncio.gather(*(api.call("GET", _PATH) for _ in range(3)))

        asyncio.run(scenario())

        assert http.tokens_fetched() == 1

    def test_a_token_the_platform_rejects_is_replaced_once_and_the_call_repeated(self) -> None:
        http = _Http(_token("t-old"), _failed(99991663), _token("t-new"), _ok(done=True))
        time = _Time()

        assert _call(_api(http, time)) == {"done": True}

        assert [call["headers"]["Authorization"] for call in http.calls()] == ["Bearer t-old", "Bearer t-new"]
        assert time.slept == []

    def test_a_token_rejected_twice_is_reported_instead_of_looping(self) -> None:
        http = _Http(_token("t-old"), _failed(99991663), _token("t-new"), _failed(99991663))

        with pytest.raises(ApiError) as caught:
            _call(_api(http))

        assert caught.value.code == 99991663 and http.tokens_fetched() == 2

    def test_a_late_rejection_of_an_old_token_keeps_the_fresh_one(self) -> None:
        # 两个请求带着同一个旧凭证出去，先回来的那个已经换过了；后回来的再丢，丢的就是刚取的新凭证。
        http = _Http(_token("t-old"), _failed(99991663), _failed(99991663), _token("t-new"), _ok(), _ok())
        api = _api(http)

        async def scenario() -> None:
            await asyncio.gather(api.call("GET", _PATH), api.call("GET", _PATH))

        asyncio.run(scenario())

        assert http.tokens_fetched() == 2

    def test_wrong_app_credentials_surface_the_platforms_answer(self) -> None:
        http = _Http(_failed(10014, "app secret invalid"))

        with pytest.raises(ApiError) as caught:
            _call(_api(http))

        assert (caught.value.code, caught.value.message) == (10014, "app secret invalid")
        assert http.calls() == []

    def test_an_app_the_platform_policy_blocks_is_told_apart_and_not_asked_again(self) -> None:
        http = _Http(_failed(21001, "Access denied due to platform policy."))

        with pytest.raises(ApiError) as caught:
            _call(_api(http))

        assert (caught.value.code, caught.value.fault) == (21001, FAULT_APP_BLOCKED)
        assert (http.tokens_fetched(), http.calls()) == (1, [])

    def test_the_secret_never_appears_in_an_error(self) -> None:
        http = _Http(_failed(10014, "app secret invalid"))

        with pytest.raises(ApiError) as caught:
            _call(_api(http))

        assert "s3cret" not in str(caught.value)

    def test_lark_uses_its_own_domain(self) -> None:
        http = _Http(_token(), _ok())

        _call(_api(http, base_url=LARK_BASE_URL + "/"))

        assert [request["url"] for request in http.requests] == [
            "https://open.larksuite.com/open-apis/auth/v3/tenant_access_token/internal",
            f"https://open.larksuite.com{_PATH}",
        ]


class TestReplies:
    def test_a_reply_without_data_is_an_empty_mapping(self) -> None:
        assert _call(_api(_Http(_token(), _reply({"code": 0, "msg": "success"})))) == {}

    def test_a_flat_reply_is_returned_whole(self) -> None:
        http = _Http(_token(), _reply({"code": 0, "msg": "ok", "bot": {"open_id": "ou_bot"}}))

        assert asyncio.run(_api(http).call("GET", "/open-apis/bot/v3/info", flat=True))["bot"] == {"open_id": "ou_bot"}

    def test_success_is_judged_by_the_code_not_the_status(self) -> None:
        # 业务失败经常是 HTTP 200，也有 HTTP 400 带着 code 的。
        http = _Http(_token(), _failed(230001, "invalid receive_id", status=200))

        with pytest.raises(ApiError) as caught:
            _call(_api(http))

        assert (caught.value.code, caught.value.status, caught.value.fault) == (230001, 200, FAULT_REJECTED)

    def test_the_log_id_is_kept_for_support(self) -> None:
        by_header = _Http(_token(), _failed(230001, headers={"X-Tt-Logid": "log-h"}))
        by_body = _Http(_token(), _reply({"code": 230001, "msg": "x", "error": {"log_id": "log-b"}}))

        for http, log_id in ((by_header, "log-h"), (by_body, "log-b")):
            with pytest.raises(ApiError) as caught:
                _call(_api(http))
            assert caught.value.log_id == log_id and log_id in str(caught.value)

    @pytest.mark.parametrize("body", [b"<html>oops</html>", b"[1, 2]", b'{"msg": "no code"}', b'{"code": "0"}'])
    def test_a_reply_that_is_not_the_agreed_json_is_not_mistaken_for_success(self, body: bytes) -> None:
        with pytest.raises(MalformedReply):
            _call(_api(_Http(_token(), _reply(body))))

    def test_query_parameters_and_uploads_are_passed_through(self) -> None:
        http = _Http(_token(), _ok(image_key="img_1"))
        upload = Upload({"image_type": "message"}, "image", "a.png", b"\x89PNG")

        asyncio.run(_api(http).call("POST", "/open-apis/im/v1/images", params={"a": 1}, upload=upload, timeout=9.0))

        [call] = http.calls()
        assert (call["params"], call["upload"], call["timeout"], call["body"]) == ({"a": 1}, upload, 9.0, None)


class TestWaitingAndRetrying:
    def test_a_rate_limit_waits_as_long_as_the_platform_says(self) -> None:
        http = _Http(_token(), _failed(99991400, status=429, headers={"x-ogw-ratelimit-reset": "3"}), _ok(done=True))
        time = _Time()

        assert _call(_api(http, time)) == {"done": True}
        assert time.slept == [3.0]

    def test_older_endpoints_signal_the_rate_limit_with_a_400(self) -> None:
        http = _Http(_token(), _failed(99991400, status=400), _ok(done=True))
        time = _Time()

        assert _call(_api(http, time)) == {"done": True}
        assert time.slept == [1.0]

    def test_a_gateway_429_without_json_is_still_a_rate_limit(self) -> None:
        http = _Http(_token(), _reply(b"slow down", status=429, headers={"X-Ogw-Ratelimit-Reset": "2"}), _ok())
        time = _Time()

        _call(_api(http, time))

        assert time.slept == [2.0]

    def test_a_long_rate_limit_is_reported_instead_of_blocking_the_caller(self) -> None:
        http = _Http(_token(), _failed(99991400, status=429, headers={"x-ogw-ratelimit-reset": "52"}))
        time = _Time()

        with pytest.raises(ApiError) as caught:
            _call(_api(http, time))

        assert (caught.value.retry_after, caught.value.fault, time.slept) == (52.0, FAULT_RETRY, [])

    def test_the_per_target_throttle_waits_out_its_one_second_window(self) -> None:
        http = _Http(_token(), _failed(230020), _ok(done=True))
        time = _Time()

        assert _call(_api(http, time)) == {"done": True}
        assert time.slept == [1.1]

    @pytest.mark.parametrize("code", [230049, 231015])
    def test_a_request_still_in_flight_is_given_a_moment(self, code: int) -> None:
        http = _Http(_token(), _failed(code), _ok(done=True))
        time = _Time()

        assert _call(_api(http, time)) == {"done": True}
        assert time.slept == [0.5]

    def test_platform_faults_back_off_and_give_up_after_four_tries(self) -> None:
        http = _Http(_token(), _failed(1500), _failed(2200), _reply(b"bad gateway", status=502), _failed(1663))
        time = _Time()

        with pytest.raises(ApiError) as caught:
            _call(_api(http, time))

        assert caught.value.code == 1663 and len(http.calls()) == 4
        assert time.slept == [0.5, 1.0, 2.0]

    def test_a_gateway_error_page_is_retried(self) -> None:
        http = _Http(_token(), _reply(b"<html>502</html>", status=502), _ok(done=True))

        assert _call(_api(http)) == {"done": True}

    @pytest.mark.parametrize("code", [230001, 230025, 230011, 230002, 230013, 230022, 99991672])
    def test_what_a_retry_cannot_fix_is_reported_at_once(self, code: int) -> None:
        http = _Http(_token(), _failed(code))
        time = _Time()

        with pytest.raises(ApiError):
            _call(_api(http, time))

        assert len(http.calls()) == 1 and time.slept == []

    def test_a_lost_connection_is_retried_with_the_same_request(self) -> None:
        http = _Http(_token(), HttpFailed("timeout", sent=True), HttpFailed("refused", sent=False), _ok(done=True))
        time = _Time()

        assert _call(_api(http, time), body={"uuid": "u-1"}) == {"done": True}

        # 发送带着去重用的 uuid，原样再发不会发重。
        assert [call["body"] for call in http.calls()] == [{"uuid": "u-1"}] * 3
        assert time.slept == [0.5, 1.0]

    def test_a_connection_that_stays_down_reports_whether_anything_was_sent(self) -> None:
        http = _Http(_token(), *(HttpFailed("timeout", sent=True) for _ in range(4)))

        with pytest.raises(HttpFailed) as caught:
            _call(_api(http))

        assert caught.value.sent is True and len(http.calls()) == 4

    def test_a_token_fetch_that_fails_once_is_retried_like_any_request(self) -> None:
        http = _Http(HttpFailed("refused", sent=False), _token(), _ok(done=True))

        assert _call(_api(http)) == {"done": True}

    def test_a_token_that_cannot_be_fetched_is_not_swallowed(self) -> None:
        http = _Http(*(HttpFailed("refused", sent=False) for _ in range(4)))

        with pytest.raises(HttpFailed) as caught:
            _call(_api(http))

        assert caught.value.sent is False and http.calls() == []


class TestDownloads:
    def test_a_download_returns_the_bytes_and_what_the_headers_say(self) -> None:
        http = _Http(_token(), _reply(b"\x89PNG...", headers={
            "Content-Type": "image/png", "Content-Disposition": 'attachment; filename="a.png"',
        }))

        got = asyncio.run(_api(http).download("/open-apis/im/v1/messages/om_1/resources/img_1", params={"type": "image"}))

        assert (got.content, got.content_type, got.disposition) == (
            b"\x89PNG...", "image/png", 'attachment; filename="a.png"',
        )
        [call] = http.calls()
        assert (call["method"], call["params"], call["timeout"]) == ("GET", {"type": "image"}, TRANSFER_TIMEOUT_SEC)

    def test_a_failed_download_is_an_error_not_a_file(self) -> None:
        # 失败时应答体是带 code 的 JSON：存下来就成了一张打不开的图。
        http = _Http(_token(), _reply(
            {"code": 234043, "msg": "unsupported"}, status=400, headers={"Content-Type": "application/json"},
        ))

        with pytest.raises(ApiError) as caught:
            asyncio.run(_api(http).download("/x"))

        assert caught.value.code == 234043

    def test_a_file_that_is_itself_json_is_still_a_file(self) -> None:
        content = json.dumps({"code": 0, "rows": [1, 2]}).encode("utf-8")
        http = _Http(_token(), _reply(content, headers={"Content-Type": "application/json"}))

        assert asyncio.run(_api(http).download("/x")).content == content

    def test_a_download_survives_a_stale_token(self) -> None:
        http = _Http(
            _token("t-old"), _reply({"code": 99991663, "msg": "x"}, headers={"Content-Type": "application/json"}),
            _token("t-new"), _reply(b"data", headers={"Content-Type": "application/octet-stream"}),
        )

        assert asyncio.run(_api(http).download("/x")).content == b"data"

    def test_extra_headers_ride_along_with_the_token(self) -> None:
        http = _Http(_token(), _reply(b"part", status=206, headers={"Content-Type": "application/octet-stream"}))

        asyncio.run(_api(http).download("/x", headers={"Range": "bytes=0-9"}))

        assert http.calls()[0]["headers"] == {"Range": "bytes=0-9", "Authorization": "Bearer t-1"}


class TestFaultClasses:
    @pytest.mark.parametrize("code,fault", [
        (99991400, FAULT_RETRY), (230020, FAULT_RETRY), (230049, FAULT_RETRY), (1500, FAULT_RETRY),
        (230002, FAULT_TARGET_GONE), (234004, FAULT_TARGET_GONE), (232009, FAULT_TARGET_GONE),
        (230013, FAULT_USER_UNREACHABLE), (230053, FAULT_USER_UNREACHABLE), (230029, FAULT_USER_UNREACHABLE),
        (230101, FAULT_USER_UNREACHABLE),
        (230018, FAULT_SPEECH_DENIED), (230035, FAULT_SPEECH_DENIED),
        (99991672, FAULT_MISCONFIGURED), (230006, FAULT_MISCONFIGURED), (99991403, FAULT_MISCONFIGURED),
        (21001, FAULT_APP_BLOCKED),
        (230022, FAULT_CONTENT_BLOCKED), (230028, FAULT_CONTENT_BLOCKED),
        (230001, FAULT_REJECTED), (424242, FAULT_REJECTED),
    ])
    def test_each_code_lands_in_its_class(self, code: int, fault: str) -> None:
        assert fault_of(code) == fault
