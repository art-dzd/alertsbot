"""Авторизация, история и синхронная доставка уведомления в Telegram."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, TypeVar
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.background import BackgroundTask

from alertsbot.config import get_settings
from alertsbot.history import History
from alertsbot.logging import VERSION, configure_logging, exception_fields, request_id, utc_now
from alertsbot.telegram import (
    DeliveryStats,
    TelegramClientPool,
    TelegramPayloadError,
    TelegramPermanentError,
    send_message,
)

TELEGRAM_MESSAGE_LIMIT = 4096
TRUNCATION_NOTICE = "\n\n[сообщение усечено до лимита Telegram]"
SERVICE_MAX_LENGTH = 128
TITLE_MAX_LENGTH = 256
MESSAGE_MAX_LENGTH = 4096
DETAILS_MAX_LENGTH = 8192
EVENT_ID_MAX_LENGTH = 128
# Поля и так режутся под Telegram; лимит защищает память и историю от мусорного клиента.
BODY_MAX_BYTES = 1024 * 1024
IDEMPOTENCY_TTL_SECONDS = 3600.0
IDEMPOTENCY_MAX_RECORDS = 10_000
CACHEABLE_ERROR_STATUS_CODES = frozenset({422, 424})
REDELIVERY_INTERVAL_SECONDS = 60
REDELIVERY_MAX_AGE = timedelta(hours=24)
REDELIVERY_BATCH_SIZE = 10
MOSCOW = timezone(timedelta(hours=3))
# Только история: строку во вкладку приносит пересыльщик, в Telegram не шлём.
TAB_DELIVERY = "tab"
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class NotifyResult:
    status_code: int
    body: dict[str, str]
    reason: str = ""
    telegram_status: int | None = None
    sent_at: str | None = None


@dataclass(frozen=True, slots=True)
class IdempotencyRecord:
    result: NotifyResult
    expires_at: float


@dataclass(slots=True)
class EventLockEntry:
    lock: asyncio.Lock
    refs: int = 0


class NotifyRequest(BaseModel):
    service: str
    title: str
    message: str
    details: str | None = None
    event_id: str | None = None
    tab_only: bool = False


configure_logging("INFO")
logger = logging.getLogger("alertsbot")
try:
    settings = get_settings()
except ValidationError as error:
    logger.error(
        "Некорректная конфигурация",
        extra={
            "event": "startup_failed",
            "fields": {"reason": "invalid_configuration", **exception_fields(error)},
        },
    )
    raise SystemExit(1) from None
configure_logging(settings.log_level, (settings.alerts_bot_token, settings.alerts_token))
history = History(settings.db_path)
_idempotency_records: dict[str, IdempotencyRecord] = {}
_idempotency_locks: dict[str, EventLockEntry] = {}
_idempotency_index_lock = asyncio.Lock()
_redelivery_finished: set[int] = set()
_redelivery_attempts: dict[int, int] = {}


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
    fastapi_app.state.telegram_client_pool = TelegramClientPool(settings.request_timeout_seconds)
    history.cleanup()
    if VERSION == "unknown":
        logger.error("Версия выпуска неизвестна", extra={"event": "version_unavailable"})
    logger.info("Сервис запущен", extra={"event": "process_start"})
    _redelivery_finished.clear()
    _redelivery_attempts.clear()
    redelivery_task = asyncio.create_task(_redelivery_loop())
    try:
        yield
    finally:
        redelivery_task.cancel()
        try:
            await redelivery_task
        except asyncio.CancelledError:
            pass
        await fastapi_app.state.telegram_client_pool.aclose()


app = FastAPI(
    title="alertsbot",
    docs_url=None if settings.is_production else "/docs",
    redoc_url=None if settings.is_production else "/redoc",
    openapi_url=None if settings.is_production else "/openapi.json",
    lifespan=lifespan,
)


def _is_authorized(provided_token: str | None) -> bool:
    return (
        bool(settings.alerts_token)
        and provided_token is not None
        and secrets.compare_digest(
            provided_token.encode(),
            settings.alerts_token.encode(),
        )
    )


def normalize_payload(data: dict[str, Any]) -> tuple[NotifyRequest, list[str]]:
    values: dict[str, Any] = {}
    reasons: list[str] = []
    for field in ("service", "title", "message", "details", "event_id"):
        value = data.get(field)
        if value is None:
            if field in {"details", "event_id"}:
                values[field] = None
                continue
            value = f"[поле {field} отсутствует]"
            reasons.append(f"{field}:missing")
        elif not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=True)
            reasons.append(f"{field}:converted")
        if not value.strip():
            value = None if field in {"details", "event_id"} else f"[поле {field} пустое]"
            reasons.append(f"{field}:empty")
        values[field] = value
    # Полный текст остаётся в истории. Усекается только представление для Telegram.
    for field, limit in (
        ("service", SERVICE_MAX_LENGTH),
        ("title", TITLE_MAX_LENGTH),
        ("message", MESSAGE_MAX_LENGTH),
        ("details", DETAILS_MAX_LENGTH),
    ):
        if values[field] is not None and len(values[field]) > limit:
            reasons.append(f"{field}:truncated")
    if values["event_id"] is not None and len(values["event_id"]) > EVENT_ID_MAX_LENGTH:
        reasons.append("event_id:hashed")
    delivery = data.get("delivery")
    if delivery is not None and delivery != TAB_DELIVERY:
        # Неизвестное значение не должно глушить алерт: он уходит в Telegram, как без поля.
        reasons.append("delivery:unknown")
    payload = NotifyRequest(**values, tab_only=delivery == TAB_DELIVERY)
    if len(_alert_text(payload)) > TELEGRAM_MESSAGE_LIMIT:
        reasons.append("telegram_text:truncated")
    return payload, reasons


def _alert_text(payload: NotifyRequest) -> str:
    text = (
        f"{payload.service[:SERVICE_MAX_LENGTH]}\n{payload.title[:TITLE_MAX_LENGTH]}\n"
        f"{payload.message[:MESSAGE_MAX_LENGTH]}"
    )
    if payload.details:
        text += f"\n\n{payload.details[:DETAILS_MAX_LENGTH]}"
    return text


def format_alert(payload: NotifyRequest, prefix: str = "") -> str:
    text = prefix + _alert_text(payload)
    if len(text) <= TELEGRAM_MESSAGE_LIMIT:
        return text
    return text[: TELEGRAM_MESSAGE_LIMIT - len(TRUNCATION_NOTICE)] + TRUNCATION_NOTICE


def _event_key(event_id: str) -> str:
    return hashlib.sha256(event_id.encode("utf-8", errors="surrogatepass")).hexdigest()


def _logged_event_id(event_id: str | None) -> str | None:
    if event_id is not None and len(event_id) > EVENT_ID_MAX_LENGTH:
        return "sha256:" + _event_key(event_id)
    return event_id


def _prune_expired_idempotency_records(now: float) -> None:
    for event_id in list(_idempotency_records):
        if _idempotency_records[event_id].expires_at <= now:
            del _idempotency_records[event_id]


@asynccontextmanager
async def _hold_event_lock(event_id: str) -> AsyncIterator[None]:
    async with _idempotency_index_lock:
        _prune_expired_idempotency_records(time.monotonic())
        entry = _idempotency_locks.get(event_id)
        if entry is None:
            entry = EventLockEntry(lock=asyncio.Lock())
            _idempotency_locks[event_id] = entry
        entry.refs += 1
    try:
        async with entry.lock:
            yield
    finally:
        async with _idempotency_index_lock:
            entry.refs -= 1
            if entry.refs <= 0:
                _idempotency_locks.pop(event_id, None)


def _remember_notify_result(event_id: str, result: NotifyResult) -> None:
    while len(_idempotency_records) >= IDEMPOTENCY_MAX_RECORDS:
        _idempotency_records.pop(next(iter(_idempotency_records)))
    _idempotency_records[event_id] = IdempotencyRecord(
        result=result,
        expires_at=time.monotonic() + IDEMPOTENCY_TTL_SECONDS,
    )


async def _history_write(operation: Callable[..., T], *args: Any) -> tuple[T, bool]:
    """Доводит запись истории до конца, даже если запрос отменили."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(task), False
    except asyncio.CancelledError:
        return await task, True


