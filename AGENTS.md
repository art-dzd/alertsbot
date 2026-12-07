# alertsbot

Небольшой FastAPI-сервис на `mts`: принимает `POST /notify`, проверяет
`X-Alerts-Token`, сохраняет историю и отправляет сообщение в Telegram.
Python 3.10+, stdlib SQLite, существующие FastAPI/httpx/pydantic. Один воркер.

## Правила

- Общаться по-русски. Минимальные изменения, без новых зависимостей и очередей.
- До работы читать скиллы `lean-code`, `logging`, `testing`.
- Работать в `main`; коммитить только свои файлы, сообщения коммитов по-русски.
- Push в `main` не выкладывает: выпуск и откат — только командой `deploy` на web, с разрешения владельца.
- Реальные сообщения в Telegram, SSH и изменения продового `.env` — только по разрешению.
- Секреты, тела отклонённых запросов и тексты исключений не выводить в журнал.
- Разовые отчёты и выгрузки держать в `/tmp`, в `docs/` — рабочая документация.

## Контракт

Авторизация идёт до чтения тела. Любой JSON-объект нормализуется и отправляется:
пропущенные поля заменяются заглушками, нестроковые приводятся к JSON-строке,
длинные обрезаются для Telegram. Полный текст остаётся в истории.
Тело больше 1 МиБ — `413`, необъект/невалидный JSON — `422`, обе со строкой `rejected`; неверный токен — `401`
со строкой `rejected` без тела. Telegram: успех `200 sent`, payload `422`, постоянный сбой
`424`, временный `502` для повторов клиента. Первая доставка остаётся внутри запроса;
временные сбои бот также досылает в фоне. Строка `pending` для обычного алерта пишется
параллельно с отправкой, ответ не ждёт историю; итог и `notify_done` пишутся после ответа,
`finish` — только после `insert`.

`delivery: "tab"` — только история и вкладка, без Telegram (`sent`, причина `tab_only`), мимо кэша
event_id и досылки; история недоступна — `503`. Другое значение поля — Telegram, как без него,
и WARNING `delivery:unknown`.

Кэш `event_id`: один час, максимум 10 000 событий; успех и постоянные ошибки
повторяются без отправки, `502` не кэшируется. Кэш живёт до рестарта.
Каждый авторизованный запрос, включая повтор, получает отдельную строку истории.
Сбой SQLite логируется как ERROR и не мешает отправке.

## Эксплуатация

Прод: `/alertsbot`, пользователь/юнит `alertsbot`. systemd создаёт
`/var/lib/alertsbot` с правами `0700`; история по умолчанию —
`/var/lib/alertsbot/alerts.db` (`ALERTS_DB_PATH`). Хранение 5 лет, чистка при
старте и на запросах не чаще раза в час. `pending` означает незавершённую обработку,
`sent` — успех, `failed` — сбой, `rejected` — отклонённое тело.
Раз в минуту бот пробует дослать до 10 записей `502` за последние 24 часа;
успех помечается `sent` и `redelivered`, исходный `http_status` сохраняется.
После рестарта попытки возобновляются по истории; брошенный предыдущим процессом
`pending` при старте становится `failed`/`502` (`process_interrupted`) и уходит в досылку.

Логи: JSON в stdout → journald. Читать:

```bash
journalctl -u alertsbot -n 100 --no-pager -o cat
journalctl -u alertsbot -f -o cat
```

Последние 20 алертов, включая текст (SQLite CLI не нужен):

```bash
sudo -u alertsbot python3 - <<'PY'
import json
import sqlite3
from contextlib import closing
with closing(sqlite3.connect('file:/var/lib/alertsbot/alerts.db?mode=ro', uri=True)) as db:
    db.row_factory = sqlite3.Row
    for row in db.execute('SELECT * FROM alerts ORDER BY created_at DESC, id DESC LIMIT 20'):
        print(json.dumps(dict(row), ensure_ascii=False))
PY
```

Порт 9100 держит `alertsbot.socket`: на рестарте запросы ждут ~5 с старта, а не
получают отказ. Юниты ставит `scripts/install_units.sh`.
Остановка: uvicorn ждёт запросы не дольше 30 с (`--timeout-graceful-shutdown`), затем
отменяет их; `TimeoutStopSec=45` — запас, чтобы systemd не дошёл до SIGKILL.

Health: `curl -fsS http://127.0.0.1:9100/healthz` — живость;
`curl -fsS http://127.0.0.1:9100/readyz` — конфигурация и доступность истории.
Telegram health не вызывает. Метрик ресурсов внутри сервиса нет: их собирают на хосте.
Сервис сам себе алерты не отправляет; сбои доставки/истории видны в ERROR и истории.
Journald должен сохранять рабочие логи минимум 14 дней; политика задаётся на хосте.

