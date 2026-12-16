---
name: model-selector-flat
enabled: true
event: file
conditions:
  - field: file_path
    operator: regex_match
    pattern: "\.js$"
  - field: content
    operator: regex_match
    pattern: "Часто используемые|Все модели|Экспериментальные"
action: warn
---

**Селектор моделей — один плоский список**

CLAUDE.md: групп «Часто используемые» / «Все модели» / «Экспериментальные» нет —
не возвращать. Сортировка по качеству (`quality_scores`), без статистики — в конце по title.
