# Kova 0.5 manifest settings

Settings are optional. Write them as fields of the existing Mod record or
as assignments immediately after it. Each setting may appear once.

```kova
Mod { name: "client", edition: "0.5" }
kova_version = "0.5.0"
allow_experimental = ["std.http"]

[capabilities]
net = true
fs = ["src", "assets"]
```

- `kova_version` is the minimum compiler version (major.minor.patch). The
  existing `kova` spelling is an alias. Edition accepts "0.5" or "0.5.0".
- Opt in by exact, unique std or x package names. Wildcards are invalid.
- The optional final capabilities table accepts unique keys `fs`, `net`,
  `env`, `proc`, `ffi`, and `unsafe`. Values are booleans or arrays of
  unique nonempty scope strings. An inline capabilities record uses the
  same schema. These settings are validated only and neither grant nor
  restrict runtime access in 0.5.0. Existing capability tag arrays remain valid.
- Git dependencies accept `git` with an optional selector (`rev`, `tag`, or
  `branch`) and optional `subdir` (normalized relative path without leading `/`,
  `..`, `.`, `\`, or escaping symlinks). Both SHA-1 (40-hex) and SHA-256
  (64-hex) repositories are supported; `kova.lock` records the canonical
  full-length commit OID and rejects truncated 40-char prefixes against SHA-256
  repositories with `lock.git_oid_format_mismatch`.
