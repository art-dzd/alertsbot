from __future__ import annotations

import importlib
import json
import logging
import sys
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pytest import LogCaptureFixture, MonkeyPatch

import alertsbot.logging as logging_module
from alertsbot.config import get_settings
from alertsbot.logging import JsonFormatter


def load_app_with_env(monkeypatch: MonkeyPatch, alerts_env: str) -> FastAPI:
    monkeypatch.setenv("ALERTS_ENV", alerts_env)
    monkeypatch.setenv("ALERTS_BOT_TOKEN", "123456:bot-token")
    monkeypatch.setenv("ALERTS_CHAT_ID", "-100")
    monkeypatch.setenv("ALERTS_TOKEN", "shared-secret")
    get_settings.cache_clear()
    sys.modules.pop("alertsbot.app", None)
    return cast(FastAPI, importlib.import_module("alertsbot.app").app)


def test_openapi_docs_are_disabled_in_prod(monkeypatch: MonkeyPatch) -> None:
    client = TestClient(load_app_with_env(monkeypatch, "prod"))

    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert client.get("/openapi.json").status_code == 404


def test_openapi_docs_are_enabled_outside_prod(monkeypatch: MonkeyPatch) -> None:
    client = TestClient(load_app_with_env(monkeypatch, "dev"))

    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_health_endpoint_stays_available_in_prod(monkeypatch: MonkeyPatch) -> None:
    client = TestClient(load_app_with_env(monkeypatch, "production"))

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_endpoint_stays_available_in_prod(monkeypatch: MonkeyPatch) -> None:
    client = TestClient(load_app_with_env(monkeypatch, "production"))

    response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_endpoint_reports_ready_with_valid_config(monkeypatch: MonkeyPatch) -> None:
    with TestClient(load_app_with_env(monkeypatch, "production")) as client:
        response = client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_startup_is_logged_as_process_start_with_the_full_version(
    monkeypatch: MonkeyPatch, caplog: LogCaptureFixture
) -> None:
    monkeypatch.setattr(logging_module, "VERSION", "a" * 40)
    caplog.set_level(logging.INFO, logger="alertsbot")
    with TestClient(load_app_with_env(monkeypatch, "prod")):
        pass

    starts = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "process_start"
    ]
    assert len(starts) == 1
    assert not [record for record in caplog.records if getattr(record, "event", None) == "startup"]
    data = json.loads(JsonFormatter().format(starts[0]))
    assert data["event"] == "process_start"
    assert data["version"] == "a" * 40
