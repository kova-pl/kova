# DWU-003 Path Component Gate

This suite exercises the Kova `std.path.components` lexical contract with no
filesystem access. The checked-in test source remains `.keel` only while the
current bridge compiler is used; the intended Kova extension is `.kova`.

## Run

```sh
tests/dwu/003/run.sh
```

The harness checks formatting, compiles the suite, runs it in a private
temporary directory, compares stdout with `main.stdout`, removes that directory
on exit, and expects:

```text
dwu-003 path components PASS
```

The compiler defaults to the repository-relative `build/keelc`, falls back to
`keelc` on `PATH`, and can be overridden with `KOVA_BIN` or `KEELC`.
The harness also maps the retired one-letter compiler override used by older
shared launchers onto `KOVA_BIN`, so existing invocations keep working.

## Vector Coverage

- Empty input, root-only input, repeated separators, and trailing separators
- POSIX and Windows component ordering, including leading `.` and parent `..`
- Drive, UNC, verbatim drive, verbatim UNC, device namespace, and generic
  verbatim prefixes
- Root-relative Windows joins, bare disk attachment, and verbatim-drive separation
- Parent and `pop` behavior for empty, root, drive, UNC, and normal paths,
  including scratch-handle release when there is no parent
- File names, hidden files, multi-dot names, trailing dots, and empty extensions
- Component-wise `starts_with` and `strip_prefix`, including case folding for
  Windows normal components
- Lexical normalization for relative escape preservation, rooted clamping,
  drive-shape guards, and embedded NUL preservation
- `PathView` to `PathBuf` and `PathBuf` to `PathView` round-trips with style
  preservation
