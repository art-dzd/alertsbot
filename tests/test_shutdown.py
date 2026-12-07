from __future__ import annotations

import asyncio
import importlib
import re
import socket
import sqlite3
import sys
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from alertsbot import telegram
from alertsbot.config import get_settings
from alertsbot.history import History

GRACEFUL_TIMEOUT_SECONDS = 1
PROXIES = "http://down-1:8080,http://down-2:8080,http://dead:8080"
# Продовое значение проверяется по юниту; поведение uvicorn — на коротком таймауте.


class HangingProxyClient:
    """Мёртвые прокси: первые отвечают отказом, последняя попытка висит до отмены."""

    proxy_attempts: list[str] = []
    entered = threading.Event()

    def __init__(
        self,
        *,
        timeout: float,
        trust_env: bool,
        proxy: str = "",
        limits: object | None = None,
    ) -> None:
        self.proxy = proxy

    async def aclose(self) -> None:
        return None

    async def post(self, url: str, json: dict[str, Any]) -> Any:
        self.proxy_attempts.append(self.proxy)
        if self.proxy != "http://dead:8080":
            raise httpx.ConnectError("proxy down")
        self.entered.set()
        await asyncio.Event().wait()


def load_app(monkeypatch: MonkeyPatch) -> Any:
    monkeypatch.setenv("ALERTS_ENV", "prod")
    monkeypatch.setenv("ALERTS_TOKEN", "shared-secret")
    monkeypatch.setenv("ALERTS_BOT_TOKEN", "123456:VERY_SECRET_TOKEN")
    monkeypatch.setenv("ALERTS_CHAT_ID", "-100")
    monkeypatch.setenv("TELEGRAM_PROXY_URLS", PROXIES)
    monkeypatch.setenv("TELEGRAM_PROXY_CIRCUIT_BREAKER_SECONDS", "0")
    get_settings.cache_clear()
    sys.modules.pop("alertsbot.app", None)
    return importlib.import_module("alertsbot.app")


def post_alert(port: int) -> None:
    try:
        with httpx.Client(timeout=5) as client:
            client.post(
                f"http://127.0.0.1:{port}/notify",
                headers={"X-Alerts-Token": "shared-secret"},
                json={"service": "billing", "title": "ошибка", "message": "упало"},
            )
    except httpx.HTTPError:
        # Остановка обрывает соединение: проверяем остановку, а не ответ.
        pass


def configured_shutdown_timeouts() -> tuple[float, float]:
    unit = (Path(__file__).resolve().parents[1] / "systemd" / "alertsbot.service").read_text()
    graceful = re.search(r"--timeout-graceful-shutdown\s+([0-9.]+)", unit)
    stop = re.search(r"^TimeoutStopSec=([0-9.]+)$", unit, re.MULTILINE)
    assert graceful is not None, "ExecStart без --timeout-graceful-shutdown"
    assert stop is not None, "в юните нет TimeoutStopSec"
    return float(graceful.group(1)), float(stop.group(1))


def test_shutdown_stops_while_proxy_rotation_is_stuck(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    graceful, stop = configured_shutdown_timeouts()
    assert 0 < graceful < stop
    app_module = load_app(monkeypatch)
    telegram.reset_proxy_circuit_breakers()
    HangingProxyClient.proxy_attempts = []
    HangingProxyClient.entered = threading.Event()
    monkeypatch.setattr("alertsbot.telegram.httpx.AsyncClient", HangingProxyClient)

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    port = listener.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            app_module.app,
            fd=listener.fileno(),
            timeout_graceful_shutdown=GRACEFUL_TIMEOUT_SECONDS,
            log_config=None,
            access_log=False,
        )
    )
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()
    try:
        request_thread = threading.Thread(target=post_alert, args=(port,), daemon=True)
        request_thread.start()
        assert HangingProxyClient.entered.wait(timeout=5), "запрос не дошёл до перебора прокси"

        started = time.monotonic()
        server.should_exit = True  # то же, что делает обработчик SIGTERM в uvicorn
        server_thread.join(timeout=4)
        elapsed = time.monotonic() - started
        request_thread.join(timeout=3)
    finally:
        listener.close()

    assert not server_thread.is_alive(), "uvicorn ждал зависшую отправку без graceful-таймаута"
    assert elapsed < 4
    assert HangingProxyClient.proxy_attempts == [
        "http://down-1:8080",
        "http://down-2:8080",
        "http://dead:8080",
    ]
    with closing(sqlite3.connect(str(tmp_path / "alerts.db"))) as db:
        assert db.execute("SELECT status, http_status, reason FROM alerts").fetchall() == [
            ("failed", 502, "cancelled")
        ]


def test_startup_turns_abandoned_pending_into_redelivery(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    app_module = load_app(monkeypatch)
    path = str(tmp_path / "alerts.db")
    store = History(path)
    pending_id = store.insert({"service": "billing", "message": "прерванный алерт"}, "test")
    sent_id = store.insert({"service": "billing", "message": "доставленный алерт"}, "test")
    assert pending_id is not None
    assert sent_id is not None
    assert store.finish(sent_id, "sent", 200, 200, "")

    with TestClient(app_module.app):
        pass

    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT status, http_status, reason FROM alerts WHERE id=?", (pending_id,)
        ).fetchone() == ("failed", 502, "process_interrupted")
        assert db.execute(
            "SELECT status, http_status FROM alerts WHERE id=?", (sent_id,)
        ).fetchone() == ("sent", 200)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="milliseconds")
    assert [row["id"] for row in store.redelivery_candidates(cutoff)] == [pending_id]