async def _await_insert(
    insert_task: asyncio.Task[tuple[int | None, bool]],
) -> int | None:
    """Дожидается строки истории, не оставляя запрос без итога при отмене."""
    try:
        try:
            row_id, _ = await asyncio.shield(insert_task)
        except asyncio.CancelledError:
            row_id, _ = await insert_task
    except Exception as error:
        logger.error("История алертов недоступна", extra={
            "event": "history_error", "fields": {
                "reason": "database_failure", **exception_fields(error),
            },
        })
        return None
    return row_id


async def _finish_history(
    row_id: int,
    result: NotifyResult,
    outcome: str,
    reason: str,
    stats: DeliveryStats,
) -> tuple[str, str]:
    updated, _ = await _history_write(
        history.finish,
        row_id,
        "rejected"
        if outcome == "rejected"
        else "sent"
        if result.status_code == 200
        else "failed",
        result.status_code,
        result.telegram_status,
        reason,
        result.sent_at,
        stats.cached,
        stats.error_code,
        stats.error_detail,
    )
    if not updated and result.status_code == 200:
        outcome = "fallback"
        if "database_failure" not in reason:
            reason = ";".join(filter(None, [reason, "database_failure"]))
    return outcome, reason


def _log_notify_done(
    *,
    started: float,
    result: NotifyResult,
    outcome: str,
    reason: str,
    row_id: int | None,
    payload: NotifyRequest | None,
    client: str,
    stats: DeliveryStats,
) -> None:
    level = (
        logging.ERROR
        if outcome == "error"
        else (logging.WARNING if outcome in {"fallback", "rejected", "retry"} else logging.INFO)
    )
    logger.log(
        level,
        "Запрос уведомления завершён",
        extra={
            "event": "notify_done",
            "fields": {
                "outcome": outcome,
                "reason": reason,
                "history_id": row_id,
                "event_id": _logged_event_id(payload.event_id) if payload else None,
                "alert_service": payload.service[:SERVICE_MAX_LENGTH] if payload else None,
                "client": client,
                "method": "POST",
                "route": "/notify",
                "http_status": result.status_code,
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
                "telegram_ms": stats.telegram_ms,
                "proxy": stats.proxy,
                "attempts": stats.attempts,
                "cached": stats.cached,
                "telegram_status": result.telegram_status,
                "error_code": stats.error_code,
                "error_detail": stats.error_detail,
                "exception_type": None,
                **exception_fields(stats.exception),
            },
        },
    )


