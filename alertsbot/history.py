"""История уведомлений; отказ хранилища не останавливает доставку."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any

from alertsbot.logging import exception_fields, utc_now

logger = logging.getLogger(__name__)
# Алерты редкие и лёгкие (~70 МБ/год при 100 в день), а повторы и тренды ищем на годы назад.
RETENTION_DAYS = 1826  # 5 лет
CLEANUP_INTERVAL_SECONDS = 3600
SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    service TEXT,
    title TEXT,
    message TEXT,
    details TEXT,
    event_id TEXT,
    client TEXT NOT NULL,
    status TEXT NOT NULL,
    http_status INTEGER,
    telegram_status INTEGER,
    reason TEXT,
    error_code INTEGER,
    error_detail TEXT,
    sent_at TEXT,
    cached INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS alerts_created_at ON alerts(created_at);
"""


class History:
    def __init__(self, path: str) -> None:
        self.path = path
        self._last_cleanup = float("-inf")
        self._schema_ready = False
        self._db_lock = threading.Lock()

    def _log_error(self, error: Exception) -> None:
        if isinstance(error, sqlite3.Error):
            self._schema_ready = False
        logger.error(
            "История алертов недоступна",
            extra={"event": "history_error", "fields": {
                "reason": "database_failure", **exception_fields(error),
            }},
        )

    def _prepare(self, connection: sqlite3.Connection) -> None:
        if self._schema_ready:
            return
        connection.executescript(SCHEMA)
        # Колонки добавлены после выпуска: старые базы получают их при первом обращении.
        columns = {row[1] for row in connection.execute("PRAGMA table_info(alerts)")}
        if "error_code" not in columns:
            connection.execute("ALTER TABLE alerts ADD COLUMN error_code INTEGER")
        if "error_detail" not in columns:
            connection.execute("ALTER TABLE alerts ADD COLUMN error_detail TEXT")
        self._schema_ready = True

    def _execute(self, sql: str, parameters: tuple[Any, ...] = ()) -> int | None:
        # lean: один доступ к SQLite за раз для ~15 отправителей, без очереди и потока.
        try:
            with self._db_lock:
                with closing(sqlite3.connect(self.path, timeout=0.1)) as connection, connection:
                    self._prepare(connection)
                    cursor = connection.execute(sql, parameters)
                    return cursor.lastrowid or 0
        except (sqlite3.Error, OSError, UnicodeError) as error:
            self._log_error(error)
            return None

    def _read(self, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        try:
            with self._db_lock:
                with closing(sqlite3.connect(self.path, timeout=0.1)) as connection, connection:
                    self._prepare(connection)
                    connection.row_factory = sqlite3.Row
                    return [dict(row) for row in connection.execute(sql, parameters)]
        except (sqlite3.Error, OSError, UnicodeError) as error:
            self._log_error(error)
            return []

    def cleanup(self) -> None:
        now = time.monotonic()
        if now - self._last_cleanup < CLEANUP_INTERVAL_SECONDS:
            return
        self._last_cleanup = now
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat(
            timespec="milliseconds",
        )
        self._execute("DELETE FROM alerts WHERE created_at < ?", (cutoff,))

    def insert(self, payload: dict[str, Any], client: str, status: str = "pending") -> int | None:
        self.cleanup()
        return self._execute(
            """INSERT INTO alerts
            (created_at, service, title, message, details, event_id, client, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                utc_now(),
                payload.get("service"),
                payload.get("title"),
                payload.get("message"),
                payload.get("details"),
                payload.get("event_id"),
                client,
                status,
            ),
        )

    def recover_pending(self) -> None:
        """Возвращает в досылку строки, брошенные убитым процессом: живых pending при старте нет."""
        self._execute(
            """UPDATE alerts SET status='failed', http_status=502, reason='process_interrupted'
            WHERE status='pending'"""
        )

    def finish(
        self,
        row_id: int | None,
        status: str,
        http_status: int,
        telegram_status: int | None,
        reason: str,
        sent_at: str | None = None,
        cached: bool = False,
        error_code: int | None = None,
        error_detail: str | None = None,
    ) -> bool:
        if row_id is None:
            return False
        return (
            self._execute(
                """UPDATE alerts SET status=?, http_status=?, telegram_status=?, reason=?,
            sent_at=?, cached=?, error_code=?, error_detail=? WHERE id=?""",
                (
                    status,
                    http_status,
                    telegram_status,
                    reason,
                    sent_at,
                    cached,
                    error_code,
                    error_detail,
                    row_id,
                ),
            )
            is not None
        )

    def ready(self) -> bool:
        return self._execute("SELECT id FROM alerts LIMIT 0") is not None

    def redelivery_candidates(self, cutoff: str) -> list[dict[str, Any]]:
        return self._read(
            """SELECT a.* FROM alerts a
            WHERE a.status='failed' AND a.http_status=502 AND a.created_at >= ?
              AND NOT EXISTS (
                SELECT 1 FROM alerts later WHERE later.status='sent'
                  AND COALESCE(later.reason, '') NOT LIKE 'tab_only%'
                  AND (later.event_id=a.event_id OR (
                    a.event_id IS NULL AND later.event_id IS NULL
                    AND later.service IS a.service AND later.title IS a.title
                    AND later.message IS a.message AND later.details IS a.details))
                  AND (later.created_at > a.created_at OR
                    (later.created_at = a.created_at AND later.id > a.id)))
            ORDER BY a.created_at, a.id""",
            (cutoff,),
        )

    def mark_redelivered(self, row_id: int, sent_at: str, cutoff: str) -> bool:
        return self._execute(
            """UPDATE alerts SET status='sent', sent_at=?,
            cached=CASE WHEN id=? THEN cached ELSE 1 END,
            reason=COALESCE(reason, '') || ';redelivered'
            WHERE id=? OR (status='failed' AND http_status=502 AND created_at >= ?
              AND EXISTS (SELECT 1 FROM alerts original WHERE original.id=? AND (
                alerts.event_id=original.event_id OR (
                  original.event_id IS NULL AND alerts.event_id IS NULL
                  AND alerts.service IS original.service AND alerts.title IS original.title
                  AND alerts.message IS original.message
                  AND alerts.details IS original.details))))""",
            (sent_at, row_id, row_id, cutoff, row_id),
        ) is not None
