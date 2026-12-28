"""KOV-2059 compile-fail negative and runtime matrix tests for BTreeMap/BTreeSet Ord migration."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
EXE = Path(sys.argv[1]).resolve()
ENV = dict(
    os.environ,
    KEEL_FRONTEND_CACHE="0",
    KEEL_NO_CACHE="1",
    KEEL_SOURCE_ROOT=str(ROOT),
    KEEL_INSTALLED_ROOT=str(ROOT),
    KOVA_STD_DIR=str(ROOT / "std"),
    KEEL_STD_DIR=str(ROOT / "std"),
)


def run(command, path, expected=None):
    result = subprocess.run(
        [EXE, command, path],
        cwd=ROOT,
        env=ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )
    if expected is None:
        assert result.returncode == 0, f"{path.name} failed (rc={result.returncode}):\n{result.stdout[:1600]}"
    else:
        assert result.returncode != 0, f"{path.name} unexpectedly passed:\n{result.stdout[:1600]}"
        for token in expected:
            assert token in result.stdout, f"{path.name} missing {token!r}:\n{result.stdout[:1600]}"
    print("PASS", path.name, flush=True)


# 1. Runtime verification matrix (extremes, duplicates, splits/merges, reverse, oracle, R20/R25, cyclic Ord).
run("test", Path("tests/std_units/collections/btree_ord_migration_test.kova"))

with tempfile.TemporaryDirectory(prefix="kova-kov2059-") as folder:
    tmp = Path(folder)
    jobs = []

    def check_reject(name, source, *expected):
        path = tmp / f"{name}.kova"
        path.write_text(source, encoding="utf-8")
        jobs.append(("check", path, expected))

    # 2. Reject f32 and f64 (PartialOrd-only built-in floats) in BTreeMap and BTreeSet.
    for scalar in ("f32", "f64"):
        check_reject(
            f"btreemap_{scalar}",
            f"""package main
import std.collections.btree.{{BTreeMap}}
fn main() -> void {{
    let mut m = BTreeMap[{scalar}, i64].new()
    let _ = m.insert(1.0 as {scalar}, 1)
}}
""",
            "Ord",
        )
        check_reject(
            f"btreeset_{scalar}",
            f"""package main
import std.collections.btree.{{BTreeSet}}
fn main() -> void {{
    let mut s = BTreeSet[{scalar}].new()
    let _ = s.insert(1.0 as {scalar})
}}
""",
            "Ord",
        )

    # 3. Reject custom PartialOrd-only key (implements PartialEq + PartialOrd, NOT Eq / Ord).
    check_reject(
        "partial_ord_only_key",
        """package main
import std.cmp.{Ordering, PartialEq, PartialOrd}
import std.collections.btree.{BTreeMap}

struct PartialOnly { x: i64 }

impl PartialEq for PartialOnly {
    @no_suspend
    pub fn eq(self, other: PartialOnly) -> bool { return self.x == other.x }
}

impl PartialOrd for PartialOnly {
    @no_suspend
    pub fn partial_cmp(self, other: PartialOnly) -> Option[Ordering] {
        if self.x < other.x { return Some(Ordering.Less) }
        if self.x > other.x { return Some(Ordering.Greater) }
        return Some(Ordering.Equal)
    }
}

fn main() -> void {
    let mut m = BTreeMap[PartialOnly, i64].new()
    let _ = m.insert(PartialOnly { x: 1 }, 10)
}
""",
        "Ord",
    )

    # 4. Reject custom Eq-only key (no Ord).
    check_reject(
        "eq_only_key",
        """package main
import std.cmp.{Eq, PartialEq}
import std.collections.btree.{BTreeSet}

struct EqOnly { x: i64 }

impl PartialEq for EqOnly {
    @no_suspend
    pub fn eq(self, other: EqOnly) -> bool { return self.x == other.x }
}
impl Eq for EqOnly {}

fn main() -> void {
    let mut s = BTreeSet[EqOnly].new()
    let _ = s.insert(EqOnly { x: 1 })
}
""",
        "Ord",
    )

    # 5. Reject Ord impl missing Eq / PartialOrd supertraits (E0723).
    check_reject(
        "ord_missing_supertraits",
        """package main
import std.cmp.{Ord, Ordering}

struct BadOrd { x: i64 }
impl Ord for BadOrd {
    @no_suspend
    pub fn cmp(self, other: BadOrd) -> Ordering { return self.x.cmp(other.x) }
}
fn main() -> void {}
""",
        "E0723",
    )

    # 6. Reject Ord.cmp omitting `@no_suspend` (E0724).
    check_reject(
        "ord_missing_no_suspend",
        """package main
import std.cmp.{Eq, Ord, Ordering, PartialEq, PartialOrd}

struct MaySuspendKey { x: i64 }
impl PartialEq for MaySuspendKey {
    @no_suspend
    pub fn eq(self, other: MaySuspendKey) -> bool { return self.x == other.x }
}
impl Eq for MaySuspendKey {}
impl PartialOrd for MaySuspendKey {
    @no_suspend
    pub fn partial_cmp(self, other: MaySuspendKey) -> Option[Ordering] { return Some(Ordering.Equal) }
}
impl Ord for MaySuspendKey {
    pub fn cmp(self, other: MaySuspendKey) -> Ordering { return self.x.cmp(other.x) }
}
fn main() -> void {}
""",
        "E0724",
    )

    # 7. Reject StableOrdKey omitting @pure/@no_alloc/@no_suspend (E0724).
    check_reject(
        "stable_ord_missing_effects",
        """package main
