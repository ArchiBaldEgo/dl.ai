---
name: test-settings
enabled: true
event: bash
conditions:
  - field: command
    operator: contains
    pattern: "manage.py test ai"
  - field: command
    operator: not_contains
    pattern: "test_settings"
action: warn
---

**Тесты требуют DjangoTest.test_settings**

CLAUDE.md: `python manage.py test ai` зелёный только с
`--settings=DjangoTest.test_settings` (и Postgres-сервисом `db`).
Проверь также `REDIS_URL=` для локального прогона.
