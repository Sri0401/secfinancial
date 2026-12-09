import httpx
import pytest

from deallens.ingestion.sec.client import (
    RateLimiter,
    SecClient,
    SecPolicyError,
    validate_user_agent,
)

UA = "DealLens Test test@example.com"


@pytest.mark.parametrize("ua", ["", "python-httpx/0.27", "test@example.com", "Jane Doe"])
def test_user_agent_without_name_and_email_is_refused(ua: str) -> None:
    with pytest.raises(SecPolicyError):
        validate_user_agent(ua)


def test_valid_user_agent_is_accepted() -> None:
    assert validate_user_agent(f"  {UA} ") == UA


def test_rate_above_sec_limit_is_refused() -> None:
    with pytest.raises(SecPolicyError):
        SecClient(UA, max_rps=11)


def test_rate_limiter_spaces_calls() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(10, clock=lambda: now[0], sleep=sleep)
    for _ in range(5):
        limiter.wait()
    # 5 calls at 10/s: the first is immediate, the next four wait 0.1s each.
    assert slept == pytest.approx([0.1] * 4)
    assert now[0] == pytest.approx(0.4)


def test_declared_user_agent_is_sent() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["User-Agent"])
        return httpx.Response(200, content=b"ok")

    with SecClient(UA, transport=httpx.MockTransport(handler), sleep=lambda _: None) as client:
        assert client.get_bytes("https://www.sec.gov/x") == b"ok"
    assert seen == [UA]


def test_throttling_is_retried_with_backoff() -> None:
    responses = iter([httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(200)])
    slept: list[float] = []
    client = SecClient(
        UA,
        transport=httpx.MockTransport(lambda _: next(responses)),
        sleep=slept.append,
    )
    client.get_bytes("https://www.sec.gov/x")
    assert 3.0 in slept


def test_gives_up_after_max_retries() -> None:
    client = SecClient(
        UA,
        max_retries=2,
        transport=httpx.MockTransport(lambda _: httpx.Response(503)),
        sleep=lambda _: None,
    )
    with pytest.raises(httpx.HTTPStatusError):
        client.get_bytes("https://www.sec.gov/x")
