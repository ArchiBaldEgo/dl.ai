---
name: moscow-tz
enabled: true
event: file
conditions:
  - field: content
    operator: regex_match
    pattern: "timedelta\s*\(\s*hours\s*=\s*3\s*\)"
action: warn
---

**Не хардкодь +3 часа**

CLAUDE.md: используй `MOSCOW_TZ` из `ai/core/constants.py` + `timezone.localtime()`.
`timedelta(hours=3)` запрещён.
