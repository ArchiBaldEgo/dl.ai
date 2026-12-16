---
name: csrf-cookie-in-requestfactory
enabled: true
event: file
conditions:
  - field: file_path
    operator: regex_match
    pattern: "tests?\.py$"
  - field: content
    operator: regex_match
    pattern: "CSRF_COOKIE"
action: warn
---

**Не ставь CSRF_COOKIE вручную в RequestFactory-тестах**

CLAUDE.md: ручная установка `CSRF_COOKIE` маскирует проблему — строгий алфавит,
`"test-token"` падает с `ValueError`. Для admin-view POST JSON используй
`content_type="application/json"`.
