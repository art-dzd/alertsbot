#!/usr/bin/python3
"""Пересылает новые строки истории alertsbot во вкладку tpanel; только stdlib."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, TypedDict, cast
from uuid import uuid4

BATCH_LIMIT = 100
PENDING_MAX_AGE = timedelta(minutes=5)
# Как у бота в Telegram (app.py TELEGRAM_MESSAGE_LIMIT): вкладка видит то же, что владелец.
ALERT_TEXT_LIMIT = 4096
MESSAGE_LIMIT = 6000
MOSCOW = timezone(timedelta(hours=3))
# Худший проход (два ssh-маршрута, внешний readyz, проба vpn, два tpanel) — 85 с
# из TimeoutStartSec=90s.
# 26.10 /readyz отвечал ~11 с; SSH-таймаут — readyz плюс запас.
REMOTE_READYZ_TIMEOUT_SECONDS = 12
SSH_TIMEOUT_MARGIN_SECONDS = 3
SSH_TIMEOUT_SECONDS = REMOTE_READYZ_TIMEOUT_SECONDS + SSH_TIMEOUT_MARGIN_SECONDS
PUBLIC_TIMEOUT_SECONDS = 10
TPANEL_TIMEOUT_SECONDS = 20
# Этим путём шлют vpn, hr, gitea; его поломку при живом alertsbot иначе не видит никто.
PUBLIC_READYZ = "https://aiomc.ru/alerts/readyz"
# Тот же путь глазами vpn (проба Prometheus). Отказ только с web — сбой пути web, а не отправителей
# (03.12: транзит МТС отрезал web от mts, vpn, hr, gitea слали как обычно).
VPN_PROBE_QUERY = "http://100.105.33.94:9090/api/v1/query?" + urllib.parse.urlencode(
    {"query": f'probe_success{{job="probe_http",instance="{PUBLIC_READYZ}"}}'}
)
VPN_PROBE_TIMEOUT_SECONDS = 5
PUBLIC_PROBLEM = "alertsbot недоступен снаружи (aiomc.ru/alerts) — алерты vpn, hr, gitea теряются"
OUTAGE_REPORT_AFTER = timedelta(minutes=3)
# Как у TelegramProxyAllDown (infra 6e2233e): ночные паузы Telegram для бота 30.10–19.11 шли
# 3–13 мин, недоставленное бот досылает сам.
TELEGRAM_PAUSE_REPORT_AFTER = timedelta(minutes=20)
# Монитор пишет маршрут раз в минуту; данные старше — его сбой, его ловит TelegramProxyMonitorStale.
TELEGRAM_ROUTE_MAX_AGE_SECONDS = 300
TELEGRAM_PROBLEM = "alertsbot не может отправить в Telegram — владелец алерты не получает"
TELEGRAM_PAUSE_PROBLEM = (
    "Telegram не принимает запросы бота алертов, прокси живы — владелец алерты не получает"
)
SSH_UNREACHABLE = 255
ALERTSBOT_NOT_READY = 3
# Сначала напрямую по tailnet, чтобы не зависеть от vpn; запасной путь — ProxyJump из ~/.ssh/config.
SSH_ROUTES = (("-o", "ProxyJump=none", "-o", "HostName=100.89.26.10"), ())
VERSION = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]

class Alert(TypedDict):
    id: int
    created_at: str
    service: str | None
    title: str | None
    message: str | None
    details: str | None
    status: str
    http_status: int | None
    reason: str | None
    cached: int


def parse_time(value: str) -> datetime:
    # Python 3.10 не понимает суффикс Z в fromisoformat.
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("invalid_timestamp")
    return parsed


TelegramRoute = Literal["up", "down", "paused"]


def telegram_route_state(route: object) -> TelegramRoute | None:
    """Маршрут alertsbot в Telegram по монитору на mts; None — данных нет или они устарели.

    paused — путь жив, Telegram не принимает запросы только бота: левый токен получил 401.
    """
    if not isinstance(route, dict) or type(route.get("age_seconds")) is not int:
        return None
    if route["age_seconds"] > TELEGRAM_ROUTE_MAX_AGE_SECONDS:
        return None
    try:
        if float(route["value"]) > 0:
            return "up"
    except (TypeError, ValueError):
        return None
    try:
        return "paused" if float(route["reachable"]) > 0 else "down"
    except (KeyError, TypeError, ValueError):
        # Хелпер истории до этой версии поля не отдаёт.
        return "down"


def fetch_history(last_id: int | None) -> tuple[int, list[Alert], bool, int, TelegramRoute | None]:
    """Возвращает max(id), новые строки, сброс id, номер ssh-маршрута и маршрут Telegram."""
    cursor = "init" if last_id is None else str(last_id)
    # Свой пользователь на mts (infra 99d64ff): сессии ai делят лимит чтения и 27.11 душили опрос.
    # Forced command сам запускает alertsbot-read-history, передаём только курсор.
    for route_index, route in enumerate(SSH_ROUTES):
        try:
            response = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *route,
                 "mts-alerts", cursor],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                timeout=SSH_TIMEOUT_SECONDS,
            )
            break
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            unreachable = isinstance(error, subprocess.TimeoutExpired) or (
                error.returncode == SSH_UNREACHABLE
            )
            if not unreachable or route_index == len(SSH_ROUTES) - 1:
                raise
    data = json.loads(response.stdout)
    if not isinstance(data, dict) or type(data.get("max_id")) is not int or data["max_id"] < 0:
        raise ValueError("invalid_history")
    rows = data.get("rows")
    reset = data.get("reset")
    if not isinstance(rows, list) or len(rows) > BATCH_LIMIT or not isinstance(reset, bool):
        raise ValueError("invalid_history")
    previous = 0 if reset else last_id or 0
    for row in rows:
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= previous:
            raise ValueError("invalid_history")
        if row.get("status") not in {"pending", "sent", "failed", "rejected"}:
            raise ValueError("invalid_history")
        if type(row.get("cached")) is not int or row["cached"] not in {0, 1}:
            raise ValueError("invalid_history")
        # Старый read_history (откат alertsbot) details не отдаёт — пересылка не должна вставать.
        row.setdefault("details", None)
        for field in ("service", "title", "message", "details", "reason", "http_status"):
            value = row[field]
            expected = int if field == "http_status" else str
            if value is not None and not isinstance(value, expected):
                raise ValueError("invalid_history")
        if not isinstance(row.get("created_at"), str):
            raise ValueError("invalid_history")
        parse_time(row["created_at"])
        previous = row["id"]
    telegram = telegram_route_state(data.get("telegram_route"))
    return data["max_id"], cast(list[Alert], rows), reset, route_index, telegram


def compact(value: str | None, limit: int) -> str:
    text = " ".join((value or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def format_message(rows: list[Alert]) -> tuple[str, int]:
    """Сводка из первых алертов в пределах MESSAGE_LIMIT; возвращает текст и число показанных."""
    blocks: list[str] = []
    size = 0
    for row in rows:
        status = row["status"]
        if status == "failed":
            status += f" {row['http_status']}" if row["http_status"] is not None else ""
        elif status == "pending":
            status += " (итог неизвестен)"
        reason = compact(row["reason"], 256)
        block = (
            f"\n#{row['id']} · {moscow_time(row['created_at'])} МСК · "
            f"{compact(row['service'], 128) or '—'} · "
            f"{compact(row['title'], 256) or '—'} · {status}"
            + (f" · {reason}" if reason else "")
            + f"\n{compact(row['message'], ALERT_TEXT_LIMIT)}"
            + (f"\n{compact(row['details'], ALERT_TEXT_LIMIT)}" if row["details"] else "")
        )
        if blocks and size + len(block) > MESSAGE_LIMIT:
            break
        blocks.append(block)
        size += len(block)
    shown = len(blocks)
    header = f"Алерты: {shown} · история id {rows[0]['id']}–{rows[shown - 1]['id']}"
    if shown < len(rows):
        header += f" · ещё {len(rows) - shown} следующей сводкой"
    return header + "".join(blocks), shown


def moscow_time(value: str) -> str:
    return parse_time(value).astimezone(MOSCOW).strftime("%d.%m %H:%M")


def say(text: str) -> None:
    subprocess.run(
        ["/usr/local/bin/tpanel", "say", os.environ.get("ALERTS_TAB", "admin/alerts"), "-"],
        input=text,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        timeout=TPANEL_TIMEOUT_SECONDS,
    )


def outage_problem(error: Exception) -> str:
    code = error.returncode if isinstance(error, subprocess.CalledProcessError) else None
    if code == ALERTSBOT_NOT_READY:
        return "alertsbot на mts не готов (readyz) — алерты не принимаются"
    if code == SSH_UNREACHABLE or isinstance(error, subprocess.TimeoutExpired):
        return "mts недоступен по ssh — новые алерты сюда не доходят"
    return "история alertsbot не читается — новые алерты сюда не доходят"


def public_state() -> Literal["ok", "web_only", "down"]:
    try:
        urllib.request.urlopen(PUBLIC_READYZ, timeout=PUBLIC_TIMEOUT_SECONDS).close()
    except (OSError, ValueError):
        return "web_only" if reachable_from_vpn() else "down"
    return "ok"


def reachable_from_vpn() -> bool:
    """Prometheus недоступен или ряда нет — считаем, что не достаёт: настоящий сбой не теряем."""
    try:
        with urllib.request.urlopen(VPN_PROBE_QUERY, timeout=VPN_PROBE_TIMEOUT_SECONDS) as response:
            result = json.load(response)["data"]["result"]
        return [item["value"][1] for item in result] == ["1"]
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return False


def read_outage(path: Path) -> dict[str, Any] | None:
    try:
        outage = json.loads(path.read_text(encoding="utf-8"))
        parse_time(outage["since"])
        if isinstance(outage["reported"], bool):
            return cast(dict[str, Any], outage)
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError):
        pass
    # Битый файл считаем отсутствующим: его перезапишет или удалит этот же проход.
    return None


def note_outage(path: Path, problem: str, report_after: timedelta = OUTAGE_REPORT_AFTER) -> None:
    """Сбой канала дольше report_after — одно сообщение во вкладку."""
    now = datetime.now(timezone.utc)
    outage = read_outage(path) or {"since": now.isoformat(), "reported": False}
    if not outage["reported"] and now - parse_time(outage["since"]) >= report_after:
        say(f"Канал алертов: {problem}. Сбой с {moscow_time(outage['since'])} МСК.")
        outage["reported"] = True
    write_atomic(path, json.dumps(outage))


def end_outage(path: Path, recovered: str = "Канал алертов снова доступен") -> None:
    outage = read_outage(path)
    if outage is not None and outage["reported"]:
        now = datetime.now(timezone.utc)
        hours, minutes = divmod(int((now - parse_time(outage["since"])).total_seconds()) // 60, 60)
        lasted = f"{hours} ч {minutes} мин" if hours else f"{minutes} мин"
        say(
            f"{recovered}. Сбой длился {lasted}: "
            f"с {moscow_time(outage['since'])} до {moscow_time(now.isoformat())} МСК."
        )
    path.unlink(missing_ok=True)


def write_atomic(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as temporary:
        try:
            temporary.write(text)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.replace(temporary.name, path)
        finally:
            Path(temporary.name).unlink(missing_ok=True)


def log_result(started: float, work_id: str, **fields: object) -> None:
    caller = traceback.extract_stack(limit=2)[0]
    print(
        json.dumps(
            {
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "level": {"error": "ERROR", "fallback": "WARNING"}.get(
                    str(fields.get("outcome")), "INFO"
                ),
                "service": "alerts-tab-forwarder",
                "version": VERSION,
                "event": "forward_done",
                "message": "Проход пересыльщика завершён",
                "code": f"tab_forwarder.py:{caller.lineno}",
                "request_id": work_id,
                "duration_ms": round((time.monotonic() - started) * 1000, 3),
                **fields,
            },
            ensure_ascii=True,
        )
    )


def main() -> int:
    started = time.monotonic()
    work_id = uuid4().hex
    stage = "state"
    stage_started = started
    try:
        state_directory = Path(os.environ["STATE_DIRECTORY"])
        state = state_directory / "last_id"
        try:
            last_id = int(state.read_text(encoding="ascii").strip())
        except FileNotFoundError:
            last_id = None
        if last_id is not None and last_id < 0:
            raise ValueError("invalid_cursor")

        stage = "ssh"
        stage_started = time.monotonic()
        try:
            maximum, rows, reset, route_index, telegram = fetch_history(last_id)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
            # Сбой сообщения о сбое пишется в итог с этапом outage, исходный — в его контекст.
            stage = "outage"
            note_outage(state_directory / "outage", outage_problem(error))
            stage = "ssh"
            raise
        ssh_ms = round((time.monotonic() - stage_started) * 1000, 3)
        stage = "public"
        public = public_state()
        stage = "outage"
        if public == "down":
            note_outage(state_directory / "outage", PUBLIC_PROBLEM)
        else:
            end_outage(state_directory / "outage")
        # Без данных о маршруте сбой не открываем и не закрываем.
        telegram_outage = state_directory / "telegram_outage"
        if telegram == "paused":
            note_outage(telegram_outage, TELEGRAM_PAUSE_PROBLEM, TELEGRAM_PAUSE_REPORT_AFTER)
        elif telegram == "down":
            note_outage(telegram_outage, TELEGRAM_PROBLEM)
        elif telegram == "up":
            end_outage(telegram_outage, "Telegram снова принимает алерты")
        if last_id is None:
            stage = "state"
            stage_started = time.monotonic()
            write_atomic(state, f"{maximum}\n")
            log_result(
                started,
                work_id,
                outcome="ok",
                count=0,
                id_from=maximum,
                id_to=maximum,
                reason="initialized",
                ssh_ms=ssh_ms,
            )
            return 0

        # Деградации пишутся и в пустом проходе: иначе их не видно.
        reasons = (
            ["history_reset"] * reset
            + ["ssh_via_vpn"] * (route_index > 0)
            + ["public_unreachable"] * (public == "down")
            + ["public_unreachable_from_web"] * (public == "web_only")
            + ["telegram_paused"] * (telegram == "paused")
            + ["telegram_down"] * (telegram == "down")
            + ["telegram_route_unknown"] * (telegram is None)
        )
        outcome = "fallback" if reasons else "ok"
        if reset:
            last_id = 0
        ready: list[Alert] = []
        now = datetime.now(timezone.utc)
        for row in rows:
            if row["status"] == "pending" and now - parse_time(row["created_at"]) < PENDING_MAX_AGE:
                break
            ready.append(row)
        if not ready:
            if reasons:
                stage = "state"
                write_atomic(state, f"{last_id}\n")
                log_result(
                    started, work_id, outcome=outcome, reason=";".join(reasons), count=0,
                    ssh_ms=ssh_ms,
                )
            return 0
        alerts = [row for row in ready if not row["cached"]]
        tpanel_ms = 0.0
        if alerts:
            message, shown = format_message(alerts)
            if shown < len(alerts):
                alerts = alerts[:shown]
                ready = [row for row in ready if row["id"] <= alerts[-1]["id"]]
            # Курсор не записать — не шлём, иначе та же сводка уйдёт снова через минуту.
            stage = "state"
            write_atomic(state, f"{last_id}\n")
            stage = "tpanel"
            stage_started = time.monotonic()
            say(message)
            tpanel_ms = round((time.monotonic() - stage_started) * 1000, 3)
        stage = "state"
        stage_started = time.monotonic()
        write_atomic(state, f"{ready[-1]['id']}\n")
        log_result(
            started,
            work_id,
            outcome=outcome,
            reason=";".join(reasons),
            count=len(alerts),
            processed_count=len(ready),
            id_from=ready[0]["id"],
            id_to=ready[-1]["id"],
            ssh_ms=ssh_ms,
            tpanel_ms=tpanel_ms,
        )
        return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        exit_code = error.returncode if isinstance(error, subprocess.CalledProcessError) else 1
        reason = (
            "command_failed"
            if isinstance(error, subprocess.CalledProcessError)
            else ("timeout" if isinstance(error, subprocess.TimeoutExpired) else f"{stage}_failure")
        )
        log_result(
            started,
            work_id,
            outcome="error",
            stage=stage,
            exit_code=exit_code,
            reason=reason,
            exception_type=type(error).__name__,
            stage_ms=round((time.monotonic() - stage_started) * 1000, 3),
            stack=[
                f"{frame.filename}:{frame.lineno}:{frame.name}"
                for frame in traceback.extract_tb(error.__traceback__)[-12:]
            ],
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
