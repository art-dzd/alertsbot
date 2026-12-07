---
id: TASK-8
title: >-
  Остановка при недоступном Telegram кончается SIGKILL и оставляет строки
  pending
status: In Progress
assignee:
  - sess_d4ebd1575bf83ab9ef5e
created_date: '2026-12-07T14:58:00Z'
updated_date: '2026-12-07T18:09:00Z'
labels: []
dependencies: []
ordinal: 8000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
07.12 17:55 МСК: при перезапуске на новый .env (прокси Telegram резали) uvicorn 90 с держал stop-sigterm. Старый процесс до конца принимал /notify, каждый запрос по 20–30 с перебирал мёртвые прокси. Затем systemd добил SIGKILL, и строки 634–637 остались pending: досылка берёт только failed с 502. Сейчас потерь нет, отбой ezsbot дошёл в 638, но алерт без повтора у отправителя так пропал бы. Запись — bugs/llm-gate.md в репо alerts (07.12.2026 17:36).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [ ] #1 Остановка при недоступном Telegram укладывается в TimeoutStopSec без SIGKILL
- [ ] #2 Строка, которую процесс не довёл до итога, не остаётся pending навсегда и попадает в досылку или итог
- [ ] #3 Тест на остановку во время перебора прокси
<!-- AC:END -->
