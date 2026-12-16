---
name: jobs-lock-deadlock
enabled: true
event: file
conditions:
  - field: file_path
    operator: regex_match
    pattern: "\.py$"
  - field: content
    operator: regex_match
    pattern: "_jobs_lock"
  - field: content
    operator: regex_match
    pattern: "_append_log|_update_job"
action: warn
---

**Возможный deadlock на `_jobs_lock`**

CLAUDE.md: `threading.Lock` раннеров нереентерабельный. Не вызывай
`_append_log` / `_update_job` внутри `with _jobs_lock` — вынеси вызов наружу.
