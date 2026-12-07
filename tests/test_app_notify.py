from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sqlite3
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pytest import LogCaptureFixture, MonkeyPatch

from alertsbot.config import get_settings
from alertsbot.history import History
from alertsbot.telegram import TelegramPayloadError, TelegramPermanentError, TelegramRateLimitError


@pytest.fixture
def notify_app(monkeypatch: MonkeyPatch) -> Iterator[tuple[Any, TestClient]]:
    monkeypatch.setenv("ALERTS_ENV", "prod")
    monkeypatch.setenv("ALERTS_TOKEN", "shared-secret")
    monkeypatch.setenv("ALERTS_BOT_TOKEN", "123456:VERY_SECRET_TOKEN")
    monkeypatch.setenv("ALERTS_CHAT_ID", "-100")
    get_settings.cache_clear()
    sys.modules.pop("alertsbot.app", None)
    app_module = importlib.import_module("alertsbot.app")
    app: FastAPI = app_module.app
    with TestClient(app) as client:
        yield app_module, client


def create_http_status_error(status_code: int, url: str) -> httpx.HTTPStatusError:
    response = httpx.Response(status_code, request=httpx.Request("POST", url))
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        return error

    raise AssertionError("Expected HTTPStatusError")


def sample_payload(details: str | None = None) -> dict[str, str]:
    payload = {
        "service": "billing",
        "title": "ошибка",
        "message": "упало",
    }
    if details is not None:
        payload["details"] = details

    return payload


