# Команды alertsbot

## Подготовка окружения
```bash
python3 -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
```

## Локальный запуск
```bash
uvicorn alertsbot.app:app --host 0.0.0.0 --port 9100
```

## Проверка health
```bash
curl -fsS http://127.0.0.1:9100/healthz
```

## Отправка тестового уведомления
```bash
curl -X POST http://127.0.0.1:9100/notify \
  -H 'Content-Type: application/json' \
  -H "X-Alerts-Token: ${ALERTS_TOKEN}" \
  -d '{"service":"alertsbot","title":"test","message":"hello"}'
```

## Выкладка и откат

С web, из чистого `main`:

```bash
deploy alertsbot
deploy rollback alertsbot
deploy status alertsbot
journalctl -t deploy-alertsbot
```

## Диагностика systemd
```bash
systemctl status alertsbot --no-pager
journalctl -u alertsbot -n 200 --no-pager
systemctl restart alertsbot
# Остановить совсем: stop alertsbot только гасит процесс, порт держит сокет,
# и следующее соединение снова запустит сервис.
sudo systemctl stop alertsbot.socket alertsbot
```

## Быстрая проверка синтаксиса Python
```bash
python -m compileall alertsbot
```

## Lint / Build

```bash
.venv/bin/python -m pytest -q --tb=short
.venv/bin/python -m ruff check .
.venv/bin/python -m mypy
```

История, JSON-журнал и команды их чтения: [AGENTS.md](../AGENTS.md).
