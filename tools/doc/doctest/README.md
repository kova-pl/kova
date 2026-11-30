# Keel doctests

Run with Python 3.10+ and a native Stage-1 `keelc`.

```sh
tools/doc/doctest/run.py --compiler build/keelc docs/tutorial.md
tools/doc/doctest/run.py --package-root my-package --json --sanitize=mem tutorial.md
```

Supply files or directories. With no paths, the runner scans the current
directory. It reads Markdown and the `///`, `//!`, and `/** ... */` documentation
comments in Keel source. It searches for the nearest `keel.mod` for each file.
Use `--package-root` to supply the context of documents outside the package.
For a standalone Keel file, the runner imports that file and resolves imports
from its source directory. Fences can appear in Markdown lists and block quotes.
The compiler defaults to `KEELC`, the repository's `build/keelc`, or `keelc` on
`PATH`.

A `keel` fence runs by default. Add flags separated by commas or spaces, or
use `@doctest(...)` in the fence info or immediately above the fence.

| Fence info | Verification |
| --- | --- |
| `keel` | Build the example and require DocDomain for execution. |
| `keel @doctest(isolation: .process)` | Build and run the example in a native subprocess. |
| `keel,no_run` | Check the example without executing it. |
| `keel,ignore` | Skip the example. |
| `keel,compile_fail` | Require an error from the example. |
| `keel @doctest(compile_fail: "E0211")` | Require compiler error E0211. A quoted message substring also works. |
| `keel @doctest(should_panic: "assertion failed", isolation: .process)` | Require a Keel fatal trap, optionally matching its message. |

Lines prefixed with `# ` are included as setup code. The runner supplies
`fn main()` when needed and puts imports and declarations outside the generated
function. It compiles examples as external callers and imports the documented
module or package entry when the example has no import for it. An example's
explicit package name is replaced by the generated caller's name.

The JSON report has a `summary` with `checked`, `passed`, `failed`, and `skipped`
counts, and an `examples` array with block locations, modes, isolation metadata,
and diagnostics. `checked` includes every non-skipped example. Lines and UTF-8
byte columns are one-based. The exit status is 1 for failing examples and 2
for CLI or input errors.

Native examples build with optimized line tables for panic source locations.
The native runner reports a failure at the example location when execution
requires DocDomain. Compilation-only modes work with either isolation setting.
Explicit `.process` execution uses a fresh process and temporary working
directory with ordinary host permissions. Use that mode for trusted examples.
`--timeout` sets the wall-clock limit per subprocess (default 30 seconds).
