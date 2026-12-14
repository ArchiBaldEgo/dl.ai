---
name: form-action-shadowing
enabled: true
event: file
conditions:
  - field: file_path
    operator: regex_match
    pattern: "\.js$"
  - field: content
    operator: regex_match
    pattern: "\bform\.action\b"
action: warn
---

**`form.action` затеняется полем формы**

CLAUDE.md: при `<input name="action">` свойство `form.action` возвращает INPUT, не URL.
Читай `form.getAttribute('action')` — иначе 404.