## Пересыльщик во вкладку (web)

`scripts/tab_forwarder.py` раз в минуту от пользователя server читает историю с mts
по ssh (сначала напрямую по tailnet, при недоступности — через vpn) и SQLite `mode=ro`;
на mts фиксированную команду чтения и отдельное правило sudo ставит `install_units.sh`.
На mts пересыльщик ходит своим пользователем `alerts-forwarder` (алиас `mts-alerts`, infra 99d64ff):
forced command сам запускает чтение истории, по ssh передаётся только курсор (`init` или id).
Сессии `ai` делят общий лимит чтения диска и 27.11 душили опрос.
отправляет одну сводку через `tpanel say`. Перед чтением проверяет `readyz` alertsbot
на mts, после — внешний путь `https://aiomc.ru/alerts/readyz` (им шлют vpn, hr, gitea):
канал (mts, alertsbot, история или внешний путь) недоступен дольше 3 минут — одно сообщение
(внешний путь — только если и проба Prometheus с vpn его не видит: иначе отрезан один web,
в итоге прохода `public_unreachable_from_web`)
во вкладку, после восстановления — второе. Состояние сбоя — файл `outage`.
Токен tpanel остаётся на web. Вкладка — `ALERTS_TAB`, по умолчанию `admin/alerts`.
Первый запуск сохраняет текущий max(id) без отправки старой истории. Позиция —
`/var/lib/alerts-tab-forwarder/last_id`, меняется атомарно после доставки; cached
пропускается. Свежий pending задерживает следующие строки, после пяти минут
показывается с неизвестным итогом. Лимит — 100 строк и 6000 символов за проход;
не вместившиеся алерты уходят следующей сводкой (позиция — до последнего показанного).
История пересоздана (max(id) меньше позиции) — чтение с начала и WARNING `history_reset`.

Установка на web из корня репо:

```bash
sudo install -m 0755 scripts/tab_forwarder.py /usr/local/bin/alerts-tab-forwarder
sudo install -m 0644 systemd/web/alerts-tab-forwarder.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now alerts-tab-forwarder.timer
journalctl -u alerts-tab-forwarder -n 100 --no-pager -o cat
```

Успешные проходы, включая пустые, обновляют пульс
`alerts_tab_forwarder_last_success_timestamp_seconds` в
`/var/lib/prometheus/node-exporter/alerts_tab_forwarder.prom` (root, 0644).
Пустые проходы не логируются; работа — один JSON-итог, сбои — ERROR без текста
алертов и stderr. Версия в журнале — первые 12 символов SHA256 скрипта.
Строки systemd о запуске каждую минуту отсекает `LogLevelMax=notice` юнита, живость — по пульсу,
а не по журналу. Вывод скрипта идёт как notice, сбои юнита systemd пишет с notice и выше.
Подробности установки и остановки — [docs/deploy.md](docs/deploy.md).

## Выкладка

Push в `main` ничего не выкладывает. С web, из чистого `main`:

```bash
deploy alertsbot            # гейт, push, установка, проверка
deploy rollback alertsbot   # прежний релиз без сборки
deploy status alertsbot     # SHA на хосте, SHA в origin, последняя история
journalctl -t deploy-alertsbot
```

История — `/alertsbot/.deploy/history`. Установка идёт в `/alertsbot`: `scripts/deploy-install.sh`
проверяет BASE и чистые отслеживаемые файлы, делает fetch и `reset --hard` от `alertsbot`,
`pip install`, пишет момент переключения и запускает `scripts/install_units.sh`. Сбой возвращает
BASE и код 3; проверка после переключения ждёт `process_start` с полным SHA и отсутствие ERROR.
`scripts/process-log` читает журнал текущего InvocationID.

Нельзя: выкладывать с грязного дерева или не из `main`; запускать `deploy` на mts и ходить туда
по ssh; вручную делать `git reset`/`git clean`, `pip install` или `install_units.sh` на `/alertsbot`;
менять продовый `.env` при выкладке. `.deploy/` и `.env` не трогаются, `git clean` не выполняется.

## Документация и проверки

- [Архитектура](docs/architecture.md)
- [Контракт /notify](docs/design/notify-flow.md)
- [Тестирование](docs/testing.md)
- [Деплой и откат](docs/deploy.md)
- [Команды](docs/commands.md)

```bash
.venv/bin/python -m pytest -q --tb=short
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy
```

Системные юниты: `systemd/alertsbot.service` и `systemd/alertsbot.socket`. После выпуска обязательны
health, `process_start` с полным SHA и отсутствие ERROR в журнале нового запуска до приёмки.
