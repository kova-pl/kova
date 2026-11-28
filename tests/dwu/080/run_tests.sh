#!/usr/bin/env bash
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(cd "$here/../../.." && pwd)"
if [[ -n "${KEELC:-}" ]]; then
    compiler="$(command -v "$KEELC")"
elif [[ -x "$root/build/keelc" ]]; then
    compiler="$root/build/keelc"
elif command -v keelc >/dev/null 2>&1; then
    compiler="$(command -v keelc)"
elif [[ -x "$HOME/code/keel/build/keelc" ]]; then
    compiler="$HOME/code/keel/build/keelc"
else
    echo 'keelc not found; build it or set KEELC' >&2
    exit 1
fi
compiler="$(cd "$(dirname "$compiler")" && pwd)/$(basename "$compiler")"

fixtures="$here/fixtures"
package="$fixtures/package"
scratch="$(mktemp -d "${TMPDIR:-/tmp}/keel-dwu-080.XXXXXXXX")"
trap 'rm -rf "$scratch"' EXIT
runner=(python3 "$root/tools/doc/doctest/run.py" --compiler "$compiler")

expect_success() {
    local output="$1"
    shift
    if ! "${runner[@]}" --json "$@" "$package" > "$output"; then
        cat "$output" >&2
        return 1
    fi
}

"$compiler" fmt --check "$package/src/parts.keel"
expect_success "$scratch/pass.json"
expect_success "$scratch/sanitize.json" --sanitize=mem
"${runner[@]}" --json "$fixtures/standalone" > "$scratch/standalone.json" || {
    cat "$scratch/standalone.json" >&2
    exit 1
}
result=0
"${runner[@]}" --json --package-root "$package" "$fixtures/failures.md" > "$scratch/fail.json" || result=$?
if [[ "$result" -ne 1 ]]; then
    cat "$scratch/fail.json" >&2
    echo "expected doctest failures to exit 1, got $result" >&2
    exit 1
fi

python3 - "$fixtures" "$scratch" <<'PY'
import json
import sys
from pathlib import Path

fixtures, scratch = map(Path, sys.argv[1:])
fixtures = fixtures.resolve()


def report(name, expected):
    document = json.loads((scratch / name).read_text())
    assert document["summary"] == expected, document
    return document["examples"]


def location(item, path, marker, token=None):
    file = fixtures / path
    lines = file.read_text().splitlines()
    line, = (number for number, text in enumerate(lines, 1) if marker in text)
    start = lines[line - 1].index(token or marker)
    assert Path(item["file"]) == file, item
    assert item["line"] == line, item
    assert item["column"] == start + 1, item


success = {"checked": 11, "passed": 11, "failed": 0, "skipped": 1}
examples = report("pass.json", success)
assert examples == report("sanitize.json", success)
assert [item["mode"] for item in examples].count("run") == 3, examples
assert [item["mode"] for item in examples].count("no_run") == 4, examples
assert [item["status"] for item in examples if item["mode"] == "ignore"] == ["skipped"]

lib = "package/src/lib.keel"
guide = "package/guide.md"
list_start = next(index for index, item in enumerate(examples)
                  if item["file"].endswith("guide.md") and item["mode"] == "should_panic") + 1
for item, marker in zip(examples[list_start:list_start + 3],
                        ("let list_example", "let top_level_example", "let quoted_list_example"), strict=True):
    location(item, guide, marker)
block = next(item for item in examples if item["file"].endswith("lib.keel") and item["mode"] == "run")
location(block, lib, "let base = 21")
panic = next(item for item in examples if item["mode"] == "should_panic")
assert panic["expected"] == "assertion failed" and panic["isolation"] == "process", panic
assert panic["diagnostics"][0]["code"] == "ExplicitPanic", panic
location(panic["diagnostics"][0], guide, "assert(answer() == incorrect_value)")
code = next(item for item in examples if item["expected"] == "E0211")
assert code["diagnostics"][0]["code"] == "E0211", code
location(code["diagnostics"][0], lib, "let hidden = secret()", "secret()")
substring = next(item for item in examples if item["expected"] == "private function `secret`")
assert substring["diagnostics"][0]["code"] == "E0211", substring

standalone = report("standalone.json", {"checked": 2, "passed": 2, "failed": 0, "skipped": 0})
location(standalone[0], "standalone/example.keel", "import nested.offset")
private = standalone[1]["diagnostics"][0]
assert private["code"] == "E0211", private
location(private, "standalone/example.keel", "/// hidden_value()", "hidden_value()")

failures = report("fail.json", {"checked": 11, "passed": 0, "failed": 11, "skipped": 0})
(untyped, false_pass, wrong_error, missing_panic, exit_status, unexpected_panic,
 no_run, wrong_panic, unavailable_domain, unclosed_list, after_unclosed_list) = failures
location(untyped, "failures.md", "let ok = 1")
location(untyped["diagnostics"][0], "failures.md", '"unexpected type"')
assert untyped["diagnostics"][0]["code"] == "E0202", untyped
location(false_pass, "failures.md", "assert(42 == answer())")
location(false_pass["diagnostics"][0], "failures.md", "assert(42 == answer())")
assert "but it succeeded" in false_pass["diagnostics"][0]["message"], false_pass
assert wrong_error["expected"] == "E0211" and wrong_error["diagnostics"][1]["code"] == "E0151", wrong_error
location(wrong_error["diagnostics"][1], "failures.md", "import unavailable")
assert "exited successfully" in missing_panic["diagnostics"][0]["message"], missing_panic
assert "status 7" in exit_status["diagnostics"][0]["message"], exit_status
assert unexpected_panic["diagnostics"][0]["code"] == "ExplicitPanic", unexpected_panic
location(unexpected_panic["diagnostics"][0], "failures.md", "assert(answer() == incorrect)")
location(no_run["diagnostics"][0], "failures.md", "missing_function()")
location(wrong_panic["diagnostics"][0], "failures.md", "assert(answer() == 0)")
assert "different panic" in wrong_panic["diagnostics"][-1]["message"], wrong_panic

location(unavailable_domain["diagnostics"][0], "failures.md", "assert(false) // Requires DocDomain.")
assert unavailable_domain["isolation"] == "domain", unavailable_domain
assert [item["message"] for item in unavailable_domain["diagnostics"]] == [
    "DocDomain isolation is unavailable with the native doctest runner"
], unavailable_domain
location(unclosed_list["diagnostics"][0], "failures.md", "missing_list_function()")
assert unclosed_list["diagnostics"][0]["message"] == "unclosed doctest fence", unclosed_list
location(after_unclosed_list["diagnostics"][0], "failures.md", "missing_after_unclosed_list()")

print("DWU 080 doctest checks passed")
PY
