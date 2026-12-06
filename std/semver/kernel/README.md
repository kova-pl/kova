# SemVer kernel

Import `std.semver.kernel` in Keel. The kernel uses the Stage 1 string and
buffer ABI and has no package dependencies outside the kernel.

```keel
import std.semver.kernel

fn compatible_with_caret_one(text: String) -> bool {
    let version = parse_version(text) catch { return false }
    let range = parse_range("^1.2.0") catch { return false }
    return range.contains(version)
}
```

## Versions

`parse_version(text)` parses a complete `MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD]`
and returns a `Result[Version, SemVerError]`. Core components are nonnegative
`i64` values. Components above `9223372036854775807` return `Overflow`.
Numeric prerelease identifiers are compared by magnitude at any length.
`Version.compare` returns `-1`, `0`, or `1`, and `Version.equals` tests equality
in precedence order. Both ignore build metadata. `Version.to_string` includes
build metadata when present. [SemVer 2.0.0 specification](https://semver.org/spec/v2.0.0.html)

## Ranges

`parse_range(text)` returns a `Result[Range, RangeError]`. It accepts bare
versions, `=`, `<`, `<=`, `>`, `>=`, `^`, `~`, and hyphen ranges. ASCII
whitespace intersects terms, and `||` unions clauses. Whitespace is allowed
around a union, after a comparator, and at the ends of the expression.
A hyphen range requires whitespace on both sides of the hyphen.

| Operand or operator | Interpretation |
| --- | --- |
| A complete version | Bare or with `=`, matches equal precedence. Ordered comparators use SemVer precedence directly, including prereleases. |
| `*`, `1.*`, `1.2.*`, `1`, `1.2` | A version prefix. It covers every version within the specified core prefix, including prereleases. For a prefix, `>=` and `<` compare against its start, while `>` and `<=` exclude or include the entire prefix respectively. |
| `^1.2.3`, `^0.2.3`, `^0.0.3` | Starts at the operand and stops before the first prerelease of the next incompatible core. The upper bound increments the first nonzero specified component, or the last specified component when they are all zero. |
| `~1.2.3`, `~1.2`, `~1` | Starts at the operand and stops before the first prerelease of the next minor, or the next major if only the major is specified. |
| `1.2.3 - 2.3.4` | Includes both endpoints. With a prefix endpoint, the left endpoint starts at the first version in the prefix and the right endpoint includes the entire prefix. |

Build metadata has no effect on membership. A valid expression can describe
an empty set. Malformed expressions return `InvalidRange`, and components
outside the supported range return `Overflow`.

Use `Range.contains(version)` for membership, `Range.is_satisfiable()` to
test whether a member exists, and `Range.intersection(other)` or
`Range.union(other)` to combine ranges. `Range.canonical()` emits a
parseable, precedence-sorted expression and merges overlapping or adjacent
intervals. It uses `=v` for a singleton, `>=lo <hi` for a bounded interval,
`*` for the full domain, and `<0.0.0-0` for the empty set.

## Acceptance tests

Run `tests/dwu/001/run.sh` from the repository. It uses `build/keelc`, then
the release or debug compiler for the current CMake preset. Set `KEELC` to
another executable compiler when needed.

The bootstrap harness stages the kernel and shared cases in a temporary
directory and imports the kernel by its local filename. The standard harness
stages a temporary compiler root whose `std` directory targets this checkout.
It then imports `std.semver.kernel` from the worktree even when the compiler
supplied by `KEELC` has its own installed standard library. Pass `bootstrap`
or `standard` to run one harness.