async def _finish_deferred(
    work_id: str,
    insert_task: asyncio.Task[tuple[int | None, bool]],
    started: float,
    result: NotifyResult,
    outcome: str,
    reason: str,
    stats: DeliveryStats,
    payload: NotifyRequest,
    client: str,
) -> None:
    """Пишет итог и notify_done после ответа, когда insert уже точно начат."""
    context_token = request_id.set(work_id)
    cancelled = False
    try:
        try:
            try:
                row_id, _ = await asyncio.shield(insert_task)
            except asyncio.CancelledError:
                cancelled = True
                row_id, _ = await insert_task
        except Exception as error:
            logger.error("История алертов недоступна", extra={
                "event": "history_error", "fields": {
                    "reason": "database_failure", **exception_fields(error),
                },
            })
            row_id = None
        if row_id is None:
            if result.status_code == 200:
                outcome = "fallback"
                if "database_failure" not in reason:
                    reason = ";".join(filter(None, [reason, "database_failure"]))
        else:
            outcome, reason = await _finish_history(row_id, result, outcome, reason, stats)
        _log_notify_done(
            started=started,
            result=result,
            outcome=outcome,
            reason=reason,
            row_id=row_id,
            payload=payload,
            client=client,
            stats=stats,
        )
    finally:
        request_id.reset(context_token)
    if cancelled:
        raise asyncio.CancelledError


