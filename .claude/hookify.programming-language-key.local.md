---
name: programming-language-key
enabled: true
event: file
conditions:
  - field: file_path
    operator: regex_match
    pattern: "\.js$"
  - field: content
    operator: regex_match
    pattern: "programming_language_id"
action: warn
---

**Ключ языка в serialize_topic — `programming_language`**

CLAUDE.md: `serialize_topic` отдаёт язык под ключом `programming_language`,
не `programming_language_id`. Клиентские фильтры читают `t.programming_language`.
