---
name: multiline-template-comment
enabled: true
event: file
conditions:
  - field: file_path
    operator: regex_match
    pattern: "\.html$"
  - field: content
    operator: regex_match
    pattern: "(?m)\{#[^\n#]*$"
action: warn
---

**Многострочный `{# … #}` не работает**

CLAUDE.md: `{# … #}` только в одну строку. Многострочный комментарий —
`{% comment %}…{% endcomment %}` и ПОСЛЕ `{% extends %}`.
