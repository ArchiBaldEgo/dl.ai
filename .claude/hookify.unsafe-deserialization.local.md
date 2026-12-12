---
name: unsafe-deserialization
enabled: true
event: file
conditions:
  - field: content
    operator: regex_match
    pattern: "yaml\.load\s*\(\s*[^,)]*\)|pickle\.loads?\s*\("
action: warn
---

**Небезопасная десериализация**

`yaml.load()` без `Loader=SafeLoader` и `pickle.load*()` на недоверенных данных —
RCE. Используй `yaml.safe_load()`; pickle — только для доверенных внутренних данных.
