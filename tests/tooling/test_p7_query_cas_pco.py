"""Track P7 regression & differential parity tests: C01, C02, C03, C04, M05, C08-lpt, F02."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
COMPILER = ROOT / "compiler"
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def extract_fn(source: str, name: str) -> str:
    start = source.index(f"fn {name}(")
    depth = 0
    in_body = False
    i = start
    while i < len(source):
        ch = source[i]
        if ch == "{":
            depth += 1
            in_body = True
        elif ch == "}":
            depth -= 1
            if in_body and depth == 0:
                return source[start : i + 1]
        i += 1
    raise ValueError(f"unterminated function {name}")


def build_multishard_source(pkg: str, count: int = 80, include_main: bool = True) -> str:
    lines = [f"package {pkg}", ""]
    lines.append("pub fn generic_helper[T](x: T) -> T { return x }")
    lines.append("pub fn unused_generic[T](x: T) -> T { return x }")
    lines.append("trait Step { fn step(self, x: i64) -> i64 }")
    lines.append("struct Adder { delta: i64 }")
    lines.append("impl Step for Adder { fn step(self, x: i64) -> i64 { return x + self.delta } }")
    for i in range(count):
        lines.append(
            f"pub fn work_{i}(x: i64) -> i64 {{\n"
            f"    let y = generic_helper[i64](x + {i})\n"
            f"    let mut acc = y\n"
            f"    let mut k = 0\n"
            f"    while k < 4 {{ acc = acc + (k * {(i % 7) + 1}); k += 1 }}\n"
            f"    return acc\n"
            f"}}"
        )
    if include_main:
        calls = " + ".join(f"work_{i}(1)" for i in range(count))
        lines.append(
            "fn run_dyn(s: dyn Step, x: i64) -> i64 { return s.step(x) }\n"
            "fn main() -> i64 {\n"
            "    let a = Adder { delta: 3 }\n"
            f"    let total = run_dyn(a, 0) + ({calls})\n"
            "    if total > 0 { return 0 }\n"
            "    return 1\n"
            "}"
        )
    return "\n".join(lines) + "\n"


def run_kova(args, cwd, env, timeout=180):
    return subprocess.run(
        [str(KOVA), *map(str, args)],
        cwd=str(cwd),
        env=env,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


class TrackP7StructureAndParity(unittest.TestCase):
    def test_c01_shared_analysis_structure(self):
        llvm_lower = (COMPILER / "llvm_lower_cgu.kova").read_text()
        cas = (COMPILER / "kova_query_build_cas.kova").read_text()
        fn = extract_fn(llvm_lower, "lil_cgu_lower_profiled_with_analysis")
        self.assertIn("lil_check_link_abi(", fn)
        self.assertIn("if use_analysis_addr != 0", fn)
        self.assertIn("build_cgu_analysis(", fn)
        emit_fn = extract_fn(cas, "qbuild_emit_one_shard_object_with_lifetime")
        self.assertIn("qbuild_pkg_lifetime_get_analysis(", emit_fn)
        self.assertIn("lil_cgu_lower_profiled_with_analysis(", emit_fn)
        # PGO replay reuses the same effective_analysis_addr
        self.assertEqual(emit_fn.count("lil_cgu_lower_profiled_with_analysis("), 2)
        self.assertEqual(emit_fn.count("effective_analysis_addr, expected"), 1)
        # R1 P0 #1: mutex handle MUST NOT live inside mutable QbuildPkgLifetime;
        # lock MUST run strictly before any ptr_load[QbuildPkgLifetime].
        lt_start = cas.index("struct QbuildPkgLifetime {")
        lt_struct = cas[lt_start : cas.index("\n}", lt_start)]
        self.assertNotIn("gate:", lt_struct)
        get_fn = extract_fn(cas, "qbuild_pkg_lifetime_get_analysis")
        self.assertLess(get_fn.index("keel_os_mutex_lock(gate)"), get_fn.index("ptr_load[QbuildPkgLifetime]"))
        rel_fn = extract_fn(cas, "qbuild_pkg_lifetime_release_one")
        self.assertLess(rel_fn.index("keel_os_mutex_lock(gate)"), rel_fn.index("ptr_load[QbuildPkgLifetime]"))
        # R1 P0 #2: null mutex from keel_os_mutex_create forces serial fallback.
        qbuild = (COMPILER / "kova_query_build.kova").read_text()
        pruned = extract_fn(qbuild, "qbuild_collect_pruned_objects")
        self.assertIn("let gate = keel_os_mutex_create()", pruned)
        self.assertIn("force_serial = true", pruned)
        self.assertIn("if force_serial { 1 }", extract_fn(qbuild, "qbuild_exec_shard_tasks_parallel"))

    def test_c02_indexed_digest_parity_structure(self):
        cgu = (COMPILER / "pir/cbpir_cgu.kova").read_text()
        self.assertIn("pub struct CbpirCguPkgIndex", cgu)
        self.assertIn("pub fn cbpir_cgu_pkg_index_build(", cgu)
        self.assertIn("pub fn cbpir_shard_body_digest_indexed(", cgu)
        # Epoch wraparound resets both epoch arrays
        next_ep = extract_fn(cgu, "cgu_next_epoch")
        self.assertIn("0xffffffff", next_ep)
        self.assertIn("idx.assigned_epoch.set(i, 0)", next_ep)
        self.assertIn("idx.reachable_epoch.set(i, 0)", next_ep)
        # TLS dtor roots interleave in ascending fn_id order; orphan stackless uses owner
        idx_fn = extract_fn(cgu, "cbpir_shard_body_digest_indexed")
        self.assertIn("idx.tls_dtor_owners", idx_fn)
        self.assertIn("idx.tls_dtor_targets", idx_fn)
        self.assertIn("idx.vtable_roots", idx_fn)
        self.assertIn("idx.sl_parent_ids", idx_fn)
        # Legacy path kept intact for differential reference
        self.assertIn("pub fn cbpir_shard_body_digest(", cgu)
        # Both query build paths use indexed digest
        qbuild = (COMPILER / "kova_query_build.kova").read_text()
        qcas = (COMPILER / "kova_query_build_cas.kova").read_text()
        self.assertIn("cbpir_shard_body_digest_indexed(", qbuild)
        self.assertIn("cbpir_shard_body_digest_indexed(", qcas)

    def test_c03_zero_copy_blake3_and_digest_propagation_structure(self):
        bsrc = (COMPILER / "storage/bytes.kova").read_text()
        method = extract_fn(bsrc, "blake3_hex")
        self.assertNotIn("ByteString", method)
        self.assertNotIn("domain_byte_string", method)
        self.assertIn("buffer_slice[u8](", method)
        self.assertIn("blake3(", method)

        dag = (COMPILER / "build_dag.kova").read_text()
        self.assertIn("bytes.blake3_hex()", extract_fn(dag, "build_blake3_bytes"))

        qbuild = (COMPILER / "kova_query_build.kova").read_text()
        self.assertIn("content.blake3_hex()", extract_fn(qbuild, "qbuild_link_content_digest"))
        emit = extract_fn(qbuild, "qbuild_emit_and_publish_task")
        self.assertIn("let dig = qbuild_link_content_digest(obj_bytes)", emit)
        self.assertIn("let st = qbuild_publish_obj_stamped_fast(cfg.cache_root, fs, rel, obj_bytes)", emit)
        self.assertNotIn("query_stat_file(full_obj)", emit)
        self.assertIn('let bound_dig = if st.exists && st.has_identity && st.inode != 0 { dig } else { "" }', emit)
        self.assertIn("content_digest: bound_dig", emit)
        self.assertNotIn("let _dig = build_cas_put", emit)

        qcas = (COMPILER / "kova_query_build_cas.kova").read_text()
        lower = extract_fn(qcas, "qbuild_lower_view_to_cas")
        self.assertIn("let dig = build_cas_put(cas, obj_bytes)", lower)
        self.assertIn("let st = qbuild_publish_cache_file_stamped(cfg.cache_root, cas.fs, rel, obj_bytes)", lower)
        self.assertNotIn("query_stat_file(full_obj)", lower)
        self.assertNotIn("let _dig = build_cas_put", lower)

        # R2 #3: pre-rename stamp capture stats the private unshared staging file
        # strictly before atomic rename into the shared cache path.
        pub_fn = extract_fn(qcas, "qbuild_publish_cache_file_stamped")
        self.assertIn("let st = query_stat_file(stage_full)", pub_fn)
        self.assertIn("st.inode != 0", pub_fn)
        self.assertLess(pub_fn.index("query_stat_file(stage_full)"), pub_fn.index("fs.rename_file(stage_rel, rel)"))

        link_fp = extract_fn(qbuild, "qbuild_link_fingerprint_reloc")
        self.assertIn("qbuild_object_digest_matches(", link_fp)
        # R2 #3: digest reuse is bound to (expected_path, device, inode, size, mtime_ns)
        # with inode != 0 and MUST NOT require ctime_ns (POSIX rename updates ctime_ns).
        match_fn = extract_fn(qbuild, "qbuild_object_digest_matches")
        for field in ("expected_path", "device", "inode", "size", "mtime_ns"):
            self.assertIn(field, match_fn)
        self.assertIn("entry.stamp.inode == 0", match_fn)
        self.assertIn("st.inode != 0", match_fn)
        self.assertNotIn("ctime_ns", match_fn)
        # Single-object native receipt checks actual bytes at check, keep-obj, and emit-obj install.
        self.assertIn("native receipt does not match produced object", qbuild)
        self.assertIn("native receipt does not match kept object", qbuild)
        self.assertIn("native receipt does not match installed object", qbuild)

    def test_c04_single_validation_and_lazy_frontend_release_structure(self):
        fmt = (COMPILER / "pir/cbpir_format.kova").read_text()
        self.assertIn("pub struct ValidatedCbpirView", fmt)
        qbuild = (COMPILER / "kova_query_build.kova").read_text()
        loader = extract_fn(qbuild, "qbuild_load_lazy_bpir")
        self.assertIn("cbpir_validate_view(bpir)", loader)
        self.assertNotIn("cbpir_validate_blob(", loader)
        self.assertIn("ValidatedCbpirView { view: view, owned_blob: true }", loader)
        # Callers do NOT re-validate lazy blobs
        pruned = extract_fn(qbuild, "qbuild_collect_pruned_objects")
        pkg_obj = extract_fn(qbuild, "qbuild_collect_pkg_objects")
        self.assertEqual(pruned.count("cbpir_validate_view("), 1)
        self.assertEqual(pkg_obj.count("cbpir_validate_view("), 1)
        # RTS preservation guard present
        self.assertIn("keep_frontend_for_rts", qbuild)
        self.assertIn("QbuildLazyBpirLocator", qbuild)

    def test_m05_early_blob_release_structure(self):
        qbuild = (COMPILER / "kova_query_build.kova").read_text()
        pruned = extract_fn(qbuild, "qbuild_collect_pruned_objects")
        self.assertIn("views.clear()", pruned)
        self.assertLess(pruned.index("views.clear()"), pruned.index("qbuild_exec_shard_tasks_parallel("))
        self.assertIn('qbuild_pkg_lifetime_release_at(pkg_lt_addr, "early")', pruned)
        worker = extract_fn(qbuild, "qbuild_run_shard_worker")
        self.assertIn("qbuild_pkg_lifetime_release_one(task.pkg_lifetime_addr, task.pkg_mutex)", worker)

    def test_c08_lpt_heapsort_structure(self):
        qbuild = (COMPILER / "kova_query_build.kova").read_text()
        sort_fn = extract_fn(qbuild, "qbuild_sort_shard_tasks_lpt")
        cmp_fn = extract_fn(qbuild, "qbuild_shard_task_before")
        self.assertIn("tasks.sort_by(qbuild_shard_task_before)", sort_fn)
        self.assertNotIn("while j >= 0", sort_fn)
        self.assertIn("a.weight > b.weight", cmp_fn)
        self.assertIn("a.out_slot < b.out_slot", cmp_fn)

    def test_f02_single_pass_pco_structure(self):
        h2c = (COMPILER / "pir/hir_to_cbpir.kova").read_text()
        plan_fn = extract_fn(h2c, "h2c_plan_entries")
        self.assertIn("ops_by_fid", plan_fn)
        self.assertIn("edges_by_fid", plan_fn)
        self.assertIn("escaped_fids", plan_fn)
        self.assertIn("pco_hir_fn_fingerprint_cached(", plan_fn)
        self.assertIn("escaping discharged entry", plan_fn)
        self.assertEqual(plan_fn.count("for body in hir.bodies"), 1)
        pco = (COMPILER / "pir/pco_verified_facts.kova").read_text()
        cached_fn = extract_fn(pco, "pco_hir_fn_fingerprint_cached")
        self.assertIn("cache.get(fn_id)", cached_fn)
        self.assertIn("pco_hir_fn_fingerprint(hir, contracts, fn_id)", cached_fn)


@unittest.skipUnless(KOVA.is_file(), "set KOVA_BIN to a built compiler")
class TrackP7EndToEnd(unittest.TestCase):
    def test_c01_single_analysis_across_llvm_shards_and_zero_on_hit_or_direct(self):
        with tempfile.TemporaryDirectory(prefix="kova-p7-c01-") as tmp:
            root = Path(tmp)
            proj = root / "app"
            src = proj / "src"
            src.mkdir(parents=True)
            (proj / "mod.kova").write_text('Mod { name: "app", paths: ["src"] }\n')
            (src / "main.kova").write_text(build_multishard_source("app", count=80))
            cache = root / "cache"
            exe = root / "app_bin"
            base_env = dict(
                os.environ,
                KOVA_CACHE_DIR=str(cache),
                KOVA_GLOBAL_CACHE_DIR=str(cache),
                KOVA_CGU_COUNT="4",
                KOVA_CGU_JOBS="2",
                KOVA_CGU_TIMINGS="1",
                KOVA_NOOP_FASTPATH="0",
                KOVA_NO_CACHE="0",
            )
            # 1) Cold multi-shard LLVM build: analysis built ONCE across all 4 miss shards
            env_llvm = dict(base_env, KOVA_DIRECT_BACKEND="off")
            r1 = run_kova(["build", proj, "-o", exe], root, env_llvm)
            self.assertEqual(r1.returncode, 0, r1.stderr[-3000:])
            builds = re.findall(r"\[c01-analysis\] pkg=\S*\.app build=1", r1.stderr)
            self.assertEqual(len(builds), 1, f"expected 1 shared analysis build, got {len(builds)}:\n{r1.stderr[-2000:]}")
            # Confirm multiple LLVM miss shards actually executed for `app`
            emits = re.findall(r"kova cgu emit pkg=\S*\.app backend=llvm", r1.stderr)
            self.assertGreaterEqual(len(emits), 2, f"expected >=2 LLVM shards for app:\n{r1.stderr[-2000:]}")
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)

            # 2) Warm 100% CAS hit rebuild: 0 analysis builds
            r2 = run_kova(["build", proj, "-o", exe], root, env_llvm)
            self.assertEqual(r2.returncode, 0, r2.stderr[-3000:])
            self.assertEqual(len(re.findall(r"\[c01-analysis\]", r2.stderr)), 0, r2.stderr[-2000:])

            # 3) Direct Native build on tiny program: 0 analysis builds
            dproj = root / "dapp"
            dsrc = dproj / "src"
            dsrc.mkdir(parents=True)
            (dproj / "mod.kova").write_text('Mod { name: "dapp", paths: ["src"] }\n')
            (dsrc / "main.kova").write_text("package dapp\nfn main() -> i64 { return 0 }\n")
            dexe = root / "dapp_bin"
            env_dir = dict(base_env, KOVA_CACHE_DIR=str(root / "dcache"), KOVA_GLOBAL_CACHE_DIR=str(root / "dcache"))
            r3 = run_kova(["build", dproj, "--backend=direct", "-o", dexe], root, env_dir)
            self.assertEqual(r3.returncode, 0, r3.stderr[-3000:])
            self.assertEqual(len(re.findall(r"\[c01-analysis\]", r3.stderr)), 0, r3.stderr[-2000:])
            self.assertEqual(subprocess.run([str(dexe)], timeout=15).returncode, 0)

    def test_c04_and_m05_mixed_eager_lazy_frontend_and_early_blob_release(self):
        with tempfile.TemporaryDirectory(prefix="kova-p7-c04-m05-") as tmp:
            root = Path(tmp)
            proj = root / "ws"
            src = proj / "src"
            (src / "dep_hit").mkdir(parents=True)
            (src / "dep_miss").mkdir(parents=True)
            (proj / "mod.kova").write_text('Mod { name: "ws", paths: ["src"] }\n')
            (src / "dep_hit/lib.kova").write_text(build_multishard_source("dep_hit", count=40, include_main=False))
            (src / "dep_miss/lib.kova").write_text(build_multishard_source("dep_miss", count=40, include_main=False))
            main_file = src / "main.kova"
            main_file.write_text(
                "package ws\nimport dep_hit\nimport dep_miss\n"
                "fn main() -> i64 {\n"
                "    let a = dep_hit.work_0(1) + dep_miss.work_0(1)\n"
                "    if a > 0 { return 0 }\n"
                "    return 1\n"
                "}\n"
            )
            cache = root / "cache"
            exe = root / "ws_bin"
            env = dict(
                os.environ,
                KOVA_CACHE_DIR=str(cache),
                KOVA_GLOBAL_CACHE_DIR=str(cache),
                KOVA_DIRECT_BACKEND="off",
                KOVA_CGU_COUNT="2",
                KOVA_CGU_JOBS="2",
                KOVA_CGU_TIMINGS="1",
                KOVA_NOOP_FASTPATH="0",
                KOVA_NO_CACHE="0",
            )
            r1 = run_kova(["build", proj, "-o", exe], root, env)
            self.assertEqual(r1.returncode, 0, r1.stderr[-3000:])
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)

            # Edit only dep_miss + main so dep_hit is lazy & 100% CAS hit,
            # while dep_miss is recomputed/missed.
            (src / "dep_miss/lib.kova").write_text(
                build_multishard_source("dep_miss", count=40, include_main=False)
                .replace("let mut k = 0", "let mut k = 0 // touch")
            )
            main_file.write_text(
                "package ws\nimport dep_hit\nimport dep_miss\n"
                "fn main() -> i64 {\n"
                "    let a = dep_hit.work_0(2) + dep_miss.work_0(2)\n"
                "    if a > 0 { return 0 }\n"
                "    return 1\n"
                "}\n"
            )
            r2 = run_kova(["build", proj, "-o", exe], root, env)
            self.assertEqual(r2.returncode, 0, r2.stderr[-3000:])
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)
            m = re.search(r"\[c04-lazy\] locators=(\d+) frontend_released=(\d+) rts_keep=(\d+)", r2.stderr)
            self.assertIsNotNone(m, r2.stderr[-2000:])
            self.assertEqual(int(m.group(2)), 1, f"expected frontend released on incremental build:\n{r2.stderr[-2000:]}")
            self.assertEqual(int(m.group(3)), 0)
            # Confirm dep_hit produced zero new LLVM analysis builds on incremental rebuild
            self.assertEqual(len(re.findall(r"\[c01-analysis\] pkg=\S*\.dep_hit ", r2.stderr)), 0, r2.stderr[-2000:])

    def test_c03_cas_corrupt_repair_and_zero_copy_digest(self):
        with tempfile.TemporaryDirectory(prefix="kova-p7-c03-") as tmp:
            root = Path(tmp)
            proj = root / "c03"
            src = proj / "src"
            src.mkdir(parents=True)
            (proj / "mod.kova").write_text('Mod { name: "c03", paths: ["src"] }\n')
            (src / "main.kova").write_text(
                "package c03\n"
                "fn add(a: i64, b: i64) -> i64 { return a + b }\n"
                "fn main() -> i64 { return if add(20, 22) == 42 { 0 } else { 1 } }\n"
            )
            cache = root / "cache"
            exe = root / "c03_bin"
            env = dict(
                os.environ,
                KOVA_CACHE_DIR=str(cache),
                KOVA_GLOBAL_CACHE_DIR=str(cache),
                KOVA_DIRECT_BACKEND="off",
                KOVA_NOOP_FASTPATH="0",
                KOVA_NO_CACHE="0",
            )
            r1 = run_kova(["build", proj, "-o", exe], root, env)
            self.assertEqual(r1.returncode, 0, r1.stderr[-3000:])
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)

            # Corrupt published object/CAS payloads on disk; rebuild under KOVA_VERIFY_CACHE=1 must repair cleanly.
            cas_files = [
                p for p in cache.rglob("*")
                if p.is_file() and ("/cas/" in str(p).replace("\\", "/") or ("/m22-obj/" in str(p).replace("\\", "/") and p.suffix == ".o"))
            ]
            self.assertGreater(len(cas_files), 0, f"expected CAS/object blobs under {cache}")
            for p in cas_files:
                p.chmod(0o644)
                p.write_bytes(b"corrupted-cas-payload")
            r2 = run_kova(["build", "--verify-cache", proj, "-o", exe], root, env)
            self.assertEqual(r2.returncode, 0, r2.stderr[-3000:])
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)

    def test_c08_heapsort_large_n_deterministic_order(self):
        # R1 C08: compile the exact `qbuild_shard_task_before` comparator extracted
        # directly from compiler/kova_query_build.kova with a 4096-item heapsort.
        qbuild = (COMPILER / "kova_query_build.kova").read_text()
        cmp_body = extract_fn(qbuild, "qbuild_shard_task_before")
        self.assertIn("a.weight != b.weight", cmp_body)
        self.assertIn("a.weight > b.weight", cmp_body)
        self.assertIn("a.out_slot < b.out_slot", cmp_body)
        real_cmp = cmp_body.replace("QbuildShardTask", "Task")
        with tempfile.TemporaryDirectory(prefix="kova-p7-c08-") as tmp:
            root = Path(tmp)
            proj = root / "sorttest"
            src = proj / "src"
            src.mkdir(parents=True)
            (proj / "mod.kova").write_text('Mod { name: "sorttest", paths: ["src"] }\n')
            (src / "main.kova").write_text(
                "package sorttest\n"
                "struct Task { weight: i64, out_slot: i64 }\n"
                + real_cmp + "\n"
                "fn sift_down(mut xs: [4096]Task, root: i64, end: i64) -> void {\n"
                "    let mut parent = root\n"
                "    while parent * 2 + 1 < end {\n"
                "        let mut child = parent * 2 + 1\n"
                "        let mut cv = xs[child]\n"
                "        let right = child + 1\n"
                "        if right < end {\n"
                "            let rv = xs[right]\n"
                "            if qbuild_shard_task_before(cv, rv) { child = right; cv = rv }\n"
                "        }\n"
                "        let pv = xs[parent]\n"
                "        if !qbuild_shard_task_before(pv, cv) { break }\n"
                "        xs[parent] = cv\n"
                "        xs[child] = pv\n"
                "        parent = child\n"
                "    }\n"
                "}\n"
                "fn main() -> i64 {\n"
                "    let n: i64 = 4096\n"
                "    let mut arr: [4096]Task = [Task { weight: 0, out_slot: 0 }; 4096]\n"
                "    let mut i: i64 = 0\n"
                "    while i < n {\n"
                "        arr[i] = Task { weight: i / 4, out_slot: (n - 1 - i) }\n"
                "        i += 1\n"
                "    }\n"
                "    let mut r = n / 2\n"
                "    while r > 0 { r -= 1; sift_down(mut arr, r, n) }\n"
                "    let mut e = n - 1\n"
                "    while e > 0 {\n"
                "        let a = arr[0]\n"
                "        let b = arr[e]\n"
                "        arr[0] = b\n"
                "        arr[e] = a\n"
                "        sift_down(mut arr, 0, e)\n"
                "        e -= 1\n"
                "    }\n"
                "    let mut k: i64 = 1\n"
                "    while k < n {\n"
                "        if !qbuild_shard_task_before(arr[k - 1], arr[k]) { return 1 }\n"
                "        k += 1\n"
                "    }\n"
                "    return 0\n"
                "}\n"
            )
            exe = root / "sorttest_bin"
            env = dict(os.environ, KOVA_CACHE_DIR=str(root / "cache"), KOVA_GLOBAL_CACHE_DIR=str(root / "cache"))
            r = run_kova(["build", proj, "-o", exe], root, env)
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)

    def test_c02_multishard_generics_vtables_and_cache_hit(self):
        with tempfile.TemporaryDirectory(prefix="kova-p7-c02-") as tmp:
            root = Path(tmp)
            proj = root / "c02"
            src = proj / "src"
            src.mkdir(parents=True)
            (proj / "mod.kova").write_text('Mod { name: "c02", paths: ["src"] }\n')
            (src / "main.kova").write_text(build_multishard_source("c02", count=96))
            cache = root / "cache"
            exe = root / "c02_bin"
            env = dict(
                os.environ,
                KOVA_CACHE_DIR=str(cache),
                KOVA_GLOBAL_CACHE_DIR=str(cache),
                KOVA_DIRECT_BACKEND="off",
                KOVA_CGU_COUNT="4",
                KOVA_CGU_JOBS="2",
                KOVA_CGU_TIMINGS="1",
                KOVA_NOOP_FASTPATH="0",
                KOVA_NO_CACHE="0",
            )
            r1 = run_kova(["build", proj, "-o", exe], root, env)
            self.assertEqual(r1.returncode, 0, r1.stderr[-3000:])
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)
            # Warm rebuild must hit 100% CAS (zero LLVM emits, zero analysis builds).
            r2 = run_kova(["build", proj, "-o", exe], root, env)
            self.assertEqual(r2.returncode, 0, r2.stderr[-3000:])
            self.assertEqual(len(re.findall(r"kova cgu emit ", r2.stderr)), 0, r2.stderr[-2000:])
            self.assertEqual(len(re.findall(r"\[c01-analysis\]", r2.stderr)), 0, r2.stderr[-2000:])

    def test_f02_pco_single_pass_parity_and_escape_rejection(self):
        with tempfile.TemporaryDirectory(prefix="kova-p7-f02-") as tmp:
            root = Path(tmp)
            proj = root / "pco_ok"
            src = proj / "src"
            src.mkdir(parents=True)
            (proj / "mod.kova").write_text('Mod { name: "pco_ok", paths: ["src"] }\n')
            (src / "main.kova").write_text(
                "package pco_ok\n"
                "@requires(a >= 0 && b >= 0)\n"
                "fn checked_add[T](a: i64, b: i64) -> i64 {\n"
                "    return a + b\n"
                "}\n"
                "fn caller_a(x: i64) -> i64 { return checked_add[i64](x, 1) + checked_add[i64](x, 2) }\n"
                "fn caller_b(x: i64) -> i64 { return checked_add[i64](x, 3) }\n"
                "fn main() -> i64 { return if caller_a(1) + caller_b(1) == 9 { 0 } else { 1 } }\n"
            )
            exe = root / "pco_ok_bin"
            env = dict(os.environ, KOVA_CACHE_DIR=str(root / "cache"), KOVA_GLOBAL_CACHE_DIR=str(root / "cache"))
            r = run_kova(["build", proj, "-o", exe], root, env)
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)

            # Verify F02 escaping fn-ref check & root-only fingerprint cache rules remain enforced.
            h2c = (COMPILER / "pir/hir_to_cbpir.kova").read_text()
            plan_fn = extract_fn(h2c, "h2c_plan_entries")
            self.assertIn("if ex.kind == HIR_EXPR_FN_REF", plan_fn)
            self.assertIn("let _ = escaped_fids.insert(target, true)", plan_fn)
            self.assertIn('if escaped_fids.contains(fid) { return Err("escaping discharged entry") }', plan_fn)
            self.assertIn("pco_hir_fn_fingerprint_cached(hir, hir.contracts, edge.caller_body_fn_id, fp_cache)", plan_fn)

    def test_c02_cbpir_blob_and_p1_stale_digest_guard(self):
        """Verify compiled CBPIR v1 blob parses cleanly with 4-shard deterministic CAS hit
        parity, and verify P1 stale-digest identity-check rejects replaced object files."""
        import struct
        with tempfile.TemporaryDirectory(prefix="kova-p7-c02-par-") as tmp:
            root = Path(tmp)
            proj = root / "par"
            src = proj / "src"
            src.mkdir(parents=True)
            (proj / "mod.kova").write_text('Mod { name: "par", paths: ["src"] }\n')
            (src / "main.kova").write_text(build_multishard_source("par", count=64))
            bpir = root / "par.bpir"
            exe = root / "par_bin"
            cache = root / "cache4"
            env4 = dict(
                os.environ,
                KOVA_CACHE_DIR=str(cache),
                KOVA_GLOBAL_CACHE_DIR=str(cache),
                KOVA_DIRECT_BACKEND="off",
                KOVA_CGU_COUNT="4",
                KOVA_CGU_JOBS="2",
                KOVA_CGU_TIMINGS="1",
                KOVA_NOOP_FASTPATH="0",
                KOVA_NO_CACHE="0",
            )
            r1 = run_kova(["build", proj, "--emit-cbpir", bpir, "-o", exe], root, env4)
            self.assertEqual(r1.returncode, 0, r1.stderr[-3000:])
            data = bpir.read_bytes()
            self.assertEqual(data[:4], b"CBPR")
            dirs = {}
            for i in range(14):
                off = 64 + i * 24
                kind, stride, s_off, count = struct.unpack_from("<IIQQ", data, off)
                dirs[i] = (kind, stride, s_off, count)
            # Section 6 is the function declaration table.
            self.assertGreaterEqual(dirs[6][3], 64)
            # Warm rebuild hits 100% CAS with zero LLVM emits or analysis builds.
            r2 = run_kova(["build", proj, "-o", exe], root, env4)
            self.assertEqual(r2.returncode, 0, r2.stderr[-3000:])
            self.assertEqual(len(re.findall(r"kova cgu emit ", r2.stderr)), 0, r2.stderr[-2000:])
            self.assertEqual(len(re.findall(r"\[c01-analysis\]", r2.stderr)), 0, r2.stderr[-2000:])
            # Replace cached .o file on disk (new inode/mtime/size); rebuild must detect
            # invalid/replaced object and re-emit cleanly rather than accepting stale digest.
            obj_files = [p for p in cache.rglob("*.o") if p.is_file()]
            self.assertGreater(len(obj_files), 0)
            obj_files[0].chmod(0o644)
            obj_files[0].write_bytes(b"")
            r3 = run_kova(["build", proj, "-o", exe], root, env4)
            self.assertEqual(r3.returncode, 0, r3.stderr[-3000:])
            self.assertGreaterEqual(len(re.findall(r"kova cgu emit ", r3.stderr)), 1, r3.stderr[-2000:])
            self.assertEqual(subprocess.run([str(exe)], timeout=15).returncode, 0)


if __name__ == "__main__":
    unittest.main()
