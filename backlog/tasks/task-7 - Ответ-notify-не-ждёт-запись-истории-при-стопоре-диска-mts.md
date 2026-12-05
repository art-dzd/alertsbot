---
id: TASK-7
title: Ответ /notify не ждёт запись истории при стопоре диска mts
status: In Progress
assignee:
  - sess_d4ebd1575bf83ab9ef5e
created_date: '2026-12-04T12:53:00Z'
updated_date: '2026-12-05T07:14:00Z'
labels:
  - bug
dependencies: []
priority: low
ordinal: 7000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Ревью 04.12: при стопоре диска mts (забытый journalctl 03.12–04.12) notify_done шёл 24,9 с (04.12 00:35:13 UTC) и 8,0 с (03:03:03 UTC) при telegram_ms около 0,33 с — остальное запись истории в SQLite. Юрпортал по таймауту записал ERROR alert_send_failed ReadTimeout (608 и 609), хотя алерты дошли и есть в истории. TASK-2 снял блокировку event loop, но ответ отправителю всё ещё ждёт историю. Гипотеза: строку pending можно писать не на пути ответа или с коротким сроком. Решить, стоит ли: стопоры редкие, отправители с повтором дадут cached=1.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Тест: медленная запись истории не задерживает ответ /notify дольше доставки в Telegram
- [ ] #2 Строка истории не теряется при медленном диске
<!-- AC:END -->
