# Kova Path Components

`std.path.components` implements pure lexical path processing for
[Kova](https://github.com/kova-pl/kova). It never reads metadata, resolves
links, polls the host separator, or touches the filesystem. Every operation is
deterministic from its input text and explicit `PathStyle`.

The public source is named `components.kova` in the Kova tree. The checked-in
bridge alias is `components.kova` so the current compiler can compile it while
the `.kova` toolchain is being brought up.

## Styles

| Style | Separators | Prefixes |
| --- | --- | --- |
| `PathStyle.Posix` | `/` | none |
| `PathStyle.Windows` | `/` accepted, `\` canonical | drive, UNC, verbatim, device namespace |

Windows prefix variants mirror the established path taxonomy:

- `Prefix.Disk(letter)` for `C:`
- `Prefix.UNC(server, share)` for `\\server\share`
- `Prefix.VerbatimDisk(letter)` for `\\?\C:`
- `Prefix.VerbatimUNC(server, share)` for `\\?\UNC\server\share`
- `Prefix.DeviceNS(name)` for `\\.\COM1`
- `Prefix.Verbatim(name)` for other `\\?\...` namespaces

UNC and verbatim-UNC prefixes are rooted even when the final share character is
not followed by a separator. Drive prefixes become rooted only at `C:\`.

## Components

`PathView.components()` and `PathBuf.components()` return a cursor yielding
`Component.Prefix`, `Component.RootDir`, `Component.CurDir`,
`Component.ParentDir`, and `Component.Normal(text)` values.

Interior `.` components and repeated separators are skipped. A leading `.` is
reported as `CurDir`, and parent components are preserved for callers that need
the lexical sequence. Trailing separators do not produce an empty normal
component.

## API

```kova
import std.path.components.{PathBuf, PathStyle, PathView}

let view = PathView.posix("/srv/app/../etc/config.toml")
let parent = view.parent()
let name = view.file_name()
let stem = view.file_stem()
let ext = view.extension()
let clean = view.normalize_lexical()
let owned = view.to_path_buf()
let child = owned.join(PathBuf.posix("overrides/local.conf"))

let win = PathView.windows("C:\\work\\..\\logs\\app.log")
let win_path = win.to_path_buf()
```

`PathView` is immutable and borrowed from caller-owned text. `PathBuf` owns its
text and remains a pure value. `push` and `pop` are functional: they return a
new `PathBuf` and leave the receiver value unchanged.

## Semantic Rules

- `parent` removes the final effective component. Prefix and root structure are
  retained. Empty paths, roots, and prefix-only Windows paths have no parent.
- `file_name` returns the final `Normal` component. Paths ending in `..`, a
  root, or a Windows prefix have no file name.
- `file_stem` and `extension` use the final dot in the file name. A leading dot
  is not an extension separator, while a trailing dot produces an empty
  extension and is removed from the stem.
- `starts_with` and `strip_prefix` compare components, so repeated separators
  and interior `.` do not change the answer. An empty prefix always matches.
  Windows normal components and prefixes compare ASCII-case-insensitively.
- `join` is a no-op for an empty child. A child with a Windows prefix replaces
  the receiver. A root-relative Windows child retains the receiver's drive or
  UNC prefix while replacing its body. Only a bare `Prefix.Disk` such as `C:`
  attaches directly to a relative child; a bare verbatim drive receives a
  separator so it remains a verbatim drive.
- `normalize_lexical` removes `.` and resolves `..` against preceding normal
  components. Relative paths preserve leading `..`; rooted paths clamp them at
  the root. A Windows drive-relative path may retain `..` after its prefix.
  Windows verbatim `\\?\` paths (`Prefix.Verbatim`, `Prefix.VerbatimDisk`,
  and `Prefix.VerbatimUNC`) are returned unchanged without `.` or `..` lexical
  folding, matching NT verbatim path semantics. Empty input stays empty, while
  a nonempty relative path that reduces to nothing becomes `.`.
- Recomposed paths use the selected style's canonical separator. Trailing
  separators are removed except for root-only output. On Windows, an unrooted,
  unprefixed result that would start with a drive-shaped normal component gains
  a leading `.\` marker so reparsing preserves that component. Recomposition
  preserves embedded NUL bytes, so such paths remain invalid.

All joins and prefix comparisons expect both operands to use the same
`PathStyle`. Call `with_style` when explicitly reinterpreting text.