def test_notify_accepts_valid_token(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    sent_messages: list[str] = []

    async def record_message(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        sent_messages.append(text)
        return ""

    monkeypatch.setattr(app_module, "send_message", record_message)

    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload(),
    )

    assert response.status_code == 200
    assert sent_messages == ["billing\nошибка\nупало"]


def test_notify_rejects_invalid_token(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    send_was_called = False

    async def record_call(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        nonlocal send_was_called
        send_was_called = True
        return ""

    monkeypatch.setattr(app_module, "send_message", record_call)

    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "wrong-secret"},
        json=sample_payload(),
    )

    assert response.status_code == 401
    assert send_was_called is False


def test_notify_truncates_long_details_before_telegram(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    sent_messages: list[str] = []

    async def record_message(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        sent_messages.append(text)
        return ""

    monkeypatch.setattr(app_module, "send_message", record_message)

    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload(details="x" * 5000),
    )

    sent_text = sent_messages[0]
    assert response.status_code == 200
    assert len(sent_text) == app_module.TELEGRAM_MESSAGE_LIMIT
    assert app_module.TRUNCATION_NOTICE in sent_text


def test_notify_truncates_field_over_limit(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app

    async def record_message(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        return ""

    monkeypatch.setattr(app_module, "send_message", record_message)

    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload(
            details="x" * (app_module.DETAILS_MAX_LENGTH + 1),
        ),
    )

    assert response.status_code == 200


def test_notify_logs_http_status_without_bot_token(
    monkeypatch: MonkeyPatch,
    caplog: LogCaptureFixture,
    notify_app: tuple[Any, TestClient],
) -> None:
    app_module, client = notify_app
    secret_token = "123456:VERY_SECRET_TOKEN"
    telegram_error = create_http_status_error(
        502,
        f"https://api.telegram.org/bot{secret_token}/sendMessage",
    )

    async def fail_send(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        raise telegram_error

    monkeypatch.setattr(app_module, "send_message", fail_send)

    with caplog.at_level(logging.WARNING, logger="alertsbot"):
        response = client.post(
            "/notify",
            headers={"X-Alerts-Token": "shared-secret"},
            json=sample_payload(),
        )

    assert response.status_code == 502
    assert secret_token not in caplog.text
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert done[0].levelno == logging.WARNING
    assert vars(done[0])["fields"]["outcome"] == "retry"
    assert vars(done[0])["fields"]["exception_type"] == "HTTPStatusError"
    assert vars(done[0])["fields"]["telegram_status"] == 502


def test_notify_maps_telegram_payload_error_to_422(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app

    async def fail_send(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        raise TelegramPayloadError("bad request", status_code=400)

    monkeypatch.setattr(app_module, "send_message", fail_send)

    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload(),
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "Telegram payload rejected"}


def test_notify_maps_telegram_permanent_error_to_424(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app

    async def fail_send(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        raise TelegramPermanentError("forbidden", status_code=403)

    monkeypatch.setattr(app_module, "send_message", fail_send)

    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload(),
    )

    assert response.status_code == 424
    assert response.json() == {"detail": "Permanent Telegram error"}
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert done[0].levelno == logging.ERROR
    assert vars(done[0])["fields"]["outcome"] == "error"


def test_notify_maps_exhausted_telegram_rate_limit_to_502(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app

    async def fail_send(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        raise TelegramRateLimitError(
            "rate limit",
            status_code=429,
            retry_after_seconds=30.0,
        )

    monkeypatch.setattr(app_module, "send_message", fail_send)

    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload(),
    )

    assert response.status_code == 502
    assert response.json() == {"detail": "Temporary Telegram error"}


def test_notify_reuses_event_id_without_duplicate_send(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    sent_messages: list[str] = []

    async def record_message(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        sent_messages.append(text)
        return ""

    monkeypatch.setattr(app_module, "send_message", record_message)
    payload = sample_payload() | {"event_id": "event-1"}

    first_response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )
    second_response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 200
    assert sent_messages == ["billing\nошибка\nупало"]


def test_notify_concurrent_event_id_posts_send_once(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, unused_client = notify_app
    send_calls = 0

    async def run_race() -> list[int]:
        nonlocal send_calls
        first_send_started = asyncio.Event()
        release_send = asyncio.Event()
        second_recorded = asyncio.Event()
        original_insert = app_module.history.insert
        insert_count = 0

        def insert(*args: Any, **kwargs: Any) -> int | None:
            nonlocal insert_count
            row_id: int | None = original_insert(*args, **kwargs)
            insert_count += 1
            if insert_count == 2:
                second_recorded.set()
            return row_id

        monkeypatch.setattr(app_module.history, "insert", insert)

        async def record_message(
            token: str,
            chat_id: str,
            text: str,
            proxy_urls: Sequence[str],
            circuit_breaker_seconds: float,
            **kwargs: object,
        ) -> str:
            nonlocal send_calls
            send_calls += 1
            first_send_started.set()
            await release_send.wait()
            return ""

        monkeypatch.setattr(app_module, "send_message", record_message)
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            payload = sample_payload() | {"event_id": "event-race"}
            first_request = asyncio.create_task(
                client.post(
                    "/notify",
                    headers={"X-Alerts-Token": "shared-secret"},
                    json=payload,
                ),
            )
            await first_send_started.wait()
            second_request = asyncio.create_task(
                client.post(
                    "/notify",
                    headers={"X-Alerts-Token": "shared-secret"},
                    json=payload,
                ),
            )
            await second_recorded.wait()
            release_send.set()
            responses = await asyncio.gather(first_request, second_request)

        return [response.status_code for response in responses]

    status_codes = asyncio.run(run_race())

    unused_client.close()
    assert status_codes == [200, 200]
    assert send_calls == 1


def test_notify_without_event_id_keeps_sending_each_request(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    sent_messages: list[str] = []

    async def record_message(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        sent_messages.append(text)
        return ""

    monkeypatch.setattr(app_module, "send_message", record_message)

    client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload(),
    )
    client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload(),
    )

    assert sent_messages == ["billing\nошибка\nупало", "billing\nошибка\nупало"]


def test_notify_forgets_event_id_after_ttl(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    sent_messages: list[str] = []
    now = 1000.0

    def monotonic() -> float:
        return now

    async def record_message(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        sent_messages.append(text)
        return ""

    monkeypatch.setattr(app_module.time, "monotonic", monotonic)
    monkeypatch.setattr(app_module, "send_message", record_message)
    payload = sample_payload() | {"event_id": "event-ttl"}

    client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, json=payload)
    client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, json=payload)
    now += app_module.IDEMPOTENCY_TTL_SECONDS + 1
    client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, json=payload)

    assert sent_messages == ["billing\nошибка\nупало", "billing\nошибка\nупало"]


def test_notify_replays_event_id_error_without_duplicate_send(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    send_calls = 0

    async def fail_send(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        nonlocal send_calls
        send_calls += 1
        raise TelegramPermanentError("forbidden", status_code=403)

    monkeypatch.setattr(app_module, "send_message", fail_send)
    payload = sample_payload() | {"event_id": "event-error"}

    first_response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )
    second_response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )

    assert first_response.status_code == 424
    assert second_response.status_code == 424
    assert send_calls == 1


def test_notify_passes_lifespan_client_pool_to_sender(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, unused_client = notify_app
    captured_pools: list[object] = []

    async def record_message(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        captured_pools.append(kwargs["client_pool"])
        return ""

    monkeypatch.setattr(app_module, "send_message", record_message)

    with TestClient(app_module.app) as client:
        response = client.post(
            "/notify",
            headers={"X-Alerts-Token": "shared-secret"},
            json=sample_payload(),
        )

    unused_client.close()
    assert response.status_code == 200
    assert captured_pools


def test_notify_retries_event_id_after_temporary_error(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    send_calls = 0

    async def fail_then_send(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        nonlocal send_calls
        send_calls += 1
        if send_calls == 1:
            raise httpx.ConnectError("telegram down")

        return ""

    monkeypatch.setattr(app_module, "send_message", fail_then_send)
    payload = sample_payload() | {"event_id": "event-temporary"}

    first_response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )
    second_response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )

    assert first_response.status_code == 502
    assert second_response.status_code == 200
    assert send_calls == 2


def test_notify_replays_event_id_payload_error_without_duplicate_send(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
) -> None:
    app_module, client = notify_app
    send_calls = 0

    async def reject_payload(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        nonlocal send_calls
        send_calls += 1
        raise TelegramPayloadError("bad payload", status_code=400)

    monkeypatch.setattr(app_module, "send_message", reject_payload)
    payload = sample_payload() | {"event_id": "event-payload"}

    first_response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )
    second_response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )

    assert first_response.status_code == 422
    assert second_response.status_code == 422
    assert send_calls == 1


def test_notify_evicts_oldest_event_id_when_cache_is_full(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    sent_event_ids: list[str] = []

    async def record_message(
        token: str,
        chat_id: str,
        text: str,
        proxy_urls: Sequence[str],
        circuit_breaker_seconds: float,
        **kwargs: object,
    ) -> str:
        sent_event_ids.append(text.splitlines()[0])
        return ""

    monkeypatch.setattr(app_module, "send_message", record_message)
    monkeypatch.setattr(app_module, "IDEMPOTENCY_MAX_RECORDS", 2)

    for event_id in ("event-1", "event-2", "event-3"):
        payload = sample_payload() | {"service": event_id, "event_id": event_id}
        client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, json=payload)

    evicted_payload = sample_payload() | {"service": "event-1", "event_id": "event-1"}
    cached_payload = sample_payload() | {"service": "event-3", "event_id": "event-3"}
    client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, json=evicted_payload)
    client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, json=cached_payload)

    assert sent_event_ids == ["event-1", "event-2", "event-3", "event-1"]
    assert len(app_module._idempotency_records) == 2


def test_notify_cleans_event_lock_after_unhandled_error(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app

    async def explode(payload: object, stats: object) -> dict[str, str]:
        raise RuntimeError("unexpected failure")

    monkeypatch.setattr(app_module, "_send_notify", explode)
    payload = sample_payload() | {"event_id": "event-crash"}

    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=payload,
    )
    assert response.status_code == 500
    assert response.headers["X-Request-ID"]
    assert history_rows(app_module)[0]["status"] == "failed"

    assert app_module._idempotency_locks == {}
    assert "event-crash" not in app_module._idempotency_records
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert done[0].levelno == logging.ERROR
    assert vars(done[0])["fields"]["outcome"] == "error"


def test_authorization_precedes_json_parsing(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    _, client = notify_app
    response = client.post("/notify", content="not json")
    assert response.status_code == 401


def history_rows(app_module: Any) -> list[dict[str, Any]]:
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(app_module.history.path)) as connection:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute("SELECT * FROM alerts ORDER BY id")]


def test_history_is_updated_after_send_and_cached_retry(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app

    async def send(*args: object, **kwargs: Any) -> str:
        kwargs["stats"].status = 200
        kwargs["stats"].attempts = 1
        kwargs["stats"].proxy = "direct"
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    payload = sample_payload() | {"event_id": "event-history"}
    response = client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, json=payload)
    assert response.status_code == 200

    row = history_rows(app_module)[0]
    assert (row["status"], row["http_status"], row["telegram_status"]) == ("sent", 200, 200)
    assert row["sent_at"].endswith("+00:00")
    assert row["client"] == "testclient"
    assert row["error_code"] is None
    assert row["error_detail"] is None
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert vars(done[0])["fields"]["history_id"] == row["id"]

    assert (
        client.post(
            "/notify", headers={"X-Alerts-Token": "shared-secret"}, json=payload
        ).status_code
        == 200
    )
    rows = history_rows(app_module)
    assert len(rows) == 2
    assert rows[1]["cached"] == 1
    assert rows[1]["sent_at"] == row["sent_at"]


def test_notify_response_is_sent_before_history_insert_finishes(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, _ = notify_app
    insert_started = threading.Event()
    release_insert = threading.Event()
    finish_started = threading.Event()
    release_finish = threading.Event()
    sent: list[str] = []
    real_insert: Callable[..., int | None] = app_module.history.insert
    real_finish: Callable[..., bool] = app_module.history.finish

    def slow_insert(
        payload: dict[str, Any], client_name: str, status: str = "pending"
    ) -> int | None:
        insert_started.set()
        assert release_insert.wait(5)
        return real_insert(payload, client_name, status)

    def slow_finish(*args: Any) -> bool:
        finish_started.set()
        assert release_finish.wait(5)
        return real_finish(*args)

    async def send(*args: object, **kwargs: Any) -> str:
        sent.append("ok")
        kwargs["stats"].status = 200
        return ""

    monkeypatch.setattr(app_module.history, "insert", slow_insert)
    monkeypatch.setattr(app_module.history, "finish", slow_finish)
    monkeypatch.setattr(app_module, "send_message", send)

    body = json.dumps(sample_payload()).encode()
    response_sent = threading.Event()
    response_status: list[int] = []

    async def scenario() -> None:
        delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal delivered
            if delivered:
                return {"type": "http.disconnect"}
            delivered = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def raw_send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                response_status.append(message["status"])
            elif message["type"] == "http.response.body":
                response_sent.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/notify",
            "raw_path": b"/notify",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"x-alerts-token", b"shared-secret"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }
        task = asyncio.create_task(app_module.app(scope, receive, raw_send))
        try:
            assert await asyncio.to_thread(insert_started.wait, 2)
            assert await asyncio.to_thread(response_sent.wait, 2)
            assert response_status == [200]
            assert sent == ["ok"]
            assert not task.done()
            release_insert.set()
            assert await asyncio.to_thread(finish_started.wait, 2)
            assert not task.done()
        finally:
            release_insert.set()
            release_finish.set()
        await asyncio.wait_for(task, 2)

    asyncio.run(scenario())
    rows = history_rows(app_module)
    assert len(rows) == 1
    assert (rows[0]["status"], rows[0]["http_status"]) == ("sent", 200)
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert vars(done[0])["fields"]["history_id"] == rows[0]["id"]


def test_insert_failure_preserves_delivery(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app
    calls = 0

    async def send(*args: object, **kwargs: object) -> str:
        nonlocal calls
        calls += 1
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    app_module.history.path = str(Path(app_module.history.path).parent)
    response = client.post(
        "/notify", headers={"X-Alerts-Token": "shared-secret"}, json=sample_payload()
    )
    assert response.status_code == 200
    assert calls == 1
    errors = [r for r in caplog.records if getattr(r, "event", None) == "history_error"]
    assert errors and all(r.levelno == logging.ERROR for r in errors)
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert vars(done[0])["fields"]["outcome"] == "fallback"
    assert "database_failure" in vars(done[0])["fields"]["reason"]


def test_finish_failure_preserves_delivery(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app
    original_path = app_module.history.path
    real_insert: Callable[..., int | None] = app_module.history.insert
    real_finish: Callable[..., bool] = app_module.history.finish
    inserted: list[int | None] = []

    def record_insert(
        payload: dict[str, Any], client_name: str, status: str = "pending"
    ) -> int | None:
        row_id = real_insert(payload, client_name, status)
        inserted.append(row_id)
        return row_id

    def fail_finish(*args: Any) -> bool:
        app_module.history.path = str(Path(original_path).parent)
        return real_finish(*args)

    async def send(*args: object, **kwargs: object) -> str:
        return ""

    monkeypatch.setattr(app_module.history, "insert", record_insert)
    monkeypatch.setattr(app_module.history, "finish", fail_finish)
    monkeypatch.setattr(app_module, "send_message", send)
    response = client.post(
        "/notify", headers={"X-Alerts-Token": "shared-secret"}, json=sample_payload()
    )
    assert response.status_code == 200
    assert inserted and inserted[0] is not None
    errors = [r for r in caplog.records if getattr(r, "event", None) == "history_error"]
    assert errors and all(r.levelno == logging.ERROR for r in errors)
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert vars(done[0])["fields"]["outcome"] == "fallback"
    assert "database_failure" in vars(done[0])["fields"]["reason"]


def test_history_error_keeps_request_id(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_module, client = notify_app

    async def send(*args: object, **kwargs: object) -> str:
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    app_module.configure_logging(app_module.settings.log_level)
    app_module.history.path = str(Path(app_module.history.path).parent)
    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret", "X-Request-ID": "incoming-123"},
        json=sample_payload(),
    )
    assert response.status_code == 200
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    errors = [record for record in records if record["event"] == "history_error"]
    assert errors and errors[0]["request_id"] == "incoming-123"


def test_insert_failure_on_temporary_error_is_logged(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app

    async def fail_send(*args: object, **kwargs: object) -> str:
        raise httpx.ConnectError("private")

    monkeypatch.setattr(app_module, "send_message", fail_send)
    app_module.history.path = str(Path(app_module.history.path).parent)
    response = client.post(
        "/notify", headers={"X-Alerts-Token": "shared-secret"}, json=sample_payload()
    )
    assert response.status_code == 502
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert vars(done[0])["fields"]["outcome"] == "retry"
    assert "database_failure" in vars(done[0])["fields"]["reason"]
    assert "private" not in caplog.text


@pytest.mark.parametrize("body", ["not json", "[]", '"private text"', "null", "5"])
def test_non_object_body_is_rejected_and_recorded(
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
    body: str,
) -> None:
    app_module, client = notify_app
    response = client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, content=body)
    assert response.status_code == 422
    row = history_rows(app_module)[0]
    assert (row["status"], row["http_status"], row["reason"]) == (
        "rejected",
        422,
        "invalid_json_object",
    )
    assert row["message"] is None
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert done[0].levelno == logging.WARNING
    assert "private text" not in caplog.text


def test_oversized_body_is_rejected_and_recorded(notify_app: tuple[Any, TestClient]) -> None:
    app_module, client = notify_app
    body = '{"service": "x", "message": "' + "a" * app_module.BODY_MAX_BYTES + '"}'
    response = client.post("/notify", headers={"X-Alerts-Token": "shared-secret"}, content=body)
    assert response.status_code == 413
    row = history_rows(app_module)[0]
    assert (row["status"], row["http_status"], row["reason"]) == (
        "rejected",
        413,
        "body_too_large",
    )
    assert row["message"] is None


@pytest.mark.parametrize("token", [None, "wrong-secret", ""])
def test_unauthorized_requests_are_recorded_as_rejected(
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
    token: str | None,
) -> None:
    app_module, client = notify_app
    headers = {} if token is None else {"X-Alerts-Token": token}
    response = client.post("/notify", headers=headers, content="broken json")
    assert response.status_code == 401
    [row] = history_rows(app_module)
    assert (row["status"], row["http_status"], row["reason"], row["client"]) == (
        "rejected",
        401,
        "unauthorized",
        "testclient",
    )
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert done[0].levelno == logging.WARNING
    assert vars(done[0])["fields"]["history_id"] == row["id"]


def test_empty_configured_secret_denies_request(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
) -> None:
    app_module, client = notify_app
    monkeypatch.setattr(app_module.settings, "alerts_token", "")
    response = client.post("/notify", headers={"X-Alerts-Token": ""}, json=sample_payload())
    assert response.status_code == 401
    [row] = history_rows(app_module)
    assert (row["reason"], row["service"], row["message"]) == ("unauthorized", None, None)


def test_missing_and_non_string_fields_are_delivered_with_warning(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app
    messages: list[str] = []

    async def send(token: str, chat: str, text: str, *args: object, **kwargs: object) -> str:
        messages.append(text)
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json={"service": 12, "details": ["detail"]},
    )
    assert response.status_code == 200
    assert messages == ['12\n[поле title отсутствует]\n[поле message отсутствует]\n\n["detail"]']
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert done[0].levelno == logging.WARNING
    assert vars(done[0])["fields"]["outcome"] == "fallback"
    assert "title:missing" in vars(done[0])["fields"]["reason"]


def test_tab_delivery_skips_telegram_and_does_not_shadow_alert(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    messages: list[str] = []

    async def send(token: str, chat: str, text: str, *args: object, **kwargs: object) -> str:
        messages.append(text)
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    payload = sample_payload() | {"event_id": "review:42:7"}
    headers = {"X-Alerts-Token": "shared-secret"}
    tab = client.post("/notify", headers=headers, json=payload | {"delivery": "tab"})
    alert = client.post("/notify", headers=headers, json=payload)
    assert tab.status_code == 200 and tab.json() == {"status": "sent"}
    assert alert.status_code == 200
    assert messages == ["billing\nошибка\nупало"]
    rows = history_rows(app_module)
    assert [(row["status"], row["reason"], row["cached"]) for row in rows] == [
        ("sent", "tab_only", 0),
        ("sent", "", 0),
    ]


def test_tab_delivery_reports_lost_row_when_history_fails(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient], caplog: LogCaptureFixture
) -> None:
    app_module, client = notify_app
    calls = 0

    async def send(*args: object, **kwargs: object) -> str:
        nonlocal calls
        calls += 1
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    app_module.history.path = str(Path(app_module.history.path).parent)
    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload() | {"delivery": "tab"},
    )
    assert response.status_code == 503 and calls == 0
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1 and done[0].levelno == logging.ERROR
    assert vars(done[0])["fields"]["reason"] == "database_failure"


def test_unknown_delivery_still_goes_to_telegram_with_warning(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app
    messages: list[str] = []

    async def send(token: str, chat: str, text: str, *args: object, **kwargs: object) -> str:
        messages.append(text)
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload() | {"delivery": "tabs"},
    )
    assert response.status_code == 200
    assert messages == ["billing\nошибка\nупало"]
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert done[0].levelno == logging.WARNING
    assert vars(done[0])["fields"]["reason"] == "delivery:unknown"


def test_long_event_ids_do_not_merge_and_history_keeps_full_text(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app
    messages: list[str] = []

    async def send(token: str, chat: str, text: str, *args: object, **kwargs: object) -> str:
        messages.append(text)
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    payload = {
        "service": "s" * 200,
        "title": "t" * 300,
        "message": "m" * 5000,
        "details": "d" * 9000,
    }
    ids = ["x" * 1000 + "1", "x" * 1000 + "2"]
    for event_id in [ids[0], ids[1], ids[0]]:
        assert (
            client.post(
                "/notify",
                headers={"X-Alerts-Token": "shared-secret"},
                json=payload | {"event_id": event_id},
            ).status_code
            == 200
        )
    assert len(messages) == 2
    assert all(len(message) <= 4096 for message in messages)
    assert messages[0].splitlines()[0] == "s" * 128
    assert messages[0].splitlines()[1] == "t" * 256
    rows = history_rows(app_module)
    assert len(rows) == 3
    assert rows[0]["message"] == payload["message"]
    assert rows[0]["details"] == payload["details"]
    assert rows[0]["event_id"] == ids[0]
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert all(vars(r)["fields"]["outcome"] == "fallback" for r in done)
    assert vars(done[0])["fields"]["event_id"] != vars(done[1])["fields"]["event_id"]
    assert vars(done[2])["fields"]["cached"] is True


@pytest.mark.parametrize(
    "error, status",
    [
        (TelegramPayloadError("private", status_code=400), 422),
        (TelegramPermanentError("private", status_code=403), 424),
        (httpx.ConnectError("private"), 502),
    ],
)
def test_history_records_failed_delivery(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    error: Exception,
    status: int,
) -> None:
    app_module, client = notify_app

    async def fail(*args: object, **kwargs: object) -> str:
        raise error

    monkeypatch.setattr(app_module, "send_message", fail)
    response = client.post(
        "/notify", headers={"X-Alerts-Token": "shared-secret"}, json=sample_payload()
    )
    assert response.status_code == status
    row = history_rows(app_module)[0]
    assert row["status"] == "failed"
    assert row["http_status"] == status
    assert row["sent_at"] is None
    assert "private" not in row["reason"]


def test_json_stdout_request_id_and_quiet_health(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    app_module, client = notify_app
    app_module.configure_logging(app_module.settings.log_level)

    async def send(*args: object, **kwargs: object) -> str:
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    client.get("/healthz")
    client.get("/readyz")
    assert capsys.readouterr().out == ""
    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret", "X-Request-ID": "incoming-123"},
        json=sample_payload(),
    )
    assert response.headers["X-Request-ID"] == "incoming-123"
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    done = [record for record in records if record["event"] == "notify_done"]
    assert len(records) == len(done) == 1
    assert done[0]["request_id"] == "incoming-123"
    assert done[0]["history_id"] == history_rows(app_module)[0]["id"]
    assert done[0]["service"] == "alertsbot"
    assert done[0]["alert_service"] == "billing"
    assert done[0]["http_status"] == 200
    assert done[0]["outcome"] == "ok"
    assert "упало" not in str(records)


def test_ready_reports_database_failure(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
) -> None:
    app_module, client = notify_app
    monkeypatch.setattr(app_module.history, "path", str(Path(app_module.history.path).parent))
    assert client.get("/healthz").status_code == 200
    assert client.get("/readyz").status_code == 503


def test_real_sender_retry_metadata_and_safe_provider_error(
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    import json

    app_module, client = notify_app
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert str(request.url) == (
            "https://api.telegram.org/bot123456:VERY_SECRET_TOKEN/sendMessage"
        )
        assert json.loads(request.content) == {
            "chat_id": "-100",
            "text": "billing\nошибка\nупало",
            "disable_web_page_preview": True,
        }
        if calls == 1:
            return httpx.Response(502, json={"error_code": 500, "description": "Bad Gateway"})
        return httpx.Response(200, json={"ok": True})

    app_module.app.state.telegram_client_pool._clients[""] = httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
    )
    response = client.post(
        "/notify", headers={"X-Alerts-Token": "shared-secret"}, json=sample_payload()
    )
    assert response.status_code == 200
    assert calls == 2
    retries = [r for r in caplog.records if getattr(r, "event", None) == "telegram_retry"]
    assert len(retries) == 1
    assert vars(retries[0])["fields"]["attempt"] == 1
    assert vars(retries[0])["fields"]["status"] == 502
    assert vars(retries[0])["fields"]["error_code"] == 500
    assert vars(retries[0])["fields"]["error_detail"] == "Bad Gateway"
    assert vars(retries[0])["fields"]["duration_ms"] >= 0
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    fields = vars(done[0])["fields"]
    assert (fields["outcome"], fields["attempts"], fields["proxy"]) == ("fallback", 2, "direct")
    assert fields["telegram_ms"] >= 0
    assert fields["error_code"] is None
    assert fields["error_detail"] is None
    assert "VERY_SECRET_TOKEN" not in caplog.text
    row = history_rows(app_module)[0]
    assert row["error_code"] is None
    assert row["error_detail"] is None


def test_notify_records_telegram_error_detail(
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app
    description = "Bad Request: message is too long"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": description}
        )

    app_module.app.state.telegram_client_pool._clients[""] = httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
    )
    response = client.post(
        "/notify", headers={"X-Alerts-Token": "shared-secret"}, json=sample_payload()
    )

    assert response.status_code == 422
    row = history_rows(app_module)[0]
    assert (row["status"], row["error_code"], row["error_detail"]) == (
        "failed",
        400,
        description,
    )
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    fields = vars(done[0])["fields"]
    assert fields["error_code"] == 400
    assert fields["error_detail"] == description


def test_notify_truncates_and_redacts_telegram_error_detail(
    notify_app: tuple[Any, TestClient],
    caplog: LogCaptureFixture,
) -> None:
    app_module, client = notify_app
    token = app_module.settings.alerts_bot_token
    description = "x" * 100 + token + "y" * 600

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"ok": False, "error_code": 400, "description": description}
        )

    app_module.app.state.telegram_client_pool._clients[""] = httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
    )
    response = client.post(
        "/notify", headers={"X-Alerts-Token": "shared-secret"}, json=sample_payload()
    )

    assert response.status_code == 422
    row = history_rows(app_module)[0]
    assert len(row["error_detail"]) == 500
    assert token not in row["error_detail"]
    assert "[redacted]" in row["error_detail"]
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    detail = vars(done[0])["fields"]["error_detail"]
    assert len(detail) == 500
    assert token not in detail
    assert token not in caplog.text


def test_slow_history_insert_does_not_block_next_send_or_health(
    monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]
) -> None:
    app_module, client = notify_app
    insert_started = threading.Event()
    release_insert = threading.Event()
    second_sent = threading.Event()
    calls = 0
    calls_lock = threading.Lock()
    sends = 0

    def slow_insert(
        payload: dict[str, Any], client_name: str, status: str = "pending"
    ) -> int:
        nonlocal calls
        with calls_lock:
            calls += 1
            call_number = calls
        if call_number == 1:
            insert_started.set()
            assert release_insert.wait(5)
            return 1
        return 2

    def fake_finish(*args: object, **kwargs: object) -> bool:
        return True

    async def fake_send(*args: object, **kwargs: object) -> str:
        nonlocal sends
        sends += 1
        if sends >= 2:
            second_sent.set()
        return ""

    monkeypatch.setattr(app_module.history, "insert", slow_insert)
    monkeypatch.setattr(app_module.history, "finish", fake_finish)
    monkeypatch.setattr(app_module, "send_message", fake_send)

    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(
            client.post,
            "/notify",
            headers={"X-Alerts-Token": "shared-secret"},
            json=sample_payload(),
        )
        assert insert_started.wait(2)
        second = pool.submit(
            client.post,
            "/notify",
            headers={"X-Alerts-Token": "shared-secret"},
            json=sample_payload(),
        )
        health = pool.submit(client.get, "/healthz")
        try:
            assert second_sent.wait(2)
            assert health.result(timeout=2).status_code == 200
        finally:
            release_insert.set()
        assert first.result(timeout=5).status_code == 200
        assert second.result(timeout=5).status_code == 200


def test_cancelled_notify_finishes_history_row(
    monkeypatch: MonkeyPatch,
    notify_app: tuple[Any, TestClient],
    tmp_path: Path,
    caplog: LogCaptureFixture,
) -> None:
    app_module, _ = notify_app
    store = History(str(tmp_path / "cancel.db"))
    real_insert = store.insert
    insert_started = threading.Event()
    release_insert = threading.Event()
    send_started = threading.Event()
    release_send = threading.Event()
    sent = False

    def slow_insert(
        payload: dict[str, Any], client: str, status: str = "pending"
    ) -> int | None:
        insert_started.set()
        assert release_insert.wait(5)
        return real_insert(payload, client, status)

    async def fake_send(*args: object, **kwargs: object) -> str:
        nonlocal sent
        send_started.set()
        await asyncio.to_thread(release_send.wait, 5)
        sent = True
        return ""

    monkeypatch.setattr(store, "insert", slow_insert)
    monkeypatch.setattr(app_module, "history", store)
    monkeypatch.setattr(app_module, "send_message", fake_send)

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            request = asyncio.create_task(
                client.post(
                    "/notify",
                    headers={"X-Alerts-Token": "shared-secret"},
                    json=sample_payload(),
                )
            )
            assert await asyncio.to_thread(insert_started.wait, 2)
            assert await asyncio.to_thread(send_started.wait, 2)
            request.cancel()
            await asyncio.sleep(0)  # отмена доходит до отправки
            release_insert.set()
            release_send.set()
            with pytest.raises(asyncio.CancelledError):
                await request

    asyncio.run(scenario())
    assert sent is False
    with sqlite3.connect(str(tmp_path / "cancel.db")) as db:
        row = db.execute("SELECT id, status, http_status FROM alerts").fetchone()
    assert row[1:] == ("failed", 502)
    done = [r for r in caplog.records if getattr(r, "event", None) == "notify_done"]
    assert len(done) == 1
    assert vars(done[0])["fields"]["history_id"] == row[0]
    assert vars(done[0])["fields"]["outcome"] == "cancelled"


@pytest.fixture
def redelivery_setup(monkeypatch: MonkeyPatch, notify_app: tuple[Any, TestClient]) -> Any:
    from datetime import datetime, timezone

    app_module, client = notify_app

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> FrozenDatetime:
            return cls(2026, 1, 2, 12, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(app_module, "datetime", FrozenDatetime)

    def add_row(
        event_id: str | None = None,
        created_at: str = "2026-01-02T11:30:00.000+00:00",
        status: str = "failed",
        http_status: int = 502,
        message: str = "упало",
    ) -> int:
        with sqlite3.connect(app_module.history.path) as db:
            cursor = db.execute(
                """INSERT INTO alerts (created_at, service, title, message, event_id, client,
                status, http_status, reason) VALUES (?, 'billing', 'ошибка', ?, ?, 'test', ?, ?,
                'telegram_temporary_error')""",
                (created_at, message, event_id, status, http_status),
            )
            assert cursor.lastrowid is not None
            return cursor.lastrowid

    assert client.portal is not None
    return app_module, client, add_row


def test_redelivery_success_and_cached_retry(
    monkeypatch: MonkeyPatch, redelivery_setup: Any
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row("event-1", message="x" * 5000)
    messages: list[str] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        messages.append(args[2])
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    client.portal.call(app_module._redelivery_pass)
    response = client.post("/notify", headers={"X-Alerts-Token": "shared-secret"},
                           json=sample_payload() | {"event_id": "event-1"})
    rows = history_rows(app_module)
    assert len(messages) == 1
    assert messages[0].startswith("Доставлено с опозданием: алерт от 02.01 14:30 МСК\nbilling\n")
    assert len(messages[0]) == 4096 and messages[0].endswith(app_module.TRUNCATION_NOTICE)
    assert rows[0]["status"] == "sent" and rows[0]["http_status"] == 502
    assert rows[0]["reason"] == "telegram_temporary_error;redelivered"
    assert rows[0]["sent_at"] is not None
    assert response.status_code == 200 and rows[1]["cached"] == 1


def test_redelivery_is_not_blocked_by_tab_row_with_same_event_id(
    monkeypatch: MonkeyPatch, redelivery_setup: Any
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row("review:42:7")
    messages: list[str] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        messages.append(args[2])
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    response = client.post(
        "/notify",
        headers={"X-Alerts-Token": "shared-secret"},
        json=sample_payload() | {"event_id": "review:42:7", "delivery": "tab"},
    )
    assert response.status_code == 200
    client.portal.call(app_module._redelivery_pass)
    assert len(messages) == 1 and messages[0].startswith("Доставлено с опозданием")
    assert history_rows(app_module)[0]["status"] == "sent"


def test_redelivery_temporary_failure_stops_pass(
    monkeypatch: MonkeyPatch, redelivery_setup: Any, caplog: LogCaptureFixture
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row()
    add_row()
    calls: list[int] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        raise httpx.ConnectError("secret should not appear")

    monkeypatch.setattr(app_module, "send_message", send)
    client.portal.call(app_module._redelivery_pass)
    assert len(calls) == 1
    assert [row["status"] for row in history_rows(app_module)] == ["failed", "failed"]
    records = [r for r in caplog.records if getattr(r, "event", None) == "redelivery_done"]
    assert len(records) == 1 and records[0].levelno == logging.WARNING
    assert records[0].__dict__["fields"]["reason"] == "telegram_temporary_error"


def test_redelivery_selects_only_recent_unresolved_502(
    monkeypatch: MonkeyPatch, redelivery_setup: Any
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row("delivered")
    add_row("delivered", "2026-01-02T11:31:00.000+00:00", "sent", 200)
    add_row(created_at="2026-01-01T11:59:59.000+00:00")
    add_row(status="sent", http_status=200)
    add_row(status="rejected", http_status=422)
    add_row(http_status=422)
    add_row(http_status=424)
    add_row("eligible")
    messages: list[str] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        messages.append(args[2])
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    client.portal.call(app_module._redelivery_pass)
    assert len(messages) == 1
    rows = history_rows(app_module)
    assert rows[0]["status"] == "failed" and rows[-1]["status"] == "sent"


def test_redelivery_no_duplicate_when_history_update_fails(
    monkeypatch: MonkeyPatch, redelivery_setup: Any, caplog: LogCaptureFixture
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row()
    calls: list[int] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    monkeypatch.setattr(app_module.history, "mark_redelivered", lambda *args: False)
    client.portal.call(app_module._redelivery_pass)
    client.portal.call(app_module._redelivery_pass)
    assert len(calls) == 1 and history_rows(app_module)[0]["status"] == "failed"
    records = [r for r in caplog.records if getattr(r, "event", None) == "redelivery_done"]
    assert len(records) == 1 and records[0].levelno == logging.WARNING
    assert records[0].__dict__["fields"]["outcome"] == "fallback"
    assert records[0].__dict__["fields"]["reason"] == "database_failure"


@pytest.mark.parametrize("event_id", ["same-event", None])
def test_redelivery_marks_copies_across_restart(
    monkeypatch: MonkeyPatch, redelivery_setup: Any, event_id: str | None
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row(event_id)
    add_row(event_id)
    calls: list[int] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    client.portal.call(app_module._redelivery_pass)
    app_module._redelivery_finished.clear()
    app_module._redelivery_attempts.clear()
    app_module._idempotency_records.clear()
    client.portal.call(app_module._redelivery_pass)
    rows = history_rows(app_module)
    assert len(calls) == 1
    assert [row["status"] for row in rows] == ["sent", "sent"]
    assert rows[0]["cached"] == 0 and rows[1]["cached"] == 1
    assert rows[0]["sent_at"] == rows[1]["sent_at"]
    assert all(row["reason"].endswith(";redelivered") for row in rows)


def test_redelivery_without_event_id_skips_later_success(
    monkeypatch: MonkeyPatch, redelivery_setup: Any
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row(message="уже доставлено")
    add_row(status="sent", http_status=200, message="уже доставлено")
    add_row(message="другой текст")
    messages: list[str] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        messages.append(args[2])
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    client.portal.call(app_module._redelivery_pass)
    assert len(messages) == 1 and messages[0].endswith("другой текст")
    assert [row["status"] for row in history_rows(app_module)] == ["failed", "sent", "sent"]


def test_redelivery_batch_limit_and_fairness(
    monkeypatch: MonkeyPatch, redelivery_setup: Any
) -> None:
    app_module, client, add_row = redelivery_setup
    for i in range(12):
        add_row(message=str(i))
    messages: list[str] = []
    failed = True

    async def send(*args: Any, **kwargs: Any) -> str:
        nonlocal failed
        messages.append(args[2])
        if failed:
            failed = False
            raise httpx.ConnectError("temporary")
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    client.portal.call(app_module._redelivery_pass)
    client.portal.call(app_module._redelivery_pass)
    assert len(messages) == 11
    assert messages[1].endswith("\n1")
    assert sum(row["status"] == "sent" for row in history_rows(app_module)) == 10


def test_redelivery_permanent_error_is_not_repeated(
    monkeypatch: MonkeyPatch, redelivery_setup: Any
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row()
    calls: list[int] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        calls.append(1)
        raise TelegramPermanentError("private", status_code=403)

    monkeypatch.setattr(app_module, "send_message", send)
    client.portal.call(app_module._redelivery_pass)
    client.portal.call(app_module._redelivery_pass)
    assert len(calls) == 1 and history_rows(app_module)[0]["status"] == "failed"


def test_notify_other_event_does_not_wait_for_redelivery(
    monkeypatch: MonkeyPatch, redelivery_setup: Any
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row("old-event")

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def send(*args: Any, **kwargs: Any) -> str:
            if args[2].startswith("Доставлено с опозданием"):
                started.set()
                await release.wait()
            return ""

        monkeypatch.setattr(app_module, "send_message", send)
        task = asyncio.create_task(app_module._redelivery_pass())
        try:
            await asyncio.wait_for(started.wait(), 2)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_module.app),
                                         base_url="http://test") as http:
                response = await asyncio.wait_for(http.post(
                    "/notify", headers={"X-Alerts-Token": "shared-secret"},
                    json=sample_payload() | {"event_id": "new-event"},
                ), 2)
            assert response.status_code == 200 and not task.done()
        finally:
            release.set()
            await task

    client.portal.call(scenario)


def test_redelivery_and_live_request_same_event_send_once(
    monkeypatch: MonkeyPatch, redelivery_setup: Any
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row("same-event")

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        messages: list[str] = []
        request_started = asyncio.Event()
        original_send = app_module._send_notify_once_per_event

        async def send_once(payload: Any, stats: Any) -> Any:
            request_started.set()
            return await original_send(payload, stats)

        async def send(*args: Any, **kwargs: Any) -> str:
            messages.append(args[2])
            started.set()
            await release.wait()
            return ""

        monkeypatch.setattr(app_module, "send_message", send)
        monkeypatch.setattr(app_module, "_send_notify_once_per_event", send_once)
        task = asyncio.create_task(app_module._redelivery_pass())
        request_task: asyncio.Task[httpx.Response] | None = None
        try:
            await asyncio.wait_for(started.wait(), 2)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_module.app), base_url="http://test"
            ) as http:
                request_task = asyncio.create_task(http.post(
                    "/notify", headers={"X-Alerts-Token": "shared-secret"},
                    json=sample_payload() | {"event_id": "same-event"},
                ))
                await asyncio.wait_for(request_started.wait(), 2)
                assert not request_task.done()
                release.set()
                response = await asyncio.wait_for(request_task, 2)
                assert response.status_code == 200
        finally:
            release.set()
            await task
        assert len(messages) == 1
        assert history_rows(app_module)[1]["cached"] == 1

    client.portal.call(scenario)


def test_redelivery_skips_broken_row_and_delivers_the_rest(
    monkeypatch: MonkeyPatch, redelivery_setup: Any, caplog: LogCaptureFixture
) -> None:
    app_module, client, add_row = redelivery_setup
    add_row(created_at="2026-01-02 испорчено", message="испорченная запись")
    add_row()
    messages: list[str] = []

    async def send(*args: Any, **kwargs: Any) -> str:
        messages.append(args[2])
        return ""

    monkeypatch.setattr(app_module, "send_message", send)
    client.portal.call(app_module._redelivery_pass)
    client.portal.call(app_module._redelivery_pass)
    assert len(messages) == 1
    assert [row["status"] for row in history_rows(app_module)] == ["failed", "sent"]
    errors = [r for r in caplog.records if getattr(r, "event", None) == "redelivery_error"]
    assert len(errors) == 1 and errors[0].__dict__["fields"]["history_id"] == 1
    assert errors[0].__dict__["fields"]["reason"] == "redelivery_row_failed"
