"""Standalone CLI regressions for the 6 UI nightly compiler bugs (Bugs 1-6)
and the 4 additional compiler bugs fixed alongside them.

Covers:
1. Bug 1: Importing both `std.mem.{ObjectPool}` and `std.http.{HttpClientConn}`
   without `PoolErr` alias shadowing (`[E0201] unknown enum variant ... on enum PoolError`).
2. Bug 2: Cross-package struct field default initializers (non-zero enum variant
   and string literal defaults, across cold and warm `.exports` hydration).
3. Bug 3: Cross-package named enum payload construction and matching (including
   non-positional field order and warm `.exports` hydration).
4. Bug 4a & Bug 5: Cross-package generic enum match payload type substitution and
   CBPIR lowering (`[E0202]` / `cbpir: FIELD base is not a struct`).
5. Bug 4b: Cross-package private `@unique` generic `Drop` execution at scope exit
   (observable drop counter + reentry guard across scopes).
6. Bug 6: Shared `KOVA_CACHE_DIR` library `kova build` followed by
   `kova test src/lib.kova` without `undefined symbol: _main`.
7. Struct update (`..spread`) preserving omitted fields (including non-zero enum
   and nested struct fields) instead of zeroing or applying defaults.
8. Escaping closure environment (closure returned from function / stored in
   struct, invoked after outer frame returns and stack is clobbered).
9. Cross-package generic `HIR_EFLAG_DYN_SYNC` + `HIR_EXPR_FN_REF` `$env` param +
   `Some(closure)` expected type preservation.
10. Cross-package `pub` return-type callback suspend-ABI symmetry (library
    returning a struct with a `fn(f32) -> f32` field consumed by `main`).
11. R1 Finding #1: `..spread` on structs with `@unique` (`Vec[i64]` and `Drop`
    fields) runs cleanly without leak/UAF, and `..spread` on structs with
    custom `impl Drop` is rejected by `kova check`.
12. R1 Finding #2: Generic struct update `Envelope { item: ..., ..env_base }`
    with explicit field before `..spread` infers `T` / contextual types and
    rejects wrong field types (`Envelope { item: 123, ..point_env }`).
13. R1 Finding #3: Cross-package struct field defaults (`Availability.Unsupported`)
    remain isolated from caller local (`let Availability = 99`) and imported
    (`import pkg_b.{Availability}`) shadowing across cold and warm builds.
14. Uninstantiated generic + coroutine + concrete sync callback ABI symmetry:
    an uninstantiated generic template calling `fn(T) -> bool` in a module with
    `CBPIR_MOD_HAS_CORO != 0` must not force concrete sync `fn(String) -> bool`
    callbacks into `$sl_sync_thunk` wrappers while callers invoke them with sync ABI.
15. R5 P0 closure escape soundness:
    - User-defined `fork` and `join[T]` returning capturing closures must keep
      heap-allocated closure environments after outer-frame return and stack clobbering.
    - `std.par.map_reduce` with a capturing closure as `identity` (arg 5) must
      keep a heap-allocated closure environment after outer-frame return and stack clobbering.
"""

import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova")).resolve()


def _clean_env(cache_dir: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("KOVA_")}
    env.update(
        KOVA_CACHE_DIR=str(cache_dir),
        KOVA_SOURCE_ROOT=str(ROOT),
        KOVA_INSTALLED_ROOT=str(ROOT),
        KOVA_STD_DIR=str(ROOT / "std"),
        KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
    )
    env.update(extra)
    return env


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if os.name == "nt" else stem


class UiNightlyRegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="kova-ui-nightly-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.cache = self.root / "cache"
        self.cache.mkdir()

    def _run(
        self,
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
            timeout=timeout,
        )

    def _write_two_pkg_project(
        self,
        name: str,
        pkg_a_src: str,
        main_src: str,
    ) -> Path:
        proj = self.root / name
        (proj / "src" / "pkg_a").mkdir(parents=True)
        (proj / "mod.kova").write_text(
            f'Mod {{\n    name: "{name}",\n    version: "0.1.0",\n    paths: ["src", "mod.kova"],\n}}\n',
            encoding="utf-8",
        )
        (proj / "src" / "pkg_a" / "pkg_a.kova").write_text(pkg_a_src, encoding="utf-8")
        (proj / "src" / "main.kova").write_text(main_src, encoding="utf-8")
        return proj

    def _build_and_run(
        self,
        target: Path,
        out_bin: Path,
        *,
        cwd: Path,
        env: dict[str, str],
        expected_exit: int = 0,
    ) -> tuple[subprocess.CompletedProcess[str], subprocess.CompletedProcess[str]]:
        build = self._run(
            [str(KOVA), "build", str(target), "-o", str(out_bin)],
            cwd=cwd,
            env=env,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertTrue(out_bin.exists(), f"missing built binary {out_bin}")
        run = self._run([str(out_bin)], cwd=cwd, env=env, timeout=30)
        self.assertEqual(run.returncode, expected_exit, run.stdout + run.stderr)
        return build, run

    def test_bug1_std_mem_object_pool_and_std_http_client_conn_no_pool_err_shadowing(self):
        src = self.root / "bug1_pool_err.kova"
        src.write_text(
            "package bug1_pool_err\n"
            "\n"
            "import std.mem.{ObjectPool}\n"
            "import std.http.{HttpClientConn}\n"
            "\n"
            "fn keep_http(move _c: Option[HttpClientConn]) -> i64 {\n"
            "    return 0\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let mut pool = ObjectPool[i64].new()\n"
            "    let h = pool.insert(42)\n"
            "    let _ = keep_http(None)\n"
            "    if let Some(slot) = pool.get(h) {\n"
            "        return slot[0]\n"
            "    }\n"
            "    return 1\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        check = self._run([str(KOVA), "check", str(src)], cwd=self.root, env=env)
        combined = check.stdout + check.stderr
        self.assertEqual(check.returncode, 0, combined)
        self.assertNotIn("E0201", combined)
        self.assertNotIn("unknown enum variant", combined)

        out_bin = self.root / _exe_name("bug1_app")
        build, _ = self._build_and_run(src, out_bin, cwd=self.root, env=env, expected_exit=42)
        self.assertNotIn("E0201", build.stdout + build.stderr)

    def test_bug2_cross_package_struct_default_non_zero_enum_and_string(self):
        pkg_a = (
            "package bug2.pkg_a\n"
            "\n"
            "import std.derive\n"
            "\n"
            "@derive(PartialEq)\n"
            "pub enum Availability {\n"
            "    Available,\n"
            "    Unsupported,\n"
            "}\n"
            "\n"
            "pub struct HostReport {\n"
            "    pub present: Availability = Availability.Unsupported,\n"
            '    pub label: String = "ok",\n'
            "}\n"
        )
        main_src = (
            "package bug2.app\n"
            "\n"
            "import pkg_a.{Availability, HostReport}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let report = HostReport {}\n"
            "    assert(report.present == Availability.Unsupported)\n"
            "    assert(report.present != Availability.Available)\n"
            '    assert(report.label == "ok")\n'
            "    return 0\n"
            "}\n"
        )
        proj = self._write_two_pkg_project("bug2_defaults", pkg_a, main_src)
        env = _clean_env(self.cache)
        out_bin = proj / _exe_name("app")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

        # Warm-cache rebuild: pkg_a hydrates from cached `.exports` sidecar.
        (proj / "src" / "main.kova").write_text(main_src + "// warm rebuild\n", encoding="utf-8")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

    def test_bug3_cross_package_named_enum_payload(self):
        pkg_a = (
            "package bug3.pkg_a\n"
            "\n"
            "pub enum BindingSource {\n"
            "    Selected { selector: i64, key: i64 },\n"
            "}\n"
        )
        main_src = (
            "package bug3.app\n"
            "\n"
            "import pkg_a.{BindingSource}\n"
            "\n"
            "fn decode_source(src: BindingSource) -> i64 {\n"
            "    return match src {\n"
            "        .Selected { selector: sel, key } => sel * 100 + key,\n"
            "    }\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let a = BindingSource.Selected { selector: 7, key: 42 }\n"
            "    let b = BindingSource.Selected { key: 42, selector: 7 }\n"
            "    assert(decode_source(a) == 742)\n"
            "    assert(decode_source(b) == 742)\n"
            "    return 0\n"
            "}\n"
        )
        proj = self._write_two_pkg_project("bug3_named_enum", pkg_a, main_src)
        env = _clean_env(self.cache)
        out_bin = proj / _exe_name("app")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

        # Warm-cache rebuild: verify `is_struct_payload` + field names survive sidecar hydration.
        (proj / "src" / "main.kova").write_text(main_src + "// warm rebuild\n", encoding="utf-8")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

    def test_bug4a_and_bug5_cross_package_generic_enum_match_and_cbpir_lowering(self):
        pkg_a = (
            "package bug4a5.pkg_a\n"
            "\n"
            "import std.collections.{Vec}\n"
            "\n"
            "pub struct DeltaEnvelope[D] {\n"
            "    pub delta: D,\n"
            "}\n"
            "\n"
            "pub enum PullFrame[S, D] {\n"
            "    Unchanged(i64, S),\n"
            "    Incremental(i64, S, Vec[DeltaEnvelope[D]], i64),\n"
            "}\n"
        )
        main_src = (
            "package bug4a5.app\n"
            "\n"
            "import std.collections.{Vec}\n"
            "import pkg_a.{DeltaEnvelope, PullFrame}\n"
            "\n"
            "struct Snap {\n"
            "    pub tag: i64,\n"
            "    pub value: i64,\n"
            "}\n"
            "\n"
            "struct Delta {\n"
            "    pub step: i64,\n"
            "}\n"
            "\n"
            "fn inspect_frame(frame: PullFrame[Snap, Delta]) -> i64 {\n"
            "    let mut out: i64 = 0\n"
            "    match frame {\n"
            "        .Unchanged(_, s) => {\n"
            "            out = s.value\n"
            "        },\n"
            "        .Incremental(ep, s, deltas, total_b) => {\n"
            "            let n = deltas.len()\n"
            "            let d0 = if n > 0 { deltas.index_get(0).delta.step } else { 0 }\n"
            "            out = ep + s.value + n * 10 + d0 + total_b\n"
            "        },\n"
            "    }\n"
            "    return out\n"
            "}\n"
            "\n"
            "fn extract_via_closure(frame: PullFrame[Snap, Delta]) -> i64 {\n"
            "    let reader = |pull: PullFrame[Snap, Delta]| -> i64 {\n"
            "        return match pull {\n"
            "            .Unchanged(_, s) => s.value,\n"
            "            .Incremental(_, s, _, _) => s.value,\n"
            "        }\n"
            "    }\n"
            "    return reader(frame)\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let f1 = PullFrame[Snap, Delta].Unchanged(1, Snap { tag: 9, value: 42 })\n"
            "    assert(inspect_frame(f1) == 42)\n"
            "    assert(extract_via_closure(f1) == 42)\n"
            "\n"
            "    let mut env_vec = Vec[DeltaEnvelope[Delta]].new()\n"
            "    env_vec.push(DeltaEnvelope[Delta] { delta: Delta { step: 5 } })\n"
            "    env_vec.push(DeltaEnvelope[Delta] { delta: Delta { step: 8 } })\n"
            "    let f2 = PullFrame[Snap, Delta].Incremental(3, Snap { tag: 1, value: 10 }, move env_vec, 4)\n"
            "    assert(inspect_frame(f2) == 42)\n"
            "    assert(extract_via_closure(f2) == 10)\n"
            "    return 0\n"
            "}\n"
        )
        proj = self._write_two_pkg_project("bug4a5_generic_enum", pkg_a, main_src)
        env = _clean_env(self.cache)
        out_bin = proj / _exe_name("app")
        build, _ = self._build_and_run(proj, out_bin, cwd=self.root, env=env)
        combined = build.stdout + build.stderr
        self.assertNotIn("E0202", combined)
        self.assertNotIn("FIELD base is not a struct", combined)

        # Warm-cache rebuild: verify cached generic enum metadata stays intact.
        (proj / "src" / "main.kova").write_text(main_src + "// warm rebuild\n", encoding="utf-8")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

    def test_bug4b_cross_package_private_generic_unique_drop(self):
        pkg_a = (
            "package bug4b.pkg_a\n"
            "\n"
            "import std.mem.{UnsafeCell}\n"
            "\n"
            "@unique\n"
            "struct QueueLease[T] {\n"
            "    busy: UnsafeCell[bool],\n"
            "    drops: UnsafeCell[i64],\n"
            "    slot: UnsafeCell[T],\n"
            "}\n"
            "\n"
            "impl[T] Drop for QueueLease[T] {\n"
            "    fn drop(move self) -> void {\n"
            "        self.busy.set(false)\n"
            "        self.drops.set(self.drops.get() + 1)\n"
            "    }\n"
            "}\n"
            "\n"
            "pub struct Queue[T] {\n"
            "    busy: UnsafeCell[bool],\n"
            "    drops: UnsafeCell[i64],\n"
            "    slot: UnsafeCell[T],\n"
            "}\n"
            "\n"
            "impl[T] Queue[T] {\n"
            "    pub fn create(initial: T) -> Queue[T] {\n"
            "        return Queue[T] {\n"
            "            busy: UnsafeCell[bool].new(false),\n"
            "            drops: UnsafeCell[i64].new(0),\n"
            "            slot: UnsafeCell[T].new(initial),\n"
            "        }\n"
            "    }\n"
            "\n"
            "    fn borrow(self) -> QueueLease[T] {\n"
            '        assert_msg(!self.busy.get(), "queue reentry")\n'
            "        self.busy.set(true)\n"
            "        return QueueLease[T] {\n"
            "            busy: self.busy,\n"
            "            drops: self.drops,\n"
            "            slot: self.slot,\n"
            "        }\n"
            "    }\n"
            "\n"
            "    pub fn update(self, value: T) -> void {\n"
            "        let lease = self.borrow()\n"
            "        lease.slot.set(value)\n"
            "    }\n"
            "\n"
            "    pub fn current(self) -> T {\n"
            "        let lease = self.borrow()\n"
            "        return lease.slot.get()\n"
            "    }\n"
            "\n"
            "    pub fn drop_count(self) -> i64 {\n"
            "        return self.drops.get()\n"
            "    }\n"
            "\n"
            "    pub fn is_busy(self) -> bool {\n"
            "        return self.busy.get()\n"
            "    }\n"
            "}\n"
        )
        main_src = (
            "package bug4b.app\n"
            "\n"
            "import pkg_a.{Queue}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let q = Queue[i64].create(10)\n"
            "    assert(!q.is_busy())\n"
            "    assert(q.drop_count() == 0)\n"
            "    {\n"
            "        q.update(21)\n"
            "    }\n"
            "    assert(!q.is_busy())\n"
            "    assert(q.drop_count() == 1)\n"
            "    {\n"
            "        q.update(42)\n"
            "    }\n"
            "    assert(!q.is_busy())\n"
            "    assert(q.drop_count() == 2)\n"
            "    let v = q.current()\n"
            "    assert(v == 42)\n"
            "    assert(!q.is_busy())\n"
            "    assert(q.drop_count() == 3)\n"
            "    return 0\n"
            "}\n"
        )
        proj = self._write_two_pkg_project("bug4b_generic_drop", pkg_a, main_src)
        env = _clean_env(self.cache)
        out_bin = proj / _exe_name("app")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

        # Warm-cache rebuild: verify private Drop impl survives `.exports` sidecar hydration.
        (proj / "src" / "main.kova").write_text(main_src + "// warm rebuild\n", encoding="utf-8")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

    def test_bug6_shared_cache_lib_build_then_kova_test_no_undefined_main(self):
        proj = self.root / "bug6_lib"
        (proj / "src").mkdir(parents=True)
        (proj / "mod.kova").write_text(
            'Mod {\n'
            '    name: "bug6_lib",\n'
            '    version: "0.1.0",\n'
            '    paths: ["mod.kova", "src/lib.kova"],\n'
            '}\n',
            encoding="utf-8",
        )
        (proj / "src" / "lib.kova").write_text(
            "package bug6_lib\n"
            "\n"
            "pub fn answer() -> i64 {\n"
            "    return 42\n"
            "}\n"
            "\n"
            '@test("bug6 library test runs after library build in shared cache")\n'
            "fn test_bug6_answer() -> void {\n"
            "    assert(answer() == 42)\n"
            "}\n",
            encoding="utf-8",
        )

        env = _clean_env(self.cache)

        # 1. Populate the shared cache with a non-test library build.
        lib_build = self._run([str(KOVA), "build", "src/lib.kova", "--emit-obj", "-o", str(proj / "bug6.o")], cwd=proj, env=env)
        self.assertEqual(lib_build.returncode, 0, lib_build.stdout + lib_build.stderr)

        obj = (proj / "bug6.o").read_bytes()
        self.assertTrue(obj)
        if os.name == "nt" and platform.machine().lower() in ("amd64", "x86_64"):
            # A single AMD64 COFF object or an archive of multiple objects.
            self.assertTrue(obj.startswith((b"\x64\x86", b"!<arch>\n")), obj[:8])

        # 2. Run `kova test src/lib.kova` against the exact same shared cache.
        first_test = self._run([str(KOVA), "test", "src/lib.kova"], cwd=proj, env=env)
        first_out = first_test.stdout + first_test.stderr
        self.assertEqual(first_test.returncode, 0, first_out)
        self.assertNotIn("undefined symbol: _main", first_out)
        self.assertIn("[PASS] test_bug6_answer", first_out)

        # 3. Repeat `kova test src/lib.kova` to confirm warm test-cache hydration succeeds.
        second_test = self._run([str(KOVA), "test", "src/lib.kova"], cwd=proj, env=env)
        second_out = second_test.stdout + second_test.stderr
        self.assertEqual(second_test.returncode, 0, second_out)
        self.assertNotIn("undefined symbol: _main", second_out)
        self.assertIn("[PASS] test_bug6_answer", second_out)

    def test_struct_update_spread_preserves_omitted_fields(self):
        src = self.root / "reg_struct_spread.kova"
        src.write_text(
            "package reg_struct_spread\n"
            "\n"
            "import std.derive\n"
            "import std.mem.{UnsafeCell}\n"
            "\n"
            "@derive(PartialEq)\n"
            "enum Mode {\n"
            "    Off,\n"
            "    Standby,\n"
            "    Active,\n"
            "}\n"
            "\n"
            "struct Point {\n"
            "    pub x: i64,\n"
            "    pub y: i64,\n"
            "}\n"
            "\n"
            "struct Config {\n"
            "    pub count: i64 = 99,\n"
            "    pub mode: Mode = Mode.Standby,\n"
            "    pub origin: Point,\n"
            '    pub label: String = "default",\n'
            "}\n"
            "\n"
            "struct Envelope[T] {\n"
            "    pub tag: i64 = 1,\n"
            "    pub mode: Mode = Mode.Off,\n"
            "    pub item: T,\n"
            "}\n"
            "\n"
            "fn make_base(calls: UnsafeCell[i64]) -> Config {\n"
            "    calls.set(calls.get() + 1)\n"
            "    return Config {\n"
            "        count: 7,\n"
            "        mode: Mode.Active,\n"
            "        origin: Point { x: 11, y: 22 },\n"
            '        label: "custom",\n'
            "    }\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let calls = UnsafeCell[i64].new(0)\n"
            "    let updated = Config {\n"
            "        count: 42,\n"
            "        ..make_base(calls)\n"
            "    }\n"
            "    assert(calls.get() == 1)\n"
            "    assert(updated.count == 42)\n"
            "    assert(updated.mode == Mode.Active)\n"
            "    assert(updated.mode != Mode.Off)\n"
            "    assert(updated.mode != Mode.Standby)\n"
            "    assert(updated.origin.x == 11)\n"
            "    assert(updated.origin.y == 22)\n"
            '    assert(updated.label == "custom")\n'
            "\n"
            "    let env_base = Envelope[Point] {\n"
            "        tag: 3,\n"
            "        mode: Mode.Active,\n"
            "        item: Point { x: 5, y: 9 },\n"
            "    }\n"
            "    let env_upd = Envelope {\n"
            "        tag: 10,\n"
            "        ..env_base\n"
            "    }\n"
            "    assert(env_upd.tag == 10)\n"
            "    assert(env_upd.mode == Mode.Active)\n"
            "    assert(env_upd.item.x == 5)\n"
            "    assert(env_upd.item.y == 9)\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_struct_spread")
        self._build_and_run(src, out_bin, cwd=self.root, env=env)

    def test_escaping_closure_environment_survives_outer_frame_return(self):
        src = self.root / "reg_escaping_closure.kova"
        src.write_text(
            "package reg_escaping_closure\n"
            "\n"
            "import std.mem.{UnsafeCell}\n"
            "\n"
            "struct CallbackBox {\n"
            "    pub tag: i64,\n"
            "    pub apply: @no_suspend fn(i64) -> i64,\n"
            "}\n"
            "\n"
            "fn make_affine(scale: i64, bias: i64) -> fn(i64) -> i64 {\n"
            "    return move |x: i64| -> i64 { return x * scale + bias }\n"
            "}\n"
            "\n"
            "fn make_box(tag: i64, factor: i64, offset: i64, log: UnsafeCell[i64]) -> CallbackBox {\n"
            "    let cb = move |x: i64| -> i64 {\n"
            "        let v = x * factor + offset + tag\n"
            "        log.set(log.get() + v)\n"
            "        return v\n"
            "    }\n"
            "    return CallbackBox { tag: tag, apply: cb }\n"
            "}\n"
            "\n"
            "fn clobber_stack(depth: i64, seed: i64) -> i64 {\n"
            "    let mut buf: [32]i64 = [seed; 32]\n"
            "    let mut acc: i64 = 0\n"
            "    let mut i: i64 = 0\n"
            "    while i < 32 {\n"
            "        buf[i] = seed + i * 17\n"
            "        acc += buf[i]\n"
            "        i += 1\n"
            "    }\n"
            "    if depth > 0 {\n"
            "        return acc + clobber_stack(depth - 1, seed + 13)\n"
            "    }\n"
            "    return acc\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let log = UnsafeCell[i64].new(0)\n"
            "    let affine = make_affine(7, 5)\n"
            "    let boxed = make_box(3, 10, 4, log)\n"
            "    let junk = clobber_stack(8, 12345)\n"
            "    assert(junk != 0)\n"
            "    assert(affine(6) == 47)\n"
            "    assert(boxed.tag == 3)\n"
            "    let g = boxed.apply\n"
            "    assert(g(8) == 87)\n"
            "    assert(g(2) == 27)\n"
            "    assert(log.get() == 114)\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_escaping_closure")
        self._build_and_run(src, out_bin, cwd=self.root, env=env)

    def test_cross_package_generic_dyn_sync_fn_ref_env_and_some_closure(self):
        pkg_a = (
            "package reg_xpkg_cb.pkg_a\n"
            "\n"
            "pub fn run_pipeline[T](initial: T, step: fn(T) -> T, on_done: Option[fn(T) -> T]) -> T {\n"
            "    let mid = step(initial)\n"
            "    if let Some(cb) = on_done {\n"
            "        return cb(mid)\n"
            "    }\n"
            "    return mid\n"
            "}\n"
            "\n"
            "pub fn call_unary[A, R](arg: A, f: fn(A) -> R) -> R {\n"
            "    return f(arg)\n"
            "}\n"
        )
        main_src = (
            "package reg_xpkg_cb.app\n"
            "\n"
            "import std.mem.{UnsafeCell}\n"
            "import pkg_a.{run_pipeline, call_unary}\n"
            "\n"
            "struct Pair {\n"
            "    pub a: i64,\n"
            "    pub b: i64,\n"
            "}\n"
            "\n"
            "fn susp_step(p: Pair) -> Pair {\n"
            "    let delta = select { tick_ns(0) => 10 }\n"
            "    return Pair { a: p.a + delta, b: p.b + 20 }\n"
            "}\n"
            "\n"
            "fn susp_read_ptr(ptr: *const i64) -> i64 {\n"
            "    let extra = select { tick_ns(0) => 5 }\n"
            "    let v = unsafe { *ptr }\n"
            "    return v + extra\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let seen = UnsafeCell[i64].new(0)\n"
            "    let bias: i64 = 1\n"
            "    let res = run_pipeline[Pair](\n"
            "        Pair { a: 3, b: 4 },\n"
            "        susp_step,\n"
            "        Some(|p: Pair| -> Pair {\n"
            "            seen.set(p.a * 100 + p.b)\n"
            "            return Pair { a: p.a + bias, b: p.b + 2 }\n"
            "        }),\n"
            "    )\n"
            "    assert(seen.get() == 1324)\n"
            "    assert(res.a == 14)\n"
            "    assert(res.b == 26)\n"
            "\n"
            "    let res_none = run_pipeline[Pair](Pair { a: 1, b: 2 }, susp_step, None)\n"
            "    assert(res_none.a == 11)\n"
            "    assert(res_none.b == 22)\n"
            "\n"
            "    let target: i64 = 37\n"
            "    let ptr: *const i64 = &target\n"
            "    let got = call_unary[*const i64, i64](ptr, susp_read_ptr)\n"
            "    assert(got == 42)\n"
            "    return 0\n"
            "}\n"
        )
        proj = self._write_two_pkg_project("reg_xpkg_cb", pkg_a, main_src)
        env = _clean_env(self.cache)
        out_bin = proj / _exe_name("app")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

        # Warm-cache rebuild: verify cached generic metadata preserves suspend-ABI re-evaluation.
        (proj / "src" / "main.kova").write_text(main_src + "// warm rebuild\n", encoding="utf-8")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

    def test_cross_package_pub_return_type_callback_suspend_abi_symmetry(self):
        pkg_a = (
            "package reg_ret_cb.pkg_a\n"
            "\n"
            "fn scale_f32(v: f32) -> f32 {\n"
            "    return v * 2.0 + 1.0\n"
            "}\n"
            "\n"
            "pub struct Curve {\n"
            "    pub transform: fn(f32) -> f32,\n"
            "    pub offset: f32,\n"
            "}\n"
            "\n"
            "pub struct Anim[T] {\n"
            "    pub to_f32: fn(T) -> f32,\n"
            "    pub scale: f32,\n"
            "}\n"
            "\n"
            "impl[T] Anim[T] {\n"
            "    pub fn eval(self, v: T) -> f32 {\n"
            "        let f = self.to_f32\n"
            "        return f(v) * self.scale\n"
            "    }\n"
            "}\n"
            "\n"
            "pub fn make_curve(offset: f32) -> Curve {\n"
            "    return Curve { transform: scale_f32, offset: offset }\n"
            "}\n"
            "\n"
            "pub fn eval_default_curve(v: f32) -> f32 {\n"
            "    let c = make_curve(4.0)\n"
            "    let f = c.transform\n"
            "    return f(v) + c.offset\n"
            "}\n"
            "\n"
            "pub fn make_anim(scale: f32) -> Anim[f32] {\n"
            "    return Anim[f32] { to_f32: scale_f32, scale: scale }\n"
            "}\n"
        )
        main_src = (
            "package reg_ret_cb.app\n"
            "\n"
            "import pkg_a.{Anim, Curve, eval_default_curve, make_anim, make_curve}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let a = make_anim(2.0)\n"
            "    assert(a.eval(16.0) == 66.0)\n"
            "    let af = a.to_f32\n"
            "    assert(af(5.0) == 11.0)\n"
            "\n"
            "    assert(eval_default_curve(16.0) == 37.0)\n"
            "    let c = make_curve(4.0)\n"
            "    let tf = c.transform\n"
            "    assert(tf(16.0) + c.offset == 37.0)\n"
            "    return 0\n"
            "}\n"
        )
        proj = self._write_two_pkg_project("reg_ret_cb", pkg_a, main_src)
        env = _clean_env(self.cache)
        out_bin = proj / _exe_name("app")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

        # Warm-cache rebuild: verify producer/consumer suspend-ABI symmetry survives cache hydration.
        (proj / "src" / "main.kova").write_text(main_src + "// warm rebuild\n", encoding="utf-8")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

    def test_struct_update_spread_unique_fields_and_drop_rejection(self):
        unique_src = self.root / "reg_spread_unique_fields.kova"
        unique_src.write_text(
            "package reg_spread_unique_fields\n"
            "\n"
            "import std.collections.{Vec}\n"
            "import std.mem.{UnsafeCell}\n"
            "\n"
            "struct VecBundle {\n"
            "    pub overridden: Vec[i64],\n"
            "    pub kept_a: Vec[i64],\n"
            "    pub kept_b: Vec[i64],\n"
            "    pub tag: i64,\n"
            "}\n"
            "\n"
            "@unique\n"
            "struct TrackedToken {\n"
            "    pub drops: UnsafeCell[i64],\n"
            "}\n"
            "\n"
            "impl Drop for TrackedToken {\n"
            "    fn drop(move self) -> void {\n"
            "        self.drops.set(self.drops.get() + 1)\n"
            "    }\n"
            "}\n"
            "\n"
            "struct TrackedBundle {\n"
            "    pub first: TrackedToken,\n"
            "    pub second: TrackedToken,\n"
            "    pub third: TrackedToken,\n"
            "    pub tag: i64,\n"
            "}\n"
            "\n"
            "fn make_vec_bundle(seed: i64) -> VecBundle {\n"
            "    let mut overridden = Vec[i64].new()\n"
            "    overridden.push(seed + 1)\n"
            "    overridden.push(seed + 2)\n"
            "    let mut kept_a = Vec[i64].new()\n"
            "    kept_a.push(seed + 10)\n"
            "    kept_a.push(seed + 11)\n"
            "    let mut kept_b = Vec[i64].new()\n"
            "    kept_b.push(seed + 20)\n"
            "    kept_b.push(seed + 21)\n"
            "    return VecBundle {\n"
            "        overridden: overridden,\n"
            "        kept_a: kept_a,\n"
            "        kept_b: kept_b,\n"
            "        tag: seed,\n"
            "    }\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    {\n"
            "        let base = make_vec_bundle(10)\n"
            "        let mut replacement = Vec[i64].new()\n"
            "        replacement.push(70)\n"
            "        replacement.push(80)\n"
            "        replacement.push(90)\n"
            "        let mut upd = VecBundle {\n"
            "            overridden: replacement,\n"
            "            tag: 42,\n"
            "            ..base\n"
            "        }\n"
            "        upd.kept_a.push(99)\n"
            "        upd.kept_b.push(100)\n"
            "        assert(upd.tag == 42)\n"
            "        assert(upd.overridden.len() == 3)\n"
            "        assert(upd.overridden.index_get(0) == 70)\n"
            "        assert(upd.overridden.index_get(2) == 90)\n"
            "        assert(upd.kept_a.len() == 3)\n"
            "        assert(upd.kept_a.index_get(0) == 20)\n"
            "        assert(upd.kept_a.index_get(2) == 99)\n"
            "        assert(upd.kept_b.len() == 3)\n"
            "        assert(upd.kept_b.index_get(0) == 30)\n"
            "        assert(upd.kept_b.index_get(2) == 100)\n"
            "    }\n"
            "\n"
            "    {\n"
            "        let mut replacement2 = Vec[i64].new()\n"
            "        replacement2.push(55)\n"
            "        let upd2 = VecBundle {\n"
            "            overridden: replacement2,\n"
            "            ..make_vec_bundle(100)\n"
            "        }\n"
            "        assert(upd2.tag == 100)\n"
            "        assert(upd2.overridden.len() == 1)\n"
            "        assert(upd2.overridden.index_get(0) == 55)\n"
            "        assert(upd2.kept_a.index_get(0) == 110)\n"
            "        assert(upd2.kept_b.index_get(0) == 120)\n"
            "    }\n"
            "\n"
            "    let d1 = UnsafeCell[i64].new(0)\n"
            "    let d2 = UnsafeCell[i64].new(0)\n"
            "    let d3 = UnsafeCell[i64].new(0)\n"
            "    {\n"
            "        let base = TrackedBundle {\n"
            "            first: TrackedToken { drops: d1 },\n"
            "            second: TrackedToken { drops: d2 },\n"
            "            third: TrackedToken { drops: d3 },\n"
            "            tag: 1,\n"
            "        }\n"
            "        let upd = TrackedBundle {\n"
            "            first: TrackedToken { drops: d1 },\n"
            "            tag: 2,\n"
            "            ..base\n"
            "        }\n"
            "        assert(d1.get() == 1)\n"
            "        assert(d2.get() == 0)\n"
            "        assert(d3.get() == 0)\n"
            "        assert(upd.tag == 2)\n"
            "    }\n"
            "    assert(d1.get() == 2)\n"
            "    assert(d2.get() == 1)\n"
            "    assert(d3.get() == 1)\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_spread_unique_fields")
        self._build_and_run(unique_src, out_bin, cwd=self.root, env=env)

        drop_reject_src = self.root / "reg_spread_drop_reject.kova"
        drop_reject_src.write_text(
            "package reg_spread_drop_reject\n"
            "\n"
            "@unique\n"
            "struct DropHandle {\n"
            "    pub tag: i64,\n"
            "    pub raw: i64,\n"
            "}\n"
            "\n"
            "impl Drop for DropHandle {\n"
            "    fn drop(move self) -> void {\n"
            "        let _ = self.raw\n"
            "    }\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let base = DropHandle { tag: 1, raw: 42 }\n"
            "    let updated = DropHandle {\n"
            "        tag: 2,\n"
            "        ..base\n"
            "    }\n"
            "    return updated.tag\n"
            "}\n",
            encoding="utf-8",
        )
        check = self._run([str(KOVA), "check", str(drop_reject_src)], cwd=self.root, env=env)
        combined = check.stdout + check.stderr
        self.assertNotEqual(check.returncode, 0, f"expected Drop struct spread to be rejected:\n{combined}")
        self.assertIn("E02", combined)
        self.assertIn("drop", combined.lower())

    def test_struct_update_spread_generic_explicit_field_before_spread(self):
        ok_src = self.root / "reg_spread_generic_infer.kova"
        ok_src.write_text(
            "package reg_spread_generic_infer\n"
            "\n"
            "import std.derive\n"
            "\n"
            "@derive(PartialEq)\n"
            "enum Mode {\n"
            "    Off,\n"
            "    Standby,\n"
            "    Active,\n"
            "}\n"
            "\n"
            "struct Point {\n"
            "    pub x: i64,\n"
            "    pub y: i64,\n"
            "}\n"
            "\n"
            "struct Envelope[T] {\n"
            "    pub tag: i64 = 1,\n"
            "    pub mode: Mode = Mode.Off,\n"
            "    pub item: T,\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let point_env = Envelope[Point] {\n"
            "        tag: 3,\n"
            "        mode: Mode.Active,\n"
            "        item: Point { x: 5, y: 9 },\n"
            "    }\n"
            "    let upd_point = Envelope {\n"
            "        item: Point { x: 40, y: 2 },\n"
            "        ..point_env\n"
            "    }\n"
            "    assert(upd_point.tag == 3)\n"
            "    assert(upd_point.mode == Mode.Active)\n"
            "    assert(upd_point.item.x == 40)\n"
            "    assert(upd_point.item.y == 2)\n"
            "\n"
            "    let mode_env = Envelope[Mode] {\n"
            "        tag: 7,\n"
            "        mode: Mode.Standby,\n"
            "        item: Mode.Off,\n"
            "    }\n"
            "    let upd_mode = Envelope {\n"
            "        item: .Active,\n"
            "        ..mode_env\n"
            "    }\n"
            "    assert(upd_mode.tag == 7)\n"
            "    assert(upd_mode.mode == Mode.Standby)\n"
            "    assert(upd_mode.item == Mode.Active)\n"
            "\n"
            "    let byte_env = Envelope[u8] {\n"
            "        tag: 9,\n"
            "        mode: Mode.Active,\n"
            "        item: 1,\n"
            "    }\n"
            "    let upd_byte = Envelope {\n"
            "        item: 42,\n"
            "        ..byte_env\n"
            "    }\n"
            "    assert(upd_byte.tag == 9)\n"
            "    assert(upd_byte.mode == Mode.Active)\n"
            "    assert(upd_byte.item == 42)\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_spread_generic_infer")
        self._build_and_run(ok_src, out_bin, cwd=self.root, env=env)

        bad_src = self.root / "reg_spread_generic_wrong_type.kova"
        bad_src.write_text(
            "package reg_spread_generic_wrong_type\n"
            "\n"
            "struct Point {\n"
            "    pub x: i64,\n"
            "    pub y: i64,\n"
            "}\n"
            "\n"
            "struct Envelope[T] {\n"
            "    pub tag: i64 = 1,\n"
            "    pub item: T,\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let point_env = Envelope[Point] {\n"
            "        tag: 3,\n"
            "        item: Point { x: 5, y: 9 },\n"
            "    }\n"
            "    let bad = Envelope {\n"
            "        item: 123,\n"
            "        ..point_env\n"
            "    }\n"
            "    return bad.tag\n"
            "}\n",
            encoding="utf-8",
        )
        check = self._run([str(KOVA), "check", str(bad_src)], cwd=self.root, env=env)
        combined = check.stdout + check.stderr
        self.assertNotEqual(check.returncode, 0, f"expected mismatched generic spread field to fail:\n{combined}")
        self.assertIn("E0202", combined)

    def test_bug2_cross_package_struct_default_caller_shadowing(self):
        pkg_a = (
            "package bug2_shadow.pkg_a\n"
            "\n"
            "import std.derive\n"
            "\n"
            "@derive(PartialEq)\n"
            "pub enum Availability {\n"
            "    Available,\n"
            "    Unsupported,\n"
            "}\n"
            "\n"
            "pub struct HostReport {\n"
            "    pub present: Availability = Availability.Unsupported,\n"
            '    pub label: String = "ok",\n'
            "}\n"
            "\n"
            "pub fn is_unsupported(report: HostReport) -> bool {\n"
            "    return report.present == Availability.Unsupported\n"
            "}\n"
            "\n"
            "pub fn is_available(report: HostReport) -> bool {\n"
            "    return report.present == Availability.Available\n"
            "}\n"
        )
        pkg_b = (
            "package bug2_shadow.pkg_b\n"
            "\n"
            "pub enum Availability {\n"
            "    Online,\n"
            "    Offline,\n"
            "}\n"
        )
        main_src = (
            "package bug2_shadow.app\n"
            "\n"
            "import pkg_a.{HostReport, is_available, is_unsupported}\n"
            "import pkg_b.{Availability as OtherAvailability}\n"
            "\n"
            "fn check_imported_shadow() -> i64 {\n"
            "    let other = OtherAvailability.Online\n"
            "    assert(match other { OtherAvailability.Online => true, _ => false })\n"
            "    let report = HostReport {}\n"
            "    assert(is_unsupported(report))\n"
            "    assert(!is_available(report))\n"
            '    assert(report.label == "ok")\n'
            "    return 0\n"
            "}\n"
            "\n"
            "fn check_local_and_imported_shadow() -> i64 {\n"
            "    let Availability = 99\n"
            "    assert(Availability == 99)\n"
            "    let report = HostReport {}\n"
            "    assert(is_unsupported(report))\n"
            "    assert(!is_available(report))\n"
            '    assert(report.label == "ok")\n'
            "    return 0\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    assert(check_imported_shadow() == 0)\n"
            "    assert(check_local_and_imported_shadow() == 0)\n"
            "    return 0\n"
            "}\n"
        )
        proj = self.root / "bug2_default_shadow_import"
        (proj / "src" / "pkg_a").mkdir(parents=True)
        (proj / "src" / "pkg_b").mkdir(parents=True)
        (proj / "mod.kova").write_text(
            'Mod {\n    name: "bug2_default_shadow_import",\n    version: "0.1.0",\n    paths: ["src", "mod.kova"],\n}\n',
            encoding="utf-8",
        )
        (proj / "src" / "pkg_a" / "pkg_a.kova").write_text(pkg_a, encoding="utf-8")
        (proj / "src" / "pkg_b" / "pkg_b.kova").write_text(pkg_b, encoding="utf-8")
        (proj / "src" / "main.kova").write_text(main_src, encoding="utf-8")

        env = _clean_env(self.cache)
        out_bin = proj / _exe_name("app")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

        # Warm-cache rebuild: verify isolated default resolution survives `.exports` hydration.
        (proj / "src" / "main.kova").write_text(main_src + "// warm rebuild\n", encoding="utf-8")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

        # Local-only shadowing (caller imports pkg_a.Availability, then shadows it with a local).
        local_only_main = (
            "package bug2_shadow_local.app\n"
            "\n"
            "import pkg_a.{Availability as HostAvailability, HostReport}\n"
            "\n"
            "fn build_under_local_shadow() -> HostReport {\n"
            "    let Availability = 99\n"
            "    assert(Availability == 99)\n"
            "    return HostReport {}\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let report = build_under_local_shadow()\n"
            "    assert(match report.present { HostAvailability.Unsupported => true, _ => false })\n"
            "    assert(match report.present { HostAvailability.Available => false, _ => true })\n"
            '    assert(report.label == "ok")\n'
            "    return 0\n"
            "}\n"
        )
        local_proj = self._write_two_pkg_project("bug2_default_shadow_local", pkg_a, local_only_main)
        local_bin = local_proj / _exe_name("app")
        self._build_and_run(local_proj, local_bin, cwd=self.root, env=env)
        (local_proj / "src" / "main.kova").write_text(local_only_main + "// warm rebuild\n", encoding="utf-8")
        self._build_and_run(local_proj, local_bin, cwd=self.root, env=env)

    def test_uninstantiated_generic_coro_sync_callback_no_thunk_mismatch(self):
        src = self.root / "reg_uninst_generic_coro_sync_cb.kova"
        src.write_text(
            "package reg_uninst_generic_coro_sync_cb\n"
            "\n"
            "pub fn generic_pred[T](x: T, pred: fn(T) -> bool) -> bool {\n"
            "    return pred(x)\n"
            "}\n"
            "\n"
            "fn susp_tick() -> i64 {\n"
            "    return select { tick_ns(0) => 1 }\n"
            "}\n"
            "\n"
            "fn my_err(s: String) -> bool {\n"
            "    return s.len() > 0\n"
            "}\n"
            "\n"
            "fn my_empty(s: String) -> bool {\n"
            "    return s.len() == 0\n"
            "}\n"
            "\n"
            "fn call_err(f: fn(String) -> bool) -> bool {\n"
            '    return f("ok")\n'
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    assert(call_err(my_err))\n"
            "    assert(!call_err(my_empty))\n"
            "    assert(susp_tick() == 1)\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_uninst_generic_coro_sync_cb")
        self._build_and_run(src, out_bin, cwd=self.root, env=env)

        nested_src = self.root / "reg_uninst_generic_nested_closure_coro_sync_cb.kova"
        nested_src.write_text(
            "package reg_uninst_generic_nested_closure_coro_sync_cb\n"
            "\n"
            "pub fn generic_pred_nested[T](x: T, pred: fn(T) -> bool) -> bool {\n"
            "    let run = |v: T| -> bool {\n"
            "        return pred(v)\n"
            "    }\n"
            "    return run(x)\n"
            "}\n"
            "\n"
            "fn susp_tick() -> i64 {\n"
            "    return select { tick_ns(0) => 1 }\n"
            "}\n"
            "\n"
            "fn my_err(s: String) -> bool {\n"
            "    return s.len() > 0\n"
            "}\n"
            "\n"
            "fn call_err(f: fn(String) -> bool) -> bool {\n"
            '    return f("ok")\n'
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    assert(call_err(my_err))\n"
            "    assert(susp_tick() == 1)\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        nested_bin = self.root / _exe_name("reg_uninst_generic_nested_closure_coro_sync_cb")
        self._build_and_run(nested_src, nested_bin, cwd=self.root, env=env)

    def test_user_defined_fork_join_capturing_closure_escapes(self):
        src = self.root / "reg_r5_user_fork_join_escape.kova"
        src.write_text(
            "package reg_r5_user_fork_join_escape\n"
            "\n"
            "fn fork(cb: fn() -> i64) -> fn() -> i64 {\n"
            "    return cb\n"
            "}\n"
            "\n"
            "fn join[T](a: T, b: T) -> (T, T) {\n"
            "    return (a, b)\n"
            "}\n"
            "\n"
            "fn make_forked(x: i64, y: i64) -> fn() -> i64 {\n"
            "    return fork(move || { x + y })\n"
            "}\n"
            "\n"
            "fn make_joined(x: i64, y: i64) -> (fn() -> i64, fn() -> i64) {\n"
            "    return join[fn() -> i64](move || { x + 1 }, move || { y + 2 })\n"
            "}\n"
            "\n"
            "fn clobber_stack(depth: i64, seed: i64) -> i64 {\n"
            "    let mut buf: [32]i64 = [seed; 32]\n"
            "    let mut acc: i64 = 0\n"
            "    let mut i: i64 = 0\n"
            "    while i < 32 {\n"
            "        buf[i] = seed + i * 17\n"
            "        acc += buf[i]\n"
            "        i += 1\n"
            "    }\n"
            "    if depth > 0 {\n"
            "        return acc + clobber_stack(depth - 1, seed + 13)\n"
            "    }\n"
            "    return acc\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let f = make_forked(100, 23)\n"
            "    let (j1, j2) = make_joined(100, 200)\n"
            "    let junk = clobber_stack(8, 12345)\n"
            "    assert(junk != 0)\n"
            "    assert(f() == 123)\n"
            "    assert(j1() == 101)\n"
            "    assert(j2() == 202)\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_r5_user_fork_join_escape")
        self._build_and_run(src, out_bin, cwd=self.root, env=env)

    def test_std_par_map_reduce_identity_capturing_closure_escapes(self):
        src = self.root / "reg_r5_par_map_reduce_identity_escape.kova"
        src.write_text(
            "package reg_r5_par_map_reduce_identity_escape\n"
            "\n"
            "import std.par\n"
            "\n"
            "@no_suspend\n"
            "fn zero_cb() -> i64 {\n"
            "    return 0\n"
            "}\n"
            "\n"
            "@no_suspend\n"
            "fn map_i(_i: i64) -> @no_suspend fn() -> i64 {\n"
            "    return zero_cb\n"
            "}\n"
            "\n"
            "@no_suspend\n"
            "fn red_f(a: @no_suspend fn() -> i64, _b: @no_suspend fn() -> i64) -> @no_suspend fn() -> i64 {\n"
            "    return a\n"
            "}\n"
            "\n"
            "fn make_identity(x: i64, y: i64) -> @no_suspend fn() -> i64 {\n"
            "    return par.map_reduce[@no_suspend fn() -> i64](5, 0, 1, map_i, red_f, move || { x + y })\n"
            "}\n"
            "\n"
            "fn clobber_stack(depth: i64, seed: i64) -> i64 {\n"
            "    let mut buf: [32]i64 = [seed; 32]\n"
            "    let mut acc: i64 = 0\n"
            "    let mut i: i64 = 0\n"
            "    while i < 32 {\n"
            "        buf[i] = seed + i * 17\n"
            "        acc += buf[i]\n"
            "        i += 1\n"
            "    }\n"
            "    if depth > 0 {\n"
            "        return acc + clobber_stack(depth - 1, seed + 13)\n"
            "    }\n"
            "    return acc\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let id_cb = make_identity(100, 23)\n"
            "    let junk = clobber_stack(8, 12345)\n"
            "    assert(junk != 0)\n"
            "    assert(id_cb() == 123)\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_r5_par_map_reduce_identity_escape")
        self._build_and_run(src, out_bin, cwd=self.root, env=env)

    def test_emit_analysis_check_build_closures_filter_and_targets(self):
        src = self.root / "reg_emit_analysis.kova"
        src.write_text(
            "package reg.analysis\n"
            "\n"
            "@annotation(targets: [.fn, .struct])\n"
            "struct mark { label: String = \"\" }\n"
            "\n"
            "@mark(label: \"cfg\")\n"
            "struct Config {\n"
            "    width: i32 = -1,\n"
            "    text: String = \"雪\\n\",\n"
            "}\n"
            "\n"
            "@mark(label: \"entry\")\n"
            "fn build_cfg(seed: i64, cb: fn() -> i64) -> i64 {\n"
            "    let c0 = || -> i64 { return 7 }\n"
            "    let c1 = || -> i64 { return seed + 1 }\n"
            "    let cfg = Config {}\n"
            "    return c0() + c1() + cb() + (cfg.width as i64)\n"
            "}\n"
            "\n"
            "fn open[T](item: T) {\n"
            "    let mut i = 0\n"
            "    while i < 1 { i += 1 }\n"
            "}\n"
            "\n"
            "fn main() {}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        chk_out = self.root / "chk_analysis.json"
        chk = self._run(
            [str(KOVA), "check", str(src), f"--emit-analysis={chk_out}", "--analysis-filter=mark"],
            cwd=self.root,
            env=env,
        )
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertTrue(chk_out.is_file(), "check --emit-analysis must write file")
        doc = json.loads(chk_out.read_text(encoding="utf-8"))
        self.assertTrue(doc["schema"].endswith(".analysis.v1"), doc["schema"])
        self.assertIn(doc["pointer_bytes"], (4, 8))

        cfg = next(s for s in doc["structs"] if s["qualified_name"] == "reg.analysis.Config")
        self.assertIsNone(cfg["align"])
        fields = {f["name"]: f for f in cfg["fields"]}
        self.assertEqual(fields["width"]["default_value"], ["int", "-1"])
        self.assertEqual(fields["text"]["default_bytes_hex"], "e99baa0a")

        fn_entry = next(f for f in doc["functions"] if f["qualified_name"] == "reg.analysis.build_cfg")
        self.assertTrue(fn_entry["effects"]["may_suspend"])
        indirect_calls = [c for c in fn_entry["calls"] if c["dispatch"] == "indirect"]
        self.assertTrue(any(c["may_suspend"] and c["callee"] is None for c in indirect_calls), indirect_calls)
        kir_str = json.dumps(fn_entry["kir_body"])
        self.assertIn('"CLOSURE"', kir_str)
        self.assertIn('["int", "-1"]', kir_str)
        closure_syms = [s for s in doc["symbols"] if s["link_name"].startswith("$closure.")]
        self.assertGreaterEqual(len(closure_syms), 2, closure_syms)

        # Build parity
        bin_out = self.root / _exe_name("reg_emit_analysis_bin")
        bld_out = self.root / "bld_analysis.json"
        bld = self._run(
            [str(KOVA), "build", str(src), f"--emit-analysis={bld_out}", "--analysis-filter=mark", "-o", str(bin_out)],
            cwd=self.root,
            env=env,
        )
        self.assertEqual(bld.returncode, 0, bld.stdout + bld.stderr)
        self.assertEqual(bld_out.read_bytes(), chk_out.read_bytes())

        # Unfiltered includes generic function with kir_body=None, and wasm32 uses 4-byte pointers
        wasm_out = self.root / "wasm_analysis.json"
        wres = self._run(
            [str(KOVA), "check", str(src), f"--emit-analysis={wasm_out}", "--target=wasm32-unknown-unknown"],
            cwd=self.root,
            env=env,
        )
        self.assertEqual(wres.returncode, 0, wres.stdout + wres.stderr)
        wdoc = json.loads(wasm_out.read_text(encoding="utf-8"))
        self.assertEqual(wdoc["pointer_bytes"], 4)
        open_fn = next(f for f in wdoc["functions"] if f["qualified_name"] == "reg.analysis.open")
        self.assertTrue(open_fn["is_generic"])
        self.assertIsNone(open_fn["kir_body"])
        self.assertTrue(open_fn["effects"]["has_while"])

        # Unsupported target must fail with rc=2 and write no file
        bad_out = self.root / "bad_target.json"
        bad = self._run(
            [str(KOVA), "check", str(src), f"--emit-analysis={bad_out}", "--target=i386-unknown-linux-gnu"],
            cwd=self.root,
            env=env,
        )
        self.assertEqual(bad.returncode, 2, bad.stdout + bad.stderr)
        self.assertFalse(bad_out.exists())

    def test_pure_callable_effect_enforcement_e0729(self):
        pkg_a = (
            "package pure_pkg.pkg_a\n"
            "\n"
            "pub type Validator = @pure @no_alloc @no_suspend fn(i64) -> bool\n"
            "\n"
            "pub fn register(v: Option[Validator]) -> bool {\n"
            "    return match v { Some(f) => f(42), None => false }\n"
            "}\n"
        )
        bad_main = (
            "package pure_pkg.app\n"
            "\n"
            "import pkg_a.{register}\n"
            "\n"
            "@io\n"
            "fn impure(x: i64) -> bool {\n"
            "    println(\"impure\")\n"
            "    return x > 0\n"
            "}\n"
            "\n"
            "fn takes_pure(f: @pure fn(i64) -> bool) -> bool { return f(1) }\n"
            "\n"
            "fn main() {\n"
            "    let _ = register(Some(impure))\n"
            "    let _ = takes_pure(impure)\n"
            "}\n"
        )
        proj = self._write_two_pkg_project("pure_effect_e0729", pkg_a, bad_main)
        env = _clean_env(self.cache)
        chk = self._run([str(KOVA), "check", str(proj / "src" / "main.kova")], cwd=self.root, env=env)
        combined = chk.stdout + chk.stderr
        self.assertNotEqual(chk.returncode, 0, combined)
        self.assertIn("E0729", combined)

        # Positive case: @pure @no_alloc @no_suspend passes cleanly
        good_main = (
            "package pure_pkg.app\n"
            "\n"
            "import pkg_a.{register}\n"
            "\n"
            "@pure\n"
            "@no_alloc\n"
            "@no_suspend\n"
            "fn pure_ok(x: i64) -> bool { return x == 42 }\n"
            "\n"
            "fn main() -> i64 {\n"
            "    assert(register(Some(pure_ok)))\n"
            "    return 0\n"
            "}\n"
        )
        (proj / "src" / "main.kova").write_text(good_main, encoding="utf-8")
        out_bin = proj / _exe_name("pure_ok_app")
        self._build_and_run(proj, out_bin, cwd=self.root, env=env)

    def test_custom_annotation_targets_e0801_and_bare_view_e0920(self):
        pkg_a = (
            "package ann_pkg.pkg_a\n"
            "\n"
            "@annotation(targets: [.fn])\n"
            "pub struct view {}\n"
            "\n"
            "@annotation(targets: [.struct])\n"
            "pub struct state {}\n"
        )
        bad_main = (
            "package ann_pkg.app\n"
            "\n"
            "import pkg_a.{view, state}\n"
            "\n"
            "@view\n"
            "enum BadEnum { A }\n"
            "\n"
            "@state\n"
            "fn bad_fn() {}\n"
        )
        proj = self._write_two_pkg_project("ann_targets_e0801", pkg_a, bad_main)
        env = _clean_env(self.cache)
        chk = self._run([str(KOVA), "check", str(proj / "src" / "main.kova")], cwd=self.root, env=env)
        combined = chk.stdout + chk.stderr
        self.assertNotEqual(chk.returncode, 0, combined)
        self.assertGreaterEqual(combined.count("E0801"), 2, combined)

        legacy_src = self.root / "legacy_bare_view.kova"
        legacy_src.write_text("@view\nfn old_view() {}\n", encoding="utf-8")
        leg = self._run([str(KOVA), "check", str(legacy_src)], cwd=self.root, env=env)
        self.assertNotEqual(leg.returncode, 0, leg.stdout + leg.stderr)
        self.assertIn("E0920", leg.stdout + leg.stderr)

    def test_bytes_try_with_capacity_ambient_arena_oom_and_evacuate(self):
        src = self.root / "reg_bytes_ambient_arena.kova"
        src.write_text(
            "package reg_bytes_ambient_arena\n"
            "\n"
            "import std.bytes.{Bytes, BytesErr}\n"
            "import std.mem.{ArenaMgr, ByteSize}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    // Outside with (mem: ...): heap-backed\n"
            "    let heap_b = Bytes.try_with_capacity(64) catch { return 1 }\n"
            "    assert(!heap_b.is_arena_backed())\n"
            "    heap_b.drop()\n"
            "\n"
            "    // S1: Bytes.try_with_capacity stays heap-backed inside with (mem: ...);\n"
            "    // explicit Bytes.new_in(tight) binds to the 16 KiB ArenaMgr and enforces OOM + evacuate.\n"
            "    let tight = ArenaMgr.new(ByteSize.b(16384))\n"
            "    let survived = with (mem: tight) {\n"
            "        let ambient_heap = Bytes.try_with_capacity(64) catch { return 1 }\n"
            "        assert_msg(!ambient_heap.is_arena_backed(), \"Bytes.try_with_capacity must stay heap-backed (S1)\")\n"
            "        ambient_heap.drop()\n"
            "\n"
            "        let mut oversized = Bytes.new_in(tight)\n"
            "        let oom_init = match oversized.try_reserve(32768) {\n"
            "            Ok(_) => false,\n"
            "            Err(e) => match e { BytesErr.OutOfMemory => true, _ => false },\n"
            "        }\n"
            "        oversized.drop()\n"
            "        assert_msg(oom_init, \"oversized arena-backed Bytes.try_reserve must OOM in 16KiB arena\")\n"
            "\n"
            "        let mut small = Bytes.new_in(tight)\n"
            "        small.try_reserve(128) catch { return 2 }\n"
            "        assert_msg(small.is_arena_backed(), \"Bytes.new_in(tight) must be arena-backed\")\n"
            "        small.append_str(\"hello-arena\") catch { return 3 }\n"
            "        let oom_grow = match small.try_reserve(32768) {\n"
            "            Ok(_) => false,\n"
            "            Err(e) => match e { BytesErr.OutOfMemory => true, _ => false },\n"
            "        }\n"
            "        assert_msg(oom_grow, \"arena-backed Bytes growth past budget must OOM\")\n"
            "        let detached = small.evacuate() catch { return 4 }\n"
            "        assert(!detached.is_arena_backed())\n"
            "        small.drop()\n"
            "        detached\n"
            "    }\n"
            "    tight.destroy()\n"
            "    let text = survived.to_str() catch { return 5 }\n"
            "    assert(text == \"hello-arena\")\n"
            "    survived.drop()\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_bytes_ambient_arena")
        self._build_and_run(src, out_bin, cwd=self.root, env=env)

    def test_option_large_struct_with_bool_niche_and_option_try_in_match_arm(self):
        src = self.root / "reg_niche_bool_and_opt_try_match.kova"
        src.write_text(
            "package reg_niche_bool_and_opt_try_match\n"
            "\n"
            "import std.derive\n"
            "\n"
            "@derive(PartialEq)\n"
            "enum Kind { Alpha, Beta, Gamma }\n"
            "\n"
            "struct LargeWithBoolFirst {\n"
            "    flag_a: bool,\n"
            "    flag_b: bool,\n"
            "    id: i64,\n"
            "    extra: i64,\n"
            "    kind: Kind,\n"
            "}\n"
            "\n"
            "struct PtrBeforeEnum {\n"
            "    p: *const u8,\n"
            "    kind: Kind,\n"
            "}\n"
            "\n"
            "fn make_none() -> Option[LargeWithBoolFirst] { return None }\n"
            "fn make_some(f: bool) -> Option[LargeWithBoolFirst] {\n"
            "    return Some(LargeWithBoolFirst { flag_a: f, flag_b: !f, id: 99, extra: 7, kind: Kind.Gamma })\n"
            "}\n"
            "fn make_ptr_some() -> Option[PtrBeforeEnum] {\n"
            "    return Some(PtrBeforeEnum { p: ptr.null[*const u8](), kind: Kind.Alpha })\n"
            "}\n"
            "fn make_ptr_none() -> Option[PtrBeforeEnum] { return None }\n"
            "\n"
            "fn find_val(x: i64) -> Option[i64] {\n"
            "    if x > 0 { return Some(x * 10) }\n"
            "    return None\n"
            "}\n"
            "\n"
            "fn try_in_match(a: i64, b: i64) -> Option[i64] {\n"
            "    let chosen = match find_val(a) {\n"
            "        Some(v) => v,\n"
            "        None => find_val(b)?,\n"
            "    }\n"
            "    return Some(chosen + 1)\n"
            "}\n"
            "\n"
            "fn main() -> i64 {\n"
            "    let none_v = make_none()\n"
            "    assert(none_v.is_none())\n"
            "    match none_v {\n"
            "        Some(_) => { return 1 },\n"
            "        None => {},\n"
            "    }\n"
            "    let some_v = make_some(true)\n"
            "    assert(some_v.is_some())\n"
            "    match some_v {\n"
            "        Some(v) => {\n"
            "            assert(v.id == 99 && v.flag_a && !v.flag_b && v.kind == Kind.Gamma)\n"
            "        },\n"
            "        None => { return 2 },\n"
            "    }\n"
            "    assert(make_ptr_some().is_some())\n"
            "    assert(make_ptr_none().is_none())\n"
            "    assert((try_in_match(3, 5) ?? -1) == 31)\n"
            "    assert((try_in_match(-1, 5) ?? -1) == 51)\n"
            "    assert(try_in_match(-1, -2).is_none())\n"
            "    return 0\n"
            "}\n",
            encoding="utf-8",
        )
        env = _clean_env(self.cache)
        out_bin = self.root / _exe_name("reg_niche_bool_and_opt_try_match")
        build = self._run(
            [str(KOVA), "build", str(src), "--verify-llvm", "-o", str(out_bin)],
            cwd=self.root,
            env=env,
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        run = self._run([str(out_bin)], cwd=self.root, env=env, timeout=30)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

        # Also verify direct backend agrees on PtrBeforeEnum niche layout on macOS AArch64 hosts
        # (direct-strict backend host lowering is supported on darwin arm64).
        if sys.platform == "darwin" and platform.machine().lower() in ("arm64", "aarch64"):
            direct_src = self.root / "reg_niche_ptr_direct.kova"
            direct_src.write_text(
                "package reg_niche_ptr_direct\n"
                "\n"
                "enum Kind { Alpha, Beta, Gamma }\n"
                "struct PtrBeforeEnum { p: *const u8, kind: Kind }\n"
                "fn make_ptr_some() -> Option[PtrBeforeEnum] {\n"
                "    return Some(PtrBeforeEnum { p: ptr.null[*const u8](), kind: Kind.Alpha })\n"
                "}\n"
                "fn make_ptr_none() -> Option[PtrBeforeEnum] { return None }\n"
                "fn main() -> i64 {\n"
                "    assert(make_ptr_some().is_some())\n"
                "    assert(make_ptr_none().is_none())\n"
                "    return 0\n"
                "}\n",
                encoding="utf-8",
            )
            direct_bin = self.root / _exe_name("reg_niche_ptr_direct")
            direct_build = self._run(
                [str(KOVA), "build", str(direct_src), "--backend=direct-strict", "-o", str(direct_bin)],
                cwd=self.root,
                env=env,
            )
            self.assertEqual(direct_build.returncode, 0, direct_build.stdout + direct_build.stderr)
            direct_run = self._run([str(direct_bin)], cwd=self.root, env=env, timeout=30)
            self.assertEqual(direct_run.returncode, 0, direct_run.stdout + direct_run.stderr)

        # Unresolved freeze(42) must not be intercepted as $prim.island_freeze.
        bad_freeze = self.root / "reg_bad_freeze.kova"
        bad_freeze.write_text("fn main() { let _ = freeze(42) }\n", encoding="utf-8")
        chk_freeze = self._run([str(KOVA), "check", str(bad_freeze)], cwd=self.root, env=env)
        self.assertNotEqual(chk_freeze.returncode, 0, chk_freeze.stdout + chk_freeze.stderr)


if __name__ == "__main__":
    unittest.main()
