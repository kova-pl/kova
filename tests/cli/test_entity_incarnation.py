"""Native regression for EntityStore and SlotMap identity and retirement."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from tests.migrated_l3.compiler_sidecar import stage_distribution_compiler


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def run_native(tmp_path, source, opt, sdk=ROOT):
    main = tmp_path / "main.kova"
    main.write_text(source)
    exe = tmp_path / "program"
    env = dict(os.environ, KOVA_STD_DIR=str(sdk / "std"), KEEL_STD_DIR=str(sdk / "std"),
               KEEL_SOURCE_ROOT=str(sdk), KEEL_INSTALLED_ROOT=str(sdk),
               KEEL_RT_LIB=str(KOVA.with_name("libkeel_rt.a")), KEEL_GLOBAL_CACHE_DIR=str(tmp_path / "cache"), KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="0")
    compiler = KOVA if sdk == ROOT else stage_distribution_compiler(KOVA, sdk)
    build = subprocess.run([compiler, "build", main, "--backend=llvm", "--verify-llvm",
                            f"--opt={opt}", "-o", exe],
                           env=env, cwd=tmp_path, capture_output=True, text=True, timeout=180)
    assert build.returncode == 0, build.stdout + build.stderr
    result = subprocess.run([exe], cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert result.returncode == 42, result


@pytest.mark.parametrize("opt", [0, 2])
def test_identity_and_dense_repair(tmp_path, opt):
    run_native(tmp_path, """import std.collections.{SlotKey, SlotMap, TaggedSlotMap}
import std.collections.entity_store.{EntityStore, EntityId}
struct Tag {}
fn main() -> i64 {
    let mut first = EntityStore[i64].new()
    let stale = first.insert(80)
    first.drop()
    let mut next = EntityStore[i64].new()
    let live = next.insert(20)
    assert(stale.index == live.index && stale.generation == live.generation)
    assert(next.remove(stale).is_none())
    assert(next.validate_id(EntityId { store_id: live.store_id ^ 4294967296,
        index: live.index, generation: live.generation }).is_err())
    let other = next.insert(22)
    assert_eq(next.remove(live) ?? 0, 20)
    let reused = next.insert(20)
    assert(reused.index == live.index && reused.generation != live.generation)
    assert(next.get(live).is_none())
    assert(next.get_mut(live).is_none())
    assert_eq(next.remove(other) ?? 0, 22)
    assert_eq(next.remove(reused) ?? 0, 20)
    let mut slots = SlotMap[i64].new()
    let key = slots.insert(42)
    let foreign = SlotKey { instance: key.instance ^ 4294967296,
        index: key.index, generation: key.generation }
    assert(!key.eq(foreign) && !slots.contains(foreign))
    assert(!slots.contains(SlotKey { index: key.index, generation: key.generation }))
    assert(slots.remove(foreign).is_none())
    assert_eq(slots.remove(key) ?? 0, 42)
    let mut left = TaggedSlotMap[Tag, i64].new()
    let mut right = TaggedSlotMap[Tag, i64].new()
    let a = left.insert(20)
    let b = right.insert(22)
    assert(!a.eq(b))
    assert(left.remove(b).is_none() && right.remove(a).is_none())
    return (left.remove(a) ?? 0) + (right.remove(b) ?? 0)
}
""", opt)


@pytest.mark.parametrize("opt", [0, 2])
def test_generation_exhaustion(tmp_path, opt):
    # Exercise the real bump, clear and free list without billions of inserts.
    # Only the initial conditions change, in a private copy of the SDK.
    sdk = tmp_path / "sdk"
    for folder in ("std", "core", "runtime"):
        shutil.copytree(ROOT / folder, sdk / folder)
    slots = sdk / "std/collections/slotmap.kova"
    source = slots.read_text()
    seeds = {
        "self.generations.push(1)": "self.generations.push(4294967294)",
        "tag: unsafe { keel_resource_next_incarnation() }": "tag: 4294967297",
    }
    for before, after in seeds.items():
        assert source.count(before) == 1
        source = source.replace(before, after)
    slots.write_text(source)
    run_native(tmp_path, """import std.collections.{SlotMap}
import std.collections.entity_store.{EntityStore, EntityId}
fn main() -> i64 {
    let mut entries = EntityStore[i64].new()
    let first = entries.insert(1)
    assert(first.store_id == 4294967297 && first.generation == 4294967294)
    assert(entries.remove(EntityId { store_id: 1, index: first.index,
        generation: first.generation }).is_none())
    assert_eq(entries.remove(first) ?? 0, 1)
    let last = entries.insert(2)
    assert(last.index == first.index && last.generation == 4294967295)
    assert_eq(entries.remove(last) ?? 0, 2)
    let fresh = entries.insert(42)
    assert(fresh.index != last.index && fresh.generation != 0)
    assert(entries.remove(last).is_none() && entries.remove(first).is_none())
    let mut slots = SlotMap[i64].new()
    let old = slots.insert(1)
    slots.clear()
    let max = slots.insert(2)
    assert(old.index == max.index && max.generation == 4294967295)
    slots.clear()
    slots.clear()
    let now = slots.insert(3)
    assert(now.index != max.index && !slots.contains(max) && !slots.contains(old))
    return entries.remove(fresh) ?? 0
}
""", opt, sdk)
