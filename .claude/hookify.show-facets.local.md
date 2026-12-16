---
name: show-facets-never
enabled: true
event: file
conditions:
  - field: content
    operator: regex_match
    pattern: "show_facets\s*=\s*admin\.ShowFacets\.(?!NEVER)"
action: warn
---

**show_facets должен быть NEVER**

CLAUDE.md: во всех ModelAdmin с `list_filter` — `show_facets = admin.ShowFacets.NEVER`.
Иначе changelist заметно тормозит. Не возвращать другие значения.
