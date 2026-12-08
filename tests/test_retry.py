import httpx
import pytest

from discovery.retry import is_transient_http, with_retries


def test_retries_then_succeeds():
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise httpx.ConnectError("down")
        return "ok"

    delays = []
    assert with_retries(fn, attempts=3, base_delay=1.0, retry_on=is_transient_http, sleep=delays.append) == "ok"
    assert len(calls) == 3 and len(delays) == 2 and delays[1] > delays[0] * 0.5


def test_on_retry_called_with_attempt_and_delay():
    seen = []

    def fn():
        if not seen:
            raise httpx.ReadTimeout("slow")
        return 1

    with_retries(fn, attempts=2, base_delay=0, retry_on=is_transient_http, sleep=lambda d: None,
                 on_retry=lambda n, e, d: seen.append((n, type(e).__name__, d)))
    assert seen == [(1, "ReadTimeout", 0)]


def test_gives_up_and_reraises_last():
    def fn():
        raise httpx.ConnectError("x")

    with pytest.raises(httpx.ConnectError):
        with_retries(fn, attempts=2, base_delay=0, retry_on=is_transient_http, sleep=lambda d: None)


def test_non_transient_not_retried():
    calls = []

    def fn():
        calls.append(1)
        raise ValueError("bad")

    with pytest.raises(ValueError):
        with_retries(fn, attempts=3, base_delay=0, retry_on=is_transient_http, sleep=lambda d: None)
    assert calls == [1]


@pytest.mark.parametrize("code,expected", [(429, True), (500, True), (503, True), (404, False), (403, False)])
def test_status_codes(code, expected):
    req = httpx.Request("GET", "https://a.example")
    e = httpx.HTTPStatusError("x", request=req, response=httpx.Response(code, request=req))
    assert is_transient_http(e) is expected


def test_ddgs_timeout_and_ratelimit_are_transient():
    class TimeoutException(Exception):
        pass

    class RatelimitException(Exception):
        pass

    assert is_transient_http(TimeoutException("t")) and is_transient_http(RatelimitException("r"))
    assert not is_transient_http(RuntimeError("no results found"))
