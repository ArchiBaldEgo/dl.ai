---
name: verify-false
enabled: true
event: file
conditions:
  - field: content
    operator: regex_match
    pattern: "verify\s*=\s*False"
action: warn
---

**`verify=False` для HTTPS**

Security baseline: `verify=False` допустим только в local-dev через
`SKIP_SSL_VERIFICATION`. В проде — запрещён.
