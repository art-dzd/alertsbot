from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest
from pytest import LogCaptureFixture, MonkeyPatch, raises

from alertsbot import telegram
from alertsbot.config import Settings

FakeOutcome = Exception | int | tuple[int, dict[str, Any] | bytes | None]


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        url: str,
        json_data: dict[str, Any] | None = None,
        content: bytes | None = None,
    ) -> None:
        request = httpx.Request("POST", url)
        if content is not None:
            self.response = httpx.Response(status_code, request=request, content=content)
        elif json_data is None:
            self.response = httpx.Response(status_code, request=request)
        else:
            self.response = httpx.Response(status_code, request=request, json=json_data)

    @property
    def status_code(self) -> int:
        return self.response.status_code

    @property
    def content(self) -> bytes:
        return self.response.content

    def json(self) -> Any:
        return self.response.json()

    def raise_for_status(self) -> None:
        self.response.raise_for_status()


class FakeAsyncClient:
    expected_url = "https://api.telegram.org/bottoken/sendMessage"
    calls: list[str] = []
    outcomes: list[FakeOutcome] = []
    created_proxies: list[str] = []

    def __init__(
        self,
        *,
        timeout: float,
        trust_env: bool,
        proxy: str = "",
        limits: object | None = None,
    ) -> None:
        self.proxy = proxy
        self.timeout = timeout
        self.trust_env = trust_env
        self.created_proxies.append(proxy)

    async def __aenter__(self) -> FakeAsyncClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def aclose(self) -> None:
        return None

    async def post(self, url: str, json: dict[str, Any]) -> FakeResponse:
        assert url == self.expected_url
        assert json == {"chat_id": "chat", "text": "text", "disable_web_page_preview": True}
        self.calls.append(self.proxy)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome

        if isinstance(outcome, tuple):
            status_code, body = outcome
            if isinstance(body, bytes):
                return FakeResponse(status_code, url, content=body)
            return FakeResponse(status_code, url, body)

        return FakeResponse(outcome, url, {"ok": True} if outcome < 400 else None)


def setup_fake_client(monkeypatch: MonkeyPatch, outcomes: list[FakeOutcome]) -> None:
    telegram.reset_proxy_circuit_breakers()
    FakeAsyncClient.calls = []
    FakeAsyncClient.created_proxies = []
    FakeAsyncClient.outcomes = outcomes
    monkeypatch.setattr("alertsbot.telegram.httpx.AsyncClient", FakeAsyncClient)
    monkeypatch.setattr("alertsbot.telegram.time.monotonic", lambda: 1000.0)


def send_for_test(
    proxy_urls: tuple[str, ...],
    token: str = "token",
    client_pool: telegram.TelegramClientPool | None = None,
    stats: telegram.DeliveryStats | None = None,
) -> str:
    async def send() -> str:
        pool = client_pool or telegram.TelegramClientPool(1.0)
        FakeAsyncClient.expected_url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            return await telegram.send_message(
                token,
                "chat",
                "text",
                proxy_urls,
                60.0,
                client_pool=pool,
                stats=stats or telegram.DeliveryStats(),
            )
        finally:
            if client_pool is None:
                await pool.aclose()

    return asyncio.run(send())


def test_settings_prefers_proxy_url_list() -> None:
    settings = Settings(
        TELEGRAM_PROXY_URL="http://old-proxy:8888",
        TELEGRAM_PROXY_URLS=" http://primary:8888, http://reserve:8888 ",
    )

    assert settings.telegram_proxy_sequence == ("http://primary:8888", "http://reserve:8888")


def test_settings_keeps_single_proxy_backward_compatibility() -> None:
    settings = Settings(TELEGRAM_PROXY_URL="http://single-proxy:8888")

    assert settings.telegram_proxy_sequence == ("http://single-proxy:8888",)