async def _send_notify(
    payload: NotifyRequest, stats: DeliveryStats, prefix: str = ""
) -> NotifyResult:
    if payload.tab_only:
        return NotifyResult(200, {"status": "sent"}, "tab_only", sent_at=utc_now())
    started = time.monotonic()
    try:
        await send_message(
            settings.alerts_bot_token,
            settings.alerts_chat_id,
            format_alert(payload, prefix),
            settings.telegram_proxy_sequence,
            settings.telegram_proxy_circuit_breaker_seconds,
            client_pool=app.state.telegram_client_pool,
            stats=stats,
        )
    except TelegramPayloadError as error:
        stats.status = error.status_code
        return NotifyResult(
            422, {"detail": "Telegram payload rejected"}, "telegram_payload_rejected", stats.status
        )
    except TelegramPermanentError as error:
        stats.status = error.status_code
        return NotifyResult(
            424, {"detail": "Permanent Telegram error"}, "telegram_permanent_error", stats.status
        )
    except Exception as error:
        stats.exception = error
        if isinstance(error, httpx.HTTPStatusError):
            stats.status = error.response.status_code
        # В итог идёт тип и безопасная причина; URL/текст исключения не выводятся.
        return NotifyResult(
            502, {"detail": "Temporary Telegram error"}, "telegram_temporary_error", stats.status
        )
    finally:
        stats.telegram_ms = round((time.monotonic() - started) * 1000, 3)
    return NotifyResult(200, {"status": "sent"}, telegram_status=stats.status, sent_at=utc_now())


async def _redeliver_row(row: dict[str, Any], now: datetime) -> int | None:
    row_id: int = row["id"]
    event_id: str | None = row["event_id"]
    payload = NotifyRequest(**{key: row[key] for key in (
        "service", "title", "message", "details", "event_id"
    )})
    created_at = datetime.fromisoformat(row["created_at"])
    stats = DeliveryStats()
    key = _event_key(event_id) if event_id is not None else None

    result: NotifyResult | None = None
    updated = True
    async with (_hold_event_lock(key) if key is not None else nullcontext()):
        cached = _idempotency_records.get(key) if key is not None else None
        if cached is not None and cached.expires_at > time.monotonic():
            _redelivery_finished.add(row_id)
        else:
            _redelivery_attempts[row_id] = _redelivery_attempts.get(row_id, 0) + 1
            local_time = created_at.astimezone(MOSCOW)
            prefix = f"Доставлено с опозданием: алерт от {local_time:%d.%m %H:%M} МСК\n"
            result = await _send_notify(payload, stats, prefix)
            if result.status_code != 502:
                _redelivery_finished.add(row_id)
            if result.status_code == 200:
                if key is not None:
                    _remember_notify_result(key, result)
                cutoff = (now - REDELIVERY_MAX_AGE).isoformat(timespec="milliseconds")
                updated, cancelled = await _history_write(
                    history.mark_redelivered, row_id, result.sent_at, cutoff
                )
                if cancelled:
                    raise asyncio.CancelledError
    reason = "event_cached" if result is None else result.reason
    outcome = "skipped" if result is None else "ok" if result.status_code == 200 else "error"
    if result is not None and result.status_code == 200 and not updated:
        outcome, reason = "fallback", "database_failure"
    level = logging.WARNING if outcome == "fallback" or (
        result is not None and result.status_code == 502
    ) else logging.ERROR if outcome == "error" else logging.INFO
    logger.log(level, "Досылка алерта завершена", extra={
        "event": "redelivery_done", "fields": {
            "outcome": outcome, "reason": reason, "history_id": row_id,
            "event_id": _logged_event_id(event_id),
            "alert_service": payload.service[:SERVICE_MAX_LENGTH],
            "attempts": stats.attempts, "telegram_ms": stats.telegram_ms, "proxy": stats.proxy,
            "delay_seconds": max(0, (now - created_at).total_seconds()),
            "error_code": stats.error_code, "error_detail": stats.error_detail,
            **exception_fields(stats.exception),
        },
    })
    return result.status_code if result is not None else None


