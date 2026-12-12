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
