---
id: TASK-6
title: Выкладка командой deploy без раннера
status: Done
assignee:
  - sess_d4ebd1575bf83ab9ef5e
created_date: '2026-12-02T14:02:00Z'
updated_date: '2026-12-02T14:32:00Z'
labels: []
dependencies: []
ordinal: 6000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Владелец 02.12 через admin/admin: CI-раннеры убираем. alertsbot переходит с Gitea-раннера deploy-mts на общую команду deploy с web (контракт /home/server/infra/docs/deploy.md, образцы translate и zoom-audit).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 deploy.conf, гейт, скрипт установки и источник журнала по контракту
- [x] #2 Workflow .gitea и .github/workflows.disabled удалены в первом пушимом коммите
- [x] #3 Первая выкладка deploy alertsbot: код 0, история success, health 200, журнал без ERROR
- [x] #4 AGENTS.md и docs по коду
<!-- AC:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
Сделано 02.12: 3149c8e (переезд, swarm), e19a80a (правки ревью Sonnet). Первая выкладка deploy alertsbot 20261202T142824Z-74d1: код 0, success, гейт 155 с, хост 18 с; на mts e19a80a, process_start с полным SHA, healthz/readyz 200, журнал запуска без ERROR. Заданий alertsbot в Gitea после переезда нет, секретов и переменных не было; кэши CI на mts удалены.
<!-- SECTION:NOTES:END -->