async def _redelivery_pass() -> None:
    now = datetime.now(timezone.utc)
    cutoff = (now - REDELIVERY_MAX_AGE).isoformat(timespec="milliseconds")
    rows = await asyncio.to_thread(history.redelivery_candidates, cutoff)
    rows = [row for row in rows if row["id"] not in _redelivery_finished]
    rows.sort(
        key=lambda row: (_redelivery_attempts.get(row["id"], 0), row["created_at"], row["id"])
    )
    for row in rows[:REDELIVERY_BATCH_SIZE]:
        if row["id"] in _redelivery_finished:
            continue
        try:
            status = await _redeliver_row(row, now)
            if status == 502:
                break
            if status == 200:
                fields = ("service", "title", "message", "details")
                for other in rows:
                    if (row["event_id"] is not None and other["event_id"] == row["event_id"]) or (
                        row["event_id"] is None and other["event_id"] is None
                        and all(other[field] == row[field] for field in fields)
                    ):
                        _redelivery_finished.add(other["id"])
        except Exception as error:
            # Одна строка не должна держать досылку остальных каждую минуту.
            _redelivery_finished.add(row["id"])
            logger.error("Строку истории не удалось дослать", extra={
                "event": "redelivery_error", "fields": {
                    "reason": "redelivery_row_failed", "history_id": row["id"],
                    **exception_fields(error),
                },
            })


async def _redelivery_loop() -> None:
    while True:
        await asyncio.sleep(REDELIVERY_INTERVAL_SECONDS)
        try:
            await _redelivery_pass()
        except Exception as error:
            logger.error("Ошибка прохода досылки", extra={
                "event": "redelivery_error", "fields": {
                    "reason": "redelivery_pass_failed", **exception_fields(error),
                },
            })


async def _send_notify_once_per_event(payload: NotifyRequest, stats: DeliveryStats) -> NotifyResult:
    # Кэш только для Telegram: tab-строка не должна сойти за доставку алерта с тем же event_id.
    if payload.event_id is None or payload.tab_only:
        return await _send_notify(payload, stats)
    key = _event_key(payload.event_id)
    async with _hold_event_lock(key):
        cached = _idempotency_records.get(key)
        if cached is not None and cached.expires_at > time.monotonic():
            stats.cached = True
            return cached.result
        result = await _send_notify(payload, stats)
        if result.status_code == 200 or result.status_code in CACHEABLE_ERROR_STATUS_CODES:
            _remember_notify_result(key, result)
        return result


@app.get("/healthz")
@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def ready() -> dict[str, str]:
    if not await asyncio.to_thread(history.ready):
        raise HTTPException(status_code=503, detail="Alert history unavailable")
    return {"status": "ready"}


