# Деплой alertsbot

Выкладка идёт общей командой `deploy` с web, как у translate, zoom, zoom-audit и asr-llm.
Push в main ничего не выкладывает. Прод: `/alertsbot`, пользователь/юнит `alertsbot`,
Python 3.10.12. Выпуск и откат требуют разрешения владельца.

Конфигурация — `deploy.conf` в корне репо: `gate=scripts/release-gate.sh`,
`install=scripts/deploy-install.sh`, `logs=scripts/process-log`,
`health=http://127.0.0.1:9100/readyz`, `processes=alertsbot`. Контракт механики —
`/home/server/infra/docs/deploy.md`.

## Выпуск и откат

С web, из чистого `main`:

```bash
deploy alertsbot            # гейт на HEAD, push, установка и проверка
deploy rollback alertsbot   # прежний релиз без сборки
deploy status alertsbot     # SHA на хосте, SHA в origin и последняя история
journalctl -t deploy-alertsbot
tail -n 20 /alertsbot/.deploy/history
```

`scripts/release-gate.sh BASE SHA` собирает тестовый образ из `python:3.10.12-slim`, ставит
`requirements-dev.txt` и гоняет ruff, mypy и pytest: адресно через pytest-testmon, полный набор
по закрытому списку, только документы — без тестов с названной причиной. Пустой адресный набор —
красный. База testmon — `/home/server/omc/alertsbot/.deploy/testmon`; нет базы стоящего релиза —
гейт просит `scripts/release-gate.sh --seed BASE`.

`scripts/deploy-install.sh release BASE SHA` работает в `/alertsbot`:

1. Проверяет, что HEAD равен BASE и отслеживаемые файлы не изменены; иначе код 3 без действий.
2. Делает `git fetch` и `git reset --hard SHA` от пользователя `alertsbot`, сверяет HEAD.
3. Ставит зависимости: `.venv/bin/pip install -q -r requirements.txt`.
4. Пишет `DEPLOY_SWITCH_FILE` и запускает `bash scripts/install_units.sh` нового релиза.

Любой сбой возвращает BASE: `git reset --hard BASE`, pip и `install_units.sh` BASE, код 3.
Если возврат не удался — ненулевой код, не 3 и не 4. Откат `deploy rollback` делает то же
с `DEPLOY_PREVIOUS_SHA` без сети. `.deploy/`, `.env` и неотслеживаемые файлы не трогаются,
`git clean` не выполняется; `.deploy/` в `.gitignore`.

`scripts/process-log SINCE alertsbot` проверяет, что сервис active, берёт его InvocationID и
читает только записи этого запуска из `system.journal` и архивов новее SINCE. Проверка после
переключения ждёт `process_start` с полным SHA выпуска, отсутствие ERROR/5xx без
`outcome=retry` и ответ 200 от `readyz`. При провале команда сама откатывает релиз
`deploy-install.sh rollback` и проверяет прежний.

## Данные и настройки

`.env` уже содержит заполненные секреты. Адрес задаёт `systemd/alertsbot.socket`, а не
`ALERTS_APP_HOST`/`ALERTS_APP_PORT`. Юниты ставит и сервис рестартит `scripts/install_units.sh`;
при переходе со старого юнита он останавливает сервис и поднимает сокет. Продовый `.env` не изменяется при выкладке.
`ALERTS_ENV=prod` запрещает старт с пустыми/placeholder секретами.

Новый юнит: `StateDirectory=alertsbot`, `StateDirectoryMode=0700`, `UMask=0077`.
systemd создаёт `/var/lib/alertsbot` для пользователя alertsbot. По умолчанию
`ALERTS_DB_PATH=/var/lib/alertsbot/alerts.db`; если `.env` задаёт путь, он имеет
приоритет над Environment юнита и должен быть доступен пользователю alertsbot.
На существующем хосте добавлять настройку в `.env` для стандартного пути не требуется.
Схема SQLite создаётся приложением при первом доступе, без отдельного мигратора.
Данные хранятся 5 лет и переживают git reset/деплой/откат.

## Проверки на хосте

```bash
systemctl status alertsbot --no-pager
curl -fsS http://127.0.0.1:9100/healthz
curl -fsS http://127.0.0.1:9100/readyz
journalctl -u alertsbot -n 100 --no-pager -o cat
diff /etc/systemd/system/alertsbot.service /alertsbot/systemd/alertsbot.service
diff /etc/systemd/system/alertsbot.socket /alertsbot/systemd/alertsbot.socket
systemctl is-active alertsbot.socket
```

