---
name: rate-limited-views
enabled: true
event: file
conditions:
  - field: file_path
    operator: regex_match
    pattern: "ai/views\.py$"
  - field: content
    operator: regex_match
    pattern: "@rate_limited"
action: warn
---

**Двойной rate limit**

CLAUDE.md: `RateLimitMiddleware` уже считает каждый `/ai/` HTTP-запрос.
Не вешай ещё `@rate_limited` на вьюхи в `ai/views.py` — будет double-count.
