---
name: csrf-exempt-guard
enabled: true
event: file
conditions:
  - field: content
    operator: regex_match
    pattern: "@csrf_exempt"
action: warn
---

**@csrf_exempt в dlai**

CLAUDE.md / Security baseline: `@csrf_exempt` без сильной аутентификации запрещён.
Проверь, что вьюха реально требует аутентификации (как `transcribe_audio`), и обоснуй исключение.