def test_send_message_falls_back_after_connect_error(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [httpx.ConnectError("primary down"), 200])

    used_proxy = send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert used_proxy == "http://reserve:8888"
    assert FakeAsyncClient.calls == ["http://primary:8888", "http://reserve:8888"]


def test_send_message_retries_final_proxy_once(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(
        monkeypatch,
        [httpx.ConnectError("primary down"), httpx.ConnectError("reserve blip"), 200],
    )

    used_proxy = send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert used_proxy == "http://reserve:8888"
    assert FakeAsyncClient.calls == [
        "http://primary:8888",
        "http://reserve:8888",
        "http://reserve:8888",
    ]


def test_send_message_treats_success_without_ok_as_failed_proxy(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [(200, {"result": "proxy page"}), 200])

    used_proxy = send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert used_proxy == "http://reserve:8888"
    assert FakeAsyncClient.calls == ["http://primary:8888", "http://reserve:8888"]
    assert "http://primary:8888" in telegram._unhealthy_proxy_until


def test_send_message_treats_non_json_success_as_failed_proxy(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [(200, None), 200])

    assert send_for_test(("http://primary:8888", "http://reserve:8888")) == "http://reserve:8888"


def test_send_message_raises_when_no_proxy_confirms_delivery(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [(200, {"ok": False}), (200, {"ok": False})])

    with raises(telegram.TelegramBadResponseError):
        send_for_test(("http://primary:8888",))


def test_send_message_reports_error_detail_for_non_json_response(
    monkeypatch: MonkeyPatch,
) -> None:
    body = b"secret-body"
    setup_fake_client(monkeypatch, [(400, body)])
    stats = telegram.DeliveryStats()

    with raises(telegram.TelegramPayloadError):
        send_for_test(("http://primary:8888",), stats=stats)

    assert stats.error_code == 400
    assert stats.error_detail == "не JSON, 11 байт"


def test_send_message_reports_error_detail_for_success_without_ok(
    monkeypatch: MonkeyPatch,
) -> None:
    body = b'{"ok": false}'
    setup_fake_client(monkeypatch, [(200, body), (200, body)])
    stats = telegram.DeliveryStats()

    with raises(telegram.TelegramBadResponseError):
        send_for_test(("http://primary:8888",), stats=stats)

    assert stats.error_code == -1
    assert stats.error_detail == "JSON без description, 13 байт"


def test_send_message_leaves_error_detail_empty_without_response(
    monkeypatch: MonkeyPatch,
) -> None:
    setup_fake_client(
        monkeypatch,
        [httpx.ConnectError("primary down"), httpx.ConnectError("primary down")],
    )
    stats = telegram.DeliveryStats()

    with raises(httpx.ConnectError):
        send_for_test(("http://primary:8888",), stats=stats)

    assert stats.error_code is None
    assert stats.error_detail is None


def test_send_message_uses_circuit_breaker_after_failure(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [httpx.ConnectError("primary down"), 200])
    send_for_test(("http://primary:8888", "http://reserve:8888"))

    FakeAsyncClient.calls = []
    FakeAsyncClient.outcomes = [200]
    used_proxy = send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert used_proxy == "http://reserve:8888"
    assert FakeAsyncClient.calls == ["http://reserve:8888"]


def test_send_message_does_not_retry_payload_error(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [400])

    with raises(telegram.TelegramPayloadError):
        send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert FakeAsyncClient.calls == ["http://primary:8888"]


@pytest.mark.parametrize("status_code", [401, 403, 404])
def test_send_message_does_not_retry_permanent_error(
    monkeypatch: MonkeyPatch,
    status_code: int,
) -> None:
    setup_fake_client(monkeypatch, [status_code])

    with raises(telegram.TelegramPermanentError):
        send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert FakeAsyncClient.calls == ["http://primary:8888"]


def test_send_message_retries_5xx(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [502, 200])

    used_proxy = send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert used_proxy == "http://reserve:8888"
    assert FakeAsyncClient.calls == ["http://primary:8888", "http://reserve:8888"]


def test_send_message_retries_429_after_bounded_retry_after(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [(429, {"parameters": {"retry_after": 30}}), 200])
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("alertsbot.telegram.asyncio.sleep", record_sleep)

    used_proxy = send_for_test(("http://primary:8888",))

    assert used_proxy == "http://primary:8888"
    assert FakeAsyncClient.calls == ["http://primary:8888", "http://primary:8888"]
    assert sleeps == [10.0]


def test_send_message_raises_429_after_retry_is_exhausted(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(
        monkeypatch,
        [
            (429, {"parameters": {"retry_after": 30}}),
            (429, {"parameters": {"retry_after": 30}}),
        ],
    )
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("alertsbot.telegram.asyncio.sleep", record_sleep)

    with raises(telegram.TelegramRateLimitError):
        send_for_test(("http://primary:8888",))

    assert FakeAsyncClient.calls == ["http://primary:8888", "http://primary:8888"]
    assert sleeps == [10.0]


def test_send_message_ignores_non_numeric_retry_after(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [(429, {"parameters": {"retry_after": "5"}}), 200])
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("alertsbot.telegram.asyncio.sleep", record_sleep)

    used_proxy = send_for_test(("http://primary:8888",))

    assert used_proxy == "http://primary:8888"
    assert FakeAsyncClient.calls == ["http://primary:8888", "http://primary:8888"]
    assert sleeps == []


def test_send_message_tries_unhealthy_proxy_as_last_resort(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [httpx.ConnectError("primary down"), 200])
    telegram._mark_proxy_unhealthy("http://reserve:8888", 60.0)

    used_proxy = send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert used_proxy == "http://reserve:8888"
    assert FakeAsyncClient.calls == ["http://primary:8888", "http://reserve:8888"]


def test_send_message_does_not_ban_proxy_after_telegram_5xx(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [502, 200])
    send_for_test(("http://primary:8888", "http://reserve:8888"))

    FakeAsyncClient.calls = []
    FakeAsyncClient.outcomes = [200]
    used_proxy = send_for_test(("http://primary:8888", "http://reserve:8888"))

    assert used_proxy == "http://primary:8888"
    assert FakeAsyncClient.calls == ["http://primary:8888"]


def test_send_message_client_pool_keeps_proxy_fallback(monkeypatch: MonkeyPatch) -> None:
    setup_fake_client(monkeypatch, [httpx.ConnectError("primary down"), 200])
    client_pool = telegram.TelegramClientPool(timeout=1.0)

    try:
        used_proxy = send_for_test(
            ("http://primary:8888", "http://reserve:8888"),
            client_pool=client_pool,
        )
    finally:
        asyncio.run(client_pool.aclose())

    assert used_proxy == "http://reserve:8888"
    assert FakeAsyncClient.calls == ["http://primary:8888", "http://reserve:8888"]
    assert FakeAsyncClient.created_proxies == ["http://primary:8888", "http://reserve:8888"]


def test_send_message_logs_http_status_without_bot_token(
    monkeypatch: MonkeyPatch,
    caplog: LogCaptureFixture,
) -> None:
    secret_token = "123456:VERY_SECRET_TOKEN"
    setup_fake_client(monkeypatch, [502, 502])

    with caplog.at_level(logging.WARNING, logger="alertsbot.telegram"):
        with raises(httpx.HTTPStatusError):
            send_for_test(("http://primary:8888",), token=secret_token)

    assert secret_token not in caplog.text
    retries = [r for r in caplog.records if getattr(r, "event", None) == "telegram_retry"]
    assert len(retries) == 1
    assert vars(retries[0])["fields"]["status"] == 502
    assert vars(retries[0])["fields"]["outcome"] == "retry"
    assert vars(retries[0])["fields"]["error_code"] == 502
    assert vars(retries[0])["fields"]["error_detail"] == "не JSON, 0 байт"