Живость: `healthz` → ok. Готовность: `readyz` → ready (конфиг и БД; не Telegram).
Обязательны `process_start` с полным SHA выпуска, отсутствие ERROR в журнале нового запуска до
приёмки релиза и установленный юнит, совпадающий с репо. Журнал выпуска — `journalctl -t deploy-alertsbot`,
история — `/alertsbot/.deploy/history`. Чтение последних алертов через python3+sqlite3 —
[AGENTS.md](../AGENTS.md). Политика journald на хосте должна хранить JSON-логи минимум 14 дней;
репо её не меняет.

## Пересыльщик во вкладку (web)

Отдельный stdlib-скрипт читает новые строки SQLite с mts по SSH, только `mode=ro`,
и раз в минуту отправляет одну сводку в `admin/alerts`. Токен tpanel нужен только
на web; mts его не получает. Устанавливается вручную на web, независимо от
выкладки FastAPI на mts:

```bash
sudo install -m 0755 scripts/tab_forwarder.py /usr/local/bin/alerts-tab-forwarder
sudo install -m 0644 systemd/web/alerts-tab-forwarder.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now alerts-tab-forwarder.timer
systemctl status alerts-tab-forwarder.timer --no-pager
journalctl -u alerts-tab-forwarder -n 100 --no-pager -o cat
```

Пользователю server должны быть доступны SSH-ключ и алиас `mts-alerts` (пользователь
`alerts-forwarder` с forced command, infra 99d64ff), бинарь
`/usr/local/bin/tpanel` и его `~/.config/tpanel/api.env`. На mts требуется
беспарольный `sudo -n -u alertsbot /usr/local/libexec/alertsbot-read-history` для чтения истории.
`install_units.sh` устанавливает root-владеющий скрипт и правило sudo, которое отключает
журналирование только этой команды. Остальные sudo-команды журналируются как прежде. Каталог
`/var/lib/prometheus/node-exporter` должен уже существовать и собираться
textfile-коллектором node-exporter.

systemd создаёт `/var/lib/alerts-tab-forwarder` (0700); файл `last_id` (0600)
содержит последний обработанный id. Первый запуск начинает с текущего max(id),
старые алерты не пересылает. За проход — до 100 строк по возрастанию id;
pending младше пяти минут останавливает префикс, более старый показывается как
`pending (итог неизвестен)`. cached=1 не показывается, но позиция продвигается.
Сводка до 6000 символов: у каждого алерта тот же текст, что в Telegram, — message и details,
каждое до 4096 символов; не вместившиеся алерты
уходят следующей сводкой, позиция продвигается только до последнего показанного.
Позицию сначала проверяет запись, потом идёт отправка: иначе сбой записи повторял бы
сводку каждую минуту.
Маршрут: ssh напрямую по tailnet (`100.89.26.10`), при недоступности — алиас `mts-alerts`
через vpn. Недоступен mts, alertsbot не готов (`readyz`), история не читается или
с web не открывается `https://aiomc.ru/alerts/readyz`, а проба Prometheus с vpn
(`probe_success{job="probe_http"}`) тоже не 1 или не читается
дольше 3 минут — одно сообщение во вкладку и одно о восстановлении
(`/var/lib/alerts-tab-forwarder/outage`). Так же отдельно сообщается сбой маршрута alertsbot
в Telegram (`telegram_outage`). Его хелпер истории берёт из
`telegram_route_up{route="alertsbot"}` монитора infra в textfile на mts. Алерт
`TelegramProxyAllDown` идёт мимо истории, и без этого вкладка о сбое не узнала бы. Данные
старше 5 минут сбой не открывают и не закрывают. Сроки те же, что у алерта: если
`telegram_route_reachable` равен 1 (путь жив, Telegram не отвечает только боту), сообщение
приходит через 20 минут, при отказе прокси или сети — через 3.
При сбое SSH/tpanel позиция сохраняется для повтора. Если доставка уже произошла,
но запись позиции не удалась или процесс оборвался, следующая попытка может
повторить сводку.

Вкладка задаётся через `Environment=ALERTS_TAB=…` в override сервиса
(`sudo systemctl edit alerts-tab-forwarder.service`). Для обновления скрипта
достаточно повторить install; при изменении юнитов выполнить daemon-reload.
Остановка: `sudo systemctl disable --now alerts-tab-forwarder.timer`;
уже запущенный проход завершится. Позицию при обновлении/откате сохранять.

После каждого успешного ExecStart, включая пустой проход, ExecStartPost от root
атомарно обновляет `/var/lib/prometheus/node-exporter/alerts_tab_forwarder.prom`
(0644). Метрика `alerts_tab_forwarder_last_success_timestamp_seconds` — Unix-время
последнего успеха; устаревание более десяти минут означает пропавший пульс.
Сбой прохода оставляет прежний пульс. Пустые проходы молчат, работа даёт один
JSON-итог с числом, диапазоном id и длительностью; ошибка — ERROR с этапом и
безопасной причиной. Версия в журнале — первые 12 символов SHA256 скрипта.
