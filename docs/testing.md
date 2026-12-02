# Тестирование alertsbot

Quality gate: pytest, ruff, mypy. Целевая версия Python 3.10 (прод 3.10.12);
локальный venv может быть новее. Новых продовых зависимостей нет:
`pytest-testmon` закреплён только в `requirements-dev.txt`.

Перед сдачей по запросу владельца — полный набор:

```bash
.venv/bin/python -m pytest -q --tb=short
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy
```

По ходу изменения — затронутые тесты. Настройки ruff `py310`, mypy `3.10`.

## Гейт выпуска

Выпуск запускает `scripts/release-gate.sh BASE SHA` на экспорте точного SHA:

- тестовый образ из `python:3.10.12-slim` с `requirements-dev.txt`, контейнеры с
  `--label deploy.gate=$DEPLOY_ID` и `--cpus 4`;
- ruff и mypy на всём репозитории;
- pytest адресно через pytest-testmon; база — `$DEPLOY_REPO/.deploy/testmon`;
- полный набор по закрытому списку: `tests/conftest.py`, `requirements*.txt`,
  `pyproject.toml` и любые файлы не `.py`, кроме `docs/*`, `backlog/*` и `*.md`;
- только документы — pytest пропускается с названной причиной; пустой адресный набор
  без причины — красный; нет базы стоящего релиза — отказ с подсказкой `--seed`;
- все файлы `scripts/*` исполняемые, shell-скрипты проходят `bash -n`.

Вручную база для стоящего релиза пишется так:

```bash
.venv/bin/python -m pytest -q --tb=short   # локальная проверка правки
scripts/release-gate.sh --seed <SHA>
```

Полный набор вручную — только по просьбе владельца. `--classify` по именам изменённых
файлов на stdin печатает `docs`, `selected` или `full` и причину.

## Покрываемое поведение

- Auth до JSON: неверный/отсутствующий заголовок и пустой настроенный секрет → 401,
  строка `rejected` без тела, без отправки и разбора тела.
- JSON-объекты с пропущенными/нестроковыми/длинными полями доставляются с WARNING;
  длинные event_id не склеиваются, полный текст сохраняется в истории.
- Необъект/невалидный JSON → 422, тело больше 1 МиБ → 413; WARNING и rejected без содержимого тела.
- Настоящая временная SQLite: commit pending до Telegram, итог sent/failed после,
  повтор отдельной строкой, ретенция 5 лет и ограничение частоты чистки.
- Отказ SQLite при записи/обновлении сохраняет доставку и даёт ERROR.
- Telegram-заглушка проверяет URL и JSON sendMessage; ошибки 400/4xx/5xx/429,
  прокси, breaker, повторные попытки и переиспользование клиентов.
- event_id: последовательные/параллельные повторы, TTL, вытеснение, повтор после 502.
- `delivery: "tab"`: без Telegram, `sent`/`tab_only`, не глушит алерт и досылку с тем же event_id,
  отказ истории — 503; неизвестное значение — Telegram и WARNING `delivery:unknown`.
- JSON-формат, безопасные ошибки, request_id, `process_start` с полным SHA, ровно один
  notify_done, отсутствие дублирующего access/успешных health-логов.
- 502 временного сбоя Telegram — WARNING и `outcome=retry`; 424 и внутренний 500 — ERROR.
- `scripts/process-log` читает только окно и текущий InvocationID и падает, когда сервис
  не active или имя процесса чужое.
- `scripts/deploy-install.sh` на временном git-репо: успех, возврат BASE при сбое pip
  или `install_units.sh`, отказ при HEAD не BASE, откат на `DEPLOY_PREVIOUS_SHA`.
- `scripts/release-gate.sh` на одноразовом репо: выбор docs/selected/full, пустой
  адресный набор, отсутствие и порча базы testmon, неисполняемый скрипт и `bash -n`.

Settings не читают `.env`/окружение машины: тестовая фикстура убирает ALERTS/прокси
переменные и отключает env_file. БД изолированы в tmp_path; часы breaker/TTL/чистки
подменены, паузы 429 заменены заглушкой. Реальной сети и sleep в тестах нет.
Для новой логики сначала воспроизводится красный тест на старом поведении.

## Приёмка выпуска

`deploy alertsbot` после переключения проверяет health, active, текущий InvocationID,
`process_start` с полным SHA и отсутствие ERROR/5xx без `outcome=retry` до этой записи.
При провале команда откатывает релиз и проверяет прежний. Ошибки после `process_start`
выпуск не откатывают. Успешный pytest не доказывает выкладку. Внешний smoke /notify
отправляет настоящее сообщение: выполнять только по разрешению.