@app.post("/notify")
async def notify(request: Request) -> JSONResponse:
    started = time.monotonic()
    incoming_id = request.headers.get("X-Request-ID", "")
    work_id = incoming_id if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", incoming_id) else uuid4().hex
    context_token = request_id.set(work_id)
    client = request.client.host if request.client else "unknown"
    row_id = None
    payload = None
    reasons: list[str] = []
    stats = DeliveryStats()
    outcome = "error"
    result = NotifyResult(500, {"detail": "Internal error"}, "internal_error")
    insert_task: asyncio.Task[tuple[int | None, bool]] | None = None
    deferred = False
    delivered_result: NotifyResult | None = None
    try:
        if not _is_authorized(request.headers.get("X-Alerts-Token")):
            # Без строки истории отказ по токену виден только в журнале, а алерт отправителя пропал.
            row_id, cancelled = await _history_write(history.insert, {}, client, "rejected")
            if cancelled:
                raise asyncio.CancelledError
            result = NotifyResult(401, {"detail": "Unauthorized"}, "unauthorized")
            outcome = "rejected"
        else:
            body = bytearray()
            too_large = False
            async for chunk in request.stream():
                body += chunk
                if len(body) > BODY_MAX_BYTES:
                    too_large = True
                    break
            data = None
            if not too_large:
                try:
                    data = json.loads(body)
                except (ValueError, UnicodeError, RecursionError):
                    pass
            if too_large:
                row_id, cancelled = await _history_write(history.insert, {}, client, "rejected")
                if cancelled:
                    raise asyncio.CancelledError
                result = NotifyResult(413, {"detail": "Body too large"}, "body_too_large")
                outcome = "rejected"
            elif not isinstance(data, dict):
                row_id, cancelled = await _history_write(history.insert, {}, client, "rejected")
                if cancelled:
                    raise asyncio.CancelledError
                result = NotifyResult(
                    422, {"detail": "Expected JSON object"}, "invalid_json_object"
                )
                outcome = "rejected"
            else:
                payload, reasons = normalize_payload(data)
                if payload.tab_only:
                    # Для tab история — единственный носитель: ответ ждёт строку.
                    row_id, cancelled = await _history_write(
                        history.insert, payload.model_dump(), client
                    )
                    if cancelled:
                        raise asyncio.CancelledError
                    if row_id is None:
                        reasons.append("database_failure")
                        result = NotifyResult(503, {"detail": "History unavailable"})
                    else:
                        result = await _send_notify_once_per_event(payload, stats)
                else:
                    # Telegram не ждёт строку pending, а итог истории не ждёт ответ.
                    insert_task = asyncio.create_task(
                        _history_write(history.insert, payload.model_dump(), client)
                    )
                    result = await _send_notify_once_per_event(payload, stats)
                    deferred = True
                if result.status_code == 502:
                    outcome = "retry"
                elif result.status_code >= 400:
                    outcome = "error"
                elif stats.cached:
                    outcome = "skipped"
                else:
                    outcome = "ok"
                if result.status_code == 200:
                    if stats.attempts > 1:
                        reasons.append("telegram_retry")
                    if reasons:
                        outcome = "fallback"
        reason = ";".join(filter(None, [result.reason, *reasons]))
        response = JSONResponse(
            result.body, status_code=result.status_code, headers={"X-Request-ID": work_id}
        )
        if deferred:
            assert payload is not None and insert_task is not None
            response.background = BackgroundTask(
                _finish_deferred,
                work_id,
                insert_task,
                started,
                result,
                outcome,
                reason,
                stats,
                payload,
                client,
            )
        return response
    except asyncio.CancelledError:
        delivered_result = result if result.status_code == 200 else None
        result = NotifyResult(499, {}, "cancelled")
        outcome = "cancelled"
        deferred = False
        raise
    except Exception as error:
        stats.exception = error
        result = NotifyResult(500, {"detail": "Internal error"}, "internal_error")
        outcome = "error"
        deferred = insert_task is not None
    finally:
        if not deferred:
            reason = ";".join(filter(None, [result.reason, *reasons]))
            if insert_task is not None and row_id is None:
                row_id = await _await_insert(insert_task)
            if row_id is not None:
                finish_result = delivered_result or result
                history_reason = reason
                if delivered_result is not None:
                    history_reason = ";".join(
                        filter(None, [delivered_result.reason, *reasons])
                    )
                outcome, finished_reason = await _finish_history(
                    row_id, finish_result, outcome, history_reason, stats
                )
                if delivered_result is None or outcome == "fallback":
                    reason = finished_reason
            elif result.status_code == 200:
                outcome = "fallback"
                if "database_failure" not in reason:
                    reason = ";".join(filter(None, [reason, "database_failure"]))
            _log_notify_done(
                started=started,
                result=result,
                outcome=outcome,
                reason=reason,
                row_id=row_id,
                payload=payload,
                client=client,
                stats=stats,
            )
        request_id.reset(context_token)
    # Сюда попадаем только после непойманной ошибки; при отмене выше уже raise.
    if deferred:
        assert payload is not None and insert_task is not None
        reason = ";".join(filter(None, [result.reason, *reasons]))
        response = JSONResponse(
            result.body, status_code=500, headers={"X-Request-ID": work_id}
        )
        response.background = BackgroundTask(
            _finish_deferred,
            work_id,
            insert_task,
            started,
            result,
            outcome,
            reason,
            stats,
            payload,
            client,
        )
        return response
    return JSONResponse(result.body, status_code=500, headers={"X-Request-ID": work_id})