import std.cmp.{Ordering}
import std.collections.{StableOrdKey}

struct UncheckedStable { x: i64 }
impl StableOrdKey for UncheckedStable {
    pub fn stable_cmp(self, other: UncheckedStable) -> Ordering { return self.x.cmp(other.x) }
}
fn main() -> void {}
""",
        "E0724",
    )

    # 8. R20: `get` returns immutable `[]V` (value mutation rejected at compile time) and
    #    structural node split/merge invalidates active `next()` cursors at runtime, while
    #    in-place value replacement preserves the cursor version.
    check_reject(
        "r20_immutable_get_view",
        """package main
import std.collections.btree.{BTreeMap}
fn main() -> void {
    let mut m = BTreeMap[i64, i64].new()
    let _ = m.insert(1, 10)
    let Some(view) = m.get(1) else { return }
    view[0] = 99
}
""",
        "E0",
    )

    for scenario, setup_code, mut_code, verify_code in (
        (
            "split",
            # Keys 0..11 fill the right leaf [4..10] to MAX_KEYS (7) across 3 nodes.
            "for i in 0..11 { let _ = m.insert(i, i * 10) }",
            "let _ = m.insert(100, 1000)",
            "assert(m.stats().nodes > before_nodes)",
        ),
        (
            "merge",
            # Keys 0..8 minus 7 leave left [0,1,2] and right [4,5,6] at MIN_KEYS (3) under root [3].
            "for i in 0..8 { let _ = m.insert(i, i * 10) }\n    let _ = m.remove(7)",
            "let _ = m.remove(3)",
            "assert(m.stats().nodes < before_nodes)",
        ),
        (
            "clear",
            "for i in 0..11 { let _ = m.insert(i, i * 10) }",
            "m.clear()",
            "assert(m.stats().nodes == 0)",
        ),
    ):
        trap_path = tmp / f"r20_cursor_invalidated_{scenario}.kova"
        trap_path.write_text(
            f"""package main
import std.collections.btree.{{BTreeMap}}
fn main() -> void {{
    let mut m = BTreeMap[i64, i64].new()
    {setup_code}
    // Value-only update through get_mut and duplicate insert preserves cursor version.
    let first = m.next()
    assert(first.is_some())
    if let Some(slot) = m.get_mut(1) {{ slot[0] = 111 }}
    let _ = m.insert(2, 222)
    let second = m.next()
    assert(second.is_some())
    // Structural mutation (split / merge / clear) must invalidate active cursor.
    let before_nodes = m.stats().nodes
    {mut_code}
    {verify_code}
    let _ = m.next()
}}
""",
            encoding="utf-8",
        )
        jobs.append(("run", trap_path, ("BTreeMap changed during iteration",)))

    # 9. R25: Ord does not grant Copy; copy-only projections and duplicate uses reject @unique Ord keys.
    check_reject(
        "r25_ord_does_not_grant_copy",
        """package main
import std.cmp.{Eq, Ord, Ordering, PartialEq, PartialOrd}

@unique
struct UniqueKey { id: i64 }
impl PartialEq for UniqueKey {
    @no_suspend
    pub fn eq(self, other: UniqueKey) -> bool { return self.id == other.id }
}
impl Eq for UniqueKey {}
impl PartialOrd for UniqueKey {
    @no_suspend
    pub fn partial_cmp(self, other: UniqueKey) -> Option[Ordering] { return Some(self.cmp(other)) }
}
impl Ord for UniqueKey {
    @no_suspend
    pub fn cmp(self, other: UniqueKey) -> Ordering { return self.id.cmp(other.id) }
}

fn main() -> void {
    let k = UniqueKey { id: 1 }
    let moved = move k
    assert(k.cmp(moved).is_eq())
}
""",
        "E0208",
    )

    for proj in ("first_key()", "keys()", "entries()", "rev_keys()"):
        check_reject(
            f"r25_unique_key_projection_{proj.split('(')[0]}",
            f"""package main
import std.cmp.{{Eq, Ord, Ordering, PartialEq, PartialOrd}}
import std.collections.btree.{{BTreeMap}}

@unique
struct UniqueKey {{ id: i64 }}
impl PartialEq for UniqueKey {{
    @no_suspend
    pub fn eq(self, other: UniqueKey) -> bool {{ return self.id == other.id }}
}}
impl Eq for UniqueKey {{}}
impl PartialOrd for UniqueKey {{
    @no_suspend
    pub fn partial_cmp(self, other: UniqueKey) -> Option[Ordering] {{ return Some(self.cmp(other)) }}
}}
impl Ord for UniqueKey {{
    @no_suspend
    pub fn cmp(self, other: UniqueKey) -> Ordering {{ return self.id.cmp(other.id) }}
}}

fn main() -> void {{
    let mut m = BTreeMap[UniqueKey, i64].new()
    let _ = m.insert(UniqueKey {{ id: 1 }}, 10)
    let _dup = m.{proj}
}}
""",
            "E0210", "Copy",
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(run, cmd, path, expected) for cmd, path, expected in jobs]
        for fut in futures:
            fut.result()
