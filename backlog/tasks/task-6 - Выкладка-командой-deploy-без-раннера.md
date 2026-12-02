---
id: TASK-6
title: Выкладка командой deploy без раннера
status: In Progress
assignee:
  - sess_d4ebd1575bf83ab9ef5e
created_date: '2026-12-02T14:02:00Z'
updated_date: '2026-12-02T14:28:00Z'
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
- [ ] #1 deploy.conf, гейт, скрипт установки и источник журнала по контракту
- [ ] #2 Workflow .gitea и .github/workflows.disabled удалены в первом пушимом коммите
- [ ] #3 Первая выкладка deploy alertsbot: код 0, история success, health 200, журнал без ERROR
- [ ] #4 AGENTS.md и docs по коду
<!-- AC:END -->
