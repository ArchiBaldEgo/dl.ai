---
name: innerhtml-escape
enabled: true
event: file
conditions:
  - field: file_path
    operator: regex_match
    pattern: "\.(js|html)$"
  - field: content
    operator: regex_match
    pattern: "\.innerHTML\s*="
action: warn
---

**Экранируй HTML перед innerHTML**

CLAUDE.md: любой user/model HTML экранировать перед `innerHTML` — think-блоки модели
отдают сырыми. Для простого текста используй `textContent`.
