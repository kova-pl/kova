"""Direct stage1 regression probes. Set KOVA_BIN to the compiler under test."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


def golden(parts):
    framed = b"".join(str(len(p)).encode() + b":" + p + b"\n" for p in parts)
    return hashlib.sha256(framed).hexdigest()


class FrontendDaemonTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-p4-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.env = dict(os.environ, KEEL_SOURCE_ROOT=str(ROOT), KEEL_INSTALLED_ROOT=str(ROOT),
                        KOVA_STD_DIR=str(ROOT / "std"), KOVA_DAEMON="0", KEEL_NO_CACHE="1")

    def probe(self, source):
        src = self.root / "probe.kova"
        src.write_text(source, encoding="utf8")
        binary = self.root / "probe"
        for cmd in ([KOVA, "build", src, "-o", binary], [binary]):
            result = subprocess.run(cmd, cwd=ROOT, env=self.env, text=True,
                                    capture_output=True, timeout=240)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    @unittest.skipIf(os.name == "nt", "Unix daemon socket required")
    def test_daemon_metadata_lifetime(self):
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="p4-") as tmp:
            sock = str(Path(tmp) / "daemon.sock")
            env = dict(self.env, KOVA_DAEMON="1", KOVA_DAEMON_STRICT="1",
                       KOVA_DAEMON_SOCK=sock, KEEL_GLOBAL_CACHE_DIR=str(self.root / "cache"))
            src = self.root / "main.kova"
            src.write_text("package app\nfn main() -> i64 { return 0 }\n")

            def invoke(*args):
                run = subprocess.run([KOVA, *args], env=env, cwd=self.root, text=True,
                                     capture_output=True, timeout=240)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                return run.stdout

            samples = []
            try:
                for i in range(72):
                    invoke("check", src)
                    if i % 8 != 7:
                        continue
                    status = json.loads(invoke("daemon", "status", "--socket", sock, "--json"))
                    self.assertEqual(status["queued"], 0)
                    self.assertEqual(status["tokens_in_use"], 0)
                    self.assertEqual(len(status["workers"]), 1)
                    worker = status["workers"][0]
                    self.assertEqual(Path(worker["workspace"]).resolve(), self.root)
                    rss = int(subprocess.check_output(
                        ["ps", "-o", "rss=", "-p", str(status["pid"])], timeout=10))
                    samples.append((status["pid"], worker["pid"], rss))
                self.assertEqual(len({row[:2] for row in samples}), 1, samples)
                self.assertLess(samples[-1][2] - samples[1][2], 8192, samples)
            finally:
                subprocess.run([KOVA, "daemon", "stop", "--socket", sock], env=env,
                               capture_output=True, timeout=30)

    def test_sparse_and_dense_checkpoints(self):
        file = (ROOT / "compiler/kova_hir_borrow.kova").read_text()
        slots = file[file.index("struct OwnSlots {"):file.index("// Snapshot callback")]
        self.probe("""package probe
import stage1.storage.map.{DomainMap}
import stage1.storage.vec.{DomainVec}
import stage1.hir.cfg_place_state.{own_join, OWN_ALIVE, OWN_MOVED}

""" + slots + """
fn main() -> i64 {
    let data = DomainVec[u8].with_capacity(4096)
    for i in 0..4096 { data.push(OWN_ALIVE) }
    let live = OwnSlots.new(data)
    let entry = live.fork()
    for i in 0..32 {
        live.index_set(4000 - i, OWN_MOVED)
        live.index_set(4000 - i, OWN_MOVED)
    }
    let left = live.fork()
    if live.dirty.len() != 32 || left.values().len() != 32 { return 1 }
    live.merge(entry, false)
    live.index_set(42, OWN_MOVED)
    live.merge(left, true)
    if live.index_get(42) != own_join(OWN_ALIVE, OWN_MOVED) { return 2 }
    if live.index_get(4000) != own_join(OWN_MOVED, OWN_ALIVE) { return 3 }
    for i in 0..2048 { live.index_set(i, OWN_MOVED) }
    if !live.dense() || left.index_get(42) != OWN_ALIVE { return 4 }
    live.merge(left, false)
    if live.index_get(42) != OWN_ALIVE || live.index_get(4000) != OWN_MOVED { return 5 }
    entry.release()
    left.release()
    if !live.dirty.is_empty() || !live.saved.is_empty() { return 6 }
    return 0
}
""")

    def test_branch_and_backedge_diagnostics(self):
        bodies = [
            ("if flag { let _ = take(move x) }", True),
            ("if flag { let _ = take(move x); return 0 }", False),
            ("while flag { if flag { let _ = take(move x); continue }; break }", True),
            ("while flag { if flag { let _ = take(move x); break }; continue }", True),
            ("while flag { let _ = take(move x); x = U { id: 2 }; continue }", False),
        ]
        for body, moved in bodies:
            diagnostics = []
            for padding in (0, 128):
                src = self.root / "branch.kova"
                locals_ = " ".join(f"let pad{i} = {i};" for i in range(padding))
                src.write_text(f"""package app
@unique
struct U {{ id: i64 }}
fn take(move u: U) -> i64 {{ return u.id }}
fn probe(flag: bool) -> i64 {{
    {locals_}
    let mut x = U {{ id: 1 }}
    {body}
    return take(move x)
}}
fn main() -> i64 {{ return 0 }}
""")
                result = subprocess.run([KOVA, "check", src], cwd=self.root, env=self.env,
                                        capture_output=True, text=True, timeout=240)
                output = result.stdout + result.stderr
                self.assertEqual(result.returncode != 0, moved, (body, output))
                self.assertEqual("E0208" in output, moved, (body, output))
                diagnostics.append([line for line in output.splitlines() if "E0208" in line])
            self.assertEqual(*diagnostics)

    def test_identifier_interning(self):
        self.probe("""package probe
import stage1.kova_syntax_arena.{AstArena, syn_to_u32}
import stage1.runtime_abi.{i64_text}

fn main() -> i64 {
    let arena = AstArena.new(0)
    let alias = arena
    for i in 0..1024 {
        if arena.intern_ident("field_" + i64_text(i)) != syn_to_u32(i) { return 1 }
    }
    for i in 0..1024 {
        let name = "field_" + i64_text(i)
        let id = alias.intern_ident(name)
        if id != syn_to_u32(i) || arena.str_at(id) != name { return 2 }
    }
    if arena.strings.len() != 1024 || arena.interned_name_count() != 1024 { return 3 }
    for literal in ["123", "a.b", "abcdefghijklmnopqrstuvwxyz_abcdefghijklmnopqrstuvwxyz_abcdefghijklmnopqrstuvwxyz"] {
        let first = arena.intern_ident(literal)
        if arena.intern_ident(literal) == first { return 4 }
    }
    if arena.interned_name_count() != 1024 { return 5 }
    return 0
}
""")

    def test_identifier_interning_excludes_literals(self):
        self.probe("""package probe
import stage1.kova_syntax_arena.{AstArena, AST_EXPR_IDENT, AST_EXPR_STR, syn_to_i64}
import stage1.kova_syntax_decl.{parse_source}

fn count_str_occurrences(arena: AstArena, target: String) -> i64 {
    let mut hits: i64 = 0
    for i in 0..arena.strings.len() {
        if arena.strings.index_get(i) == target { hits += 1 }
    }
    return hits
}

fn find_ident_id(arena: AstArena, target: String, nth: i64) -> i64 {
    let mut seen: i64 = 0
    for i in 0..arena.node_count() {
        let n = arena.nodes.index_get(i)
        if n.kind == AST_EXPR_IDENT && arena.str_at(n.data0) == target {
            if seen == nth { return syn_to_i64(n.data0) }
            seen += 1
        }
    }
    return -1
}

fn find_str_lit_id(arena: AstArena, target: String, nth: i64) -> i64 {
    let mut seen: i64 = 0
    for i in 0..arena.node_count() {
        let n = arena.nodes.index_get(i)
        if n.kind == AST_EXPR_STR && arena.str_at(n.data0) == target {
            if seen == nth { return syn_to_i64(n.data0) }
            seen += 1
        }
    }
    return -1
}

fn main() -> i64 {
    // Direct API: intern_str never enters name_slots; intern_ident deduplicates.
    let a = AstArena.new(0)
    let s0 = a.intern_str("foo")
    let s1 = a.intern_str("foo")
    let s2 = a.intern_str("bar_baz")
    if s0 == s1 || s1 == s2 || a.interned_name_count() != 0 { return 1 }
    let i0 = a.intern_ident("foo")
    let i1 = a.intern_ident("foo")
    if i0 != i1 || i0 == s0 || a.interned_name_count() != 1 { return 2 }

    // Real parser pipeline: identifier-shaped string/template/label/ABI literals
    // must bypass name_slots while repeated identifiers share one string ID.
    let base_src = "package app\\nfn helper(my_ident: i64) -> i64 {\\n    let a = my_ident\\n    let b = my_ident\\n    return a + b\\n}\\n"
    let lit_src = "package app\\nextern \\"C\\" fn ext_fn() -> i64\\ntest \\"lit_label\\" {}\\nfn helper(my_ident: i64) -> i64 {\\n    let s1 = \\"foo\\"\\n    let s2 = \\"foo\\"\\n    let s3 = \\"bar_baz\\"\\n    let t = f\\"tmpl_alpha {my_ident} tmpl_beta\\"\\n    let t2 = f\\"tmpl_alpha {my_ident} tmpl_beta\\"\\n    let a = my_ident\\n    let b = my_ident\\n    return a + b\\n}\\n"
    let base_arena = parse_source(base_src, "base.kova", 0)
    let lit_arena = parse_source(lit_src, "lit.kova", 1)
    if base_arena.error_count() != 0 || lit_arena.error_count() != 0 { return 3 }

    // Repeated identifier shares one slot.
    let id_first = find_ident_id(lit_arena, "my_ident", 0)
    let id_second = find_ident_id(lit_arena, "my_ident", 1)
    if id_first < 0 || id_first != id_second { return 4 }

    // Repeated identifier-shaped string literals and template text stay distinct.
    let foo0 = find_str_lit_id(lit_arena, "foo", 0)
    let foo1 = find_str_lit_id(lit_arena, "foo", 1)
    if foo0 < 0 || foo1 < 0 || foo0 == foo1 { return 5 }
    if count_str_occurrences(lit_arena, "bar_baz") != 1 { return 6 }
    if count_str_occurrences(lit_arena, "tmpl_alpha ") != 2 { return 7 }
    if count_str_occurrences(lit_arena, " tmpl_beta") != 2 { return 8 }
    let t0 = find_str_lit_id(lit_arena, "tmpl_alpha ", 0)
    let t1 = find_str_lit_id(lit_arena, "tmpl_alpha ", 1)
    if t0 < 0 || t1 < 0 || t0 == t1 { return 9 }

    // None of the literal tokens (foo, bar_baz, tmpl_alpha, tmpl_beta, lit_label, C)
    // may inflate interned_name_count relative to base_src plus the added identifiers.
    let delta_names = lit_arena.interned_name_count() - base_arena.interned_name_count()
    let extra_idents_src = "package app\\nextern \\"C\\" fn ext_fn() -> i64\\ntest \\"other_label\\" {}\\nfn helper(my_ident: i64) -> i64 {\\n    let s1 = \\"alpha_one\\"\\n    let s2 = \\"beta_two\\"\\n    let s3 = \\"gamma_three\\"\\n    let t = f\\"delta_four {my_ident} eps_five\\"\\n    let t2 = f\\"zeta_six {my_ident} eta_seven\\"\\n    let a = my_ident\\n    let b = my_ident\\n    return a + b\\n}\\n"
    let extra_arena = parse_source(extra_idents_src, "extra.kova", 2)
    if extra_arena.error_count() != 0 || delta_names < 0 { return 10 }
    // Replacing every literal with distinct identifier-shaped text must NOT change interned_name_count.
    if extra_arena.interned_name_count() != lit_arena.interned_name_count() { return 11 }
    return 0
}
""")

    def test_method_resolution_and_mono_drop_order(self):
        resolve_file = (ROOT / "compiler/kova_hir_resolve.kova").read_text()
        resolve_helpers = resolve_file[
            resolve_file.index("fn hir_import_type_key("):resolve_file.index("fn hir_hydrate_imported_impls(")
        ]
        mono_file = (ROOT / "compiler/kova_hir_mono.kova").read_text()
        drop_loop = mono_file[
            mono_file.index("while indexed_funcs < hir.funcs.len() {"):mono_file.index("let Some(candidates) = drops.get(")
        ]
        self.probe("""package probe
import stage1.storage.map.{DomainMap}
import stage1.storage.vec.{DomainVec}

const HIR_NONE: u32 = 4294967295
type TypeId = u32

struct FakeFunc {
    is_imported: bool,
    is_method: bool,
    is_generic: bool,
    type_param_len: u32,
    impl_id: u32,
    owner_type_id: TypeId,
    name_sym: u32,
}

struct FakeTypeRow {
    def_id: u32,
}

struct FakePool {
    syms: DomainVec[String],
    keys: DomainVec[String],
    rows: DomainVec[FakeTypeRow],
}

impl FakePool {
    fn sym_text(self, sym: u32) -> String {
        return self.syms.index_get(builtin.to[i64](sym))
    }
    fn canonical_type_key(self, tid: TypeId) -> String {
        return self.keys.index_get(builtin.to[i64](tid))
    }
    fn type_row(self, tid: TypeId) -> FakeTypeRow {
        return self.rows.index_get(builtin.to[i64](tid))
    }
}

struct TypedHir {
    funcs: DomainVec[FakeFunc],
    pool: FakePool,
}

""" + resolve_helpers + """
fn select_method(hir: TypedHir, methods: DomainMap[String, DomainVec[i64]],
                 owner_key: String, e0: String, e1: String, e2: String, e3: String, plain: String) -> i64 {
    let owner_prefix = owner_key + "\\n"
    let mut matched_fi: i64 = -1
    for encoded in [e0, e1, e2, e3] {
        let fi = hir_import_candidate(hir, methods, owner_prefix + encoded)
        if fi >= 0 && (matched_fi < 0 || fi < matched_fi) { matched_fi = fi }
    }
    if matched_fi < 0 {
        matched_fi = hir_import_candidate(hir, methods, owner_prefix + plain)
    }
    return matched_fi
}

fn main() -> i64 {
    let syms = DomainVec[String].new()
    // 0: "run", 1: "enc_exact", 2: "enc_raw", 3: "enc_short_exact", 4: "enc_short_raw", 5: "drop"
    for s in ["run", "enc_exact", "enc_raw", "enc_short_exact", "enc_short_raw", "drop"] { syms.push(s) }
    // tid 0 and tid 1 are distinct TypeIds that alias the same canonical owner key.
    let keys = DomainVec[String].new()
    keys.push("pkg.Alias")
    keys.push("pkg.Alias")
    let rows = DomainVec[FakeTypeRow].new()
    rows.push(FakeTypeRow { def_id: 7 })
    rows.push(FakeTypeRow { def_id: 7 })

    let funcs = DomainVec[FakeFunc].new()
    // 0: plain name on tid 0 (must lose to encoded names)
    funcs.push(FakeFunc { is_imported: true, is_method: true, is_generic: false, type_param_len: 0, impl_id: HIR_NONE, owner_type_id: 0, name_sym: 0 })
    // 1: already bound encoded method (impl_id != HIR_NONE -> must be skipped)
    funcs.push(FakeFunc { is_imported: true, is_method: true, is_generic: false, type_param_len: 0, impl_id: 42, owner_type_id: 0, name_sym: 1 })
    // 2: earliest unbound encoded method (enc_short_raw on aliased tid 1 -> wins by declaration order!)
    funcs.push(FakeFunc { is_imported: true, is_method: true, is_generic: false, type_param_len: 0, impl_id: HIR_NONE, owner_type_id: 1, name_sym: 4 })
    // 3: later unbound encoded method (enc_exact on tid 0)
    funcs.push(FakeFunc { is_imported: true, is_method: true, is_generic: false, type_param_len: 0, impl_id: HIR_NONE, owner_type_id: 0, name_sym: 1 })
    // 4: non-imported method with same name (ignored)
    funcs.push(FakeFunc { is_imported: false, is_method: true, is_generic: false, type_param_len: 0, impl_id: HIR_NONE, owner_type_id: 0, name_sym: 1 })

    let hir = TypedHir { funcs: funcs, pool: FakePool { syms: syms, keys: keys, rows: rows } }
    let type_keys = DomainMap[u32, String].new()
    let methods = hir_import_methods(hir, type_keys)

    // Encoded priority + declaration order + alias equivalence + impl_id == HIR_NONE
    if select_method(hir, methods, "pkg.Alias", "enc_exact", "enc_raw", "enc_short_exact", "enc_short_raw", "run") != 2 { return 1 }
    // Binding fi=2 skips it on next lookup and returns fi=3
    let mut f2 = hir.funcs.index_get(2)
    f2.impl_id = 100
    let _ = hir.funcs.set(2, f2)
    if select_method(hir, methods, "pkg.Alias", "enc_exact", "enc_raw", "enc_short_exact", "enc_short_raw", "run") != 3 { return 2 }
    // Binding fi=3 falls back to plain name at fi=0
    let mut f3 = hir.funcs.index_get(3)
    f3.impl_id = 101
    let _ = hir.funcs.set(3, f3)
    if select_method(hir, methods, "pkg.Alias", "enc_exact", "enc_raw", "enc_short_exact", "enc_short_raw", "run") != 0 { return 3 }

    // Mono-added generic drop method appended mid-pass must be indexed in declaration order.
    let drops = DomainMap[u32, DomainVec[i64]].new()
    let mut indexed_funcs: i64 = 0
    """ + drop_loop + """
    if drops.contains(7) { return 4 }
    hir.funcs.push(FakeFunc { is_imported: false, is_method: true, is_generic: true, type_param_len: 1, impl_id: HIR_NONE, owner_type_id: 0, name_sym: 5 })
    hir.funcs.push(FakeFunc { is_imported: false, is_method: true, is_generic: true, type_param_len: 1, impl_id: HIR_NONE, owner_type_id: 1, name_sym: 5 })
    """ + drop_loop + """
    let Some(cands) = drops.get(7) else { return 5 }
    if cands.len() != 2 || cands.index_get(0) != 5 || cands.index_get(1) != 6 { return 6 }
    return 0
}
""")

    def test_flow_links_isolation(self):
        file = (ROOT / "compiler/kova_hir_borrow.kova").read_text()
        links = file[file.index("struct FlowLinkData[T] {"):file.index("struct BorrowFlow {")]
        self.probe("""package probe
import stage1.storage.vec.{DomainVec}

""" + links + """
fn main() -> i64 {
    let base_rows = DomainVec[i64].new()
    base_rows.push(1)
    let live = FlowLinks[i64].new(base_rows)
    let alias = live

    // Fork for an if/else branch; sibling writes must never leak into parent or other branch.
    let entry = live.fork()
    let lw = live.write()
    lw.push(2)
    if alias.read().len() != 2 || entry.read().len() != 1 { return 1 }

    // Second branch restores entry and mutates independently (simulating else/loop body).
    let left = live.fork()
    live.restore(entry)
    let rw = live.write()
    rw.push(3)
    rw.push(4)
    if entry.read().len() != 1 || left.read().len() != 2 || live.read().len() != 3 { return 2 }
    if left.read().index_get(1) != 2 || live.read().index_get(1) != 3 || live.read().index_get(2) != 4 { return 3 }

    // Nested closure snapshot shares rows until either side writes.
    let closure_snap = live.fork()
    closure_snap.write().push(99)
    if live.read().len() != 3 || closure_snap.read().len() != 4 { return 4 }
    if left.read().len() != 2 || entry.read().len() != 1 { return 5 }

    // Restore back to left keeps left isolated from subsequent writes.
    live.restore(left)
    live.write().push(77)
    if left.read().len() != 2 || live.read().len() != 3 || live.read().index_get(2) != 77 { return 6 }
    if entry.read().len() != 1 || closure_snap.read().index_get(3) != 99 { return 7 }
    return 0
}
""")
        # End-to-end borrow check across branches, loops, and closures.
        cases = [
            ("if flag { let f = move || { return take(move x) }; return f() } else { return take(move x) }", False),
            ("if flag { let f = move || { return take(move x) }; let _ = f() }; return take(move x)", True),
            ("while flag { let f = move || { return take(move x) }; let _ = f() }; return take(move x)", True),
        ]
        for body, expect_err in cases:
            src = self.root / "flow_iso.kova"
            src.write_text(f"""package app
@unique
struct U {{ id: i64 }}
fn take(move u: U) -> i64 {{ return u.id }}
fn probe(flag: bool) -> i64 {{
    let mut x = U {{ id: 1 }}
    {body}
}}
fn main() -> i64 {{ return 0 }}
""")
            result = subprocess.run([KOVA, "check", src], cwd=self.root, env=self.env,
                                    capture_output=True, text=True, timeout=240)
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode != 0, expect_err, (body, output))
            if expect_err:
                self.assertIn("E0208", output, (body, output))

    def test_workspace_conversion_failure(self):
        sched = (ROOT / "compiler/daemon_scheduler.kova").read_text()
        # Static verification: neither forwarding path may fall back to empty workspace strings.
        finish_src = sched[sched.index("fn scheduler_finish("):sched.index("pub fn scheduler_drop(")]
        chunk_src = sched[sched.index("fn scheduler_forward_chunk("):sched.index("fn scheduler_stream(")]
        self.assertNotIn('to_str_raw() catch { "" }', finish_src)
        self.assertNotIn('to_str_raw() catch { "" }', chunk_src)
        self.assertEqual(chunk_src.count('scheduler_fail_follower(pool, k, "workspace path conversion failed")'), 2)
        self.assertIn('scheduler_fail_follower(pool, k, "workspace path rewrite failed")', chunk_src)

        helpers = sched[
            sched.index("fn scheduler_replace_root("):sched.index("fn scheduler_fail_follower(")
        ].replace("DomainBytes", "FakeWs")
        self.probe("""package probe
import std.text.{replace_all, starts_with}
import stage1.storage.bytes.{BytesErr}

struct FakeWs {
    raw: String,
    fail: bool,
}

impl FakeWs {
    fn is_empty(self) -> bool { return self.raw == "" }
    fn eq(self, other: FakeWs) -> bool { return self.raw == other.raw }
    fn to_str_raw(self) -> Result[String, BytesErr] {
        if self.fail { return Err(BytesErr.OutOfMemory) }
        return Ok(self.raw)
    }
}

struct Decoded {
    ok: bool,
    exit_code: i64,
    stdout: String,
    stderr: String,
    elapsed_us: i64,
    error: String,
}

fn daemon_encode_error_response(msg: String) -> String {
    return "ERR:" + msg
}

fn daemon_encode_exec_response(code: i64, out: String, err: String, us: i64) -> String {
    return "OK:" + out + "|" + err
}

fn daemon_decode_exec_response(raw: String) -> Result[Decoded, BytesErr] {
    if starts_with(raw, "OK:") {
        return Ok(Decoded { ok: true, exit_code: 0, stdout: raw, stderr: "", elapsed_us: 0, error: "" })
    }
    return Err(BytesErr.InvalidText)
}

""" + helpers + """
fn main() -> i64 {
    let ok_leader = FakeWs { raw: "/ws/leader", fail: false }
    let ok_follower = FakeWs { raw: "/ws/follower", fail: false }
    let bad_leader = FakeWs { raw: "/ws/leader", fail: true }
    let bad_follower = FakeWs { raw: "/ws/follower", fail: true }
    let resp = "OK:/ws/leader/main.kova|"

    // Leader conversion failure must return explicit error, never unrewritten leader path.
    let r1 = scheduler_rewrite_response_ws(resp, bad_leader, ok_follower)
    if r1 != "ERR:workspace path conversion failed" { return 1 }

    // Follower conversion failure must return explicit error, never stripped leader prefix.
    let r2 = scheduler_rewrite_response_ws(resp, ok_leader, bad_follower)
    if r2 != "ERR:workspace path conversion failed" { return 2 }

    // Same workspace bypasses conversion entirely even if to_str_raw() would fail.
    let r3 = scheduler_rewrite_response_ws(resp, bad_leader, bad_leader)
    if r3 != resp { return 3 }

    // Normal cross-workspace rewrites cleanly.
    let r4 = scheduler_rewrite_response_ws(resp, ok_leader, ok_follower)
    if r4 != "OK:OK:/ws/follower/main.kova||" { return 4 }
    return 0
}
""")

    def test_token_columns(self):
        self.probe("""package probe
import stage1.kova_syntax_arena.{SyntaxTokenStream}

fn main() -> i64 {
    let stream = SyntaxTokenStream.new("generated.kova")
    let alias = stream
    stream.push_with_len(-1, "synth", 2147483647, -1, -2147483648, -1)
    alias.push_with_len(2147483648, "x", 4294967295, 2147483648, 5000000000, 3000000000)
    stream.push(5, "é", 7, 8, -2147483649)
    if stream.len() != 3 || alias.kinds.index_get(0) != -1 { return 1 }
    if stream.lines.index_get(0) != 2147483647 || stream.cols.index_get(0) != -1 { return 2 }
    if stream.offsets.index_get(0) != -2147483648 || stream.lengths.index_get(0) != 0 { return 3 }
    if stream.kinds.index_get(1) != 2147483648 || stream.lines.index_get(1) != 4294967295 { return 4 }
    if stream.cols.index_get(1) != 2147483648 || stream.offsets.index_get(1) != 5000000000 { return 5 }
    if stream.lengths.index_get(1) != 3000000000 || alias.lengths.index_get(2) != 2 { return 6 }
    if alias.offsets.index_get(2) != -2147483649 || alias.texts.index_get(2) != "é" { return 7 }
    return 0
}
""")

    def test_flight_digest(self):
        # Compile the private production encoder without linking the daemon entry point.
        file = (ROOT / "compiler/daemon_singleflight.kova").read_text()
        encoder = file[file.index("fn flight_digest("):file.index("pub fn flight_key(")]
        self.assertEqual(file.count("return flight_digest(parts)"), 2)
        digest = hashlib.sha256(b"package app\n").hexdigest()
        header = [b"compiler", b"linux", b"arm64"]
        suffix = ["é:\n".encode(), b""]
        fallback = [b"daemon-singleflight-fallback", *header, b".", digest.encode(), *suffix]
        normal = [b"daemon-singleflight-v2", *header]
        for i in range(1000):
            normal.extend([f"src/file{i}.kova".encode(), digest.encode()])
        self.probe(f'''package probe
import stage1.runtime_abi.{{str_len, i64_text, keel_monotonic_now_ns}}
import stage1.storage.vec.{{DomainVec}}
import std.crypto.{{sha256_hex}}
import std.fmt.{{Buf}}

{encoder}
// Take the fastest sample to limit scheduler noise on shared builders.
fn elapsed(parts: DomainVec[String]) -> i64 {{
    let mut best: i64 = 9223372036854775807
    for trial in 0..5 {{
        let start = unsafe {{ keel_monotonic_now_ns() }}
        if flight_digest(parts) == "" {{ return 0 }}
        let ns = unsafe {{ keel_monotonic_now_ns() }} - start
        if ns < best {{ best = ns }}
    }}
    return best
}}

fn main() -> i64 {{
    let parts = DomainVec[String].new()
    defer parts.drop()
    for tag in ["daemon-singleflight-v2", "daemon-singleflight-fallback"] {{
        parts.clear()
        parts.push(tag)
        for p in ["compiler", "linux", "arm64"] {{ parts.push(p) }}
        if tag == "daemon-singleflight-v2" {{
            let mut small: i64 = 0
            for i in 0..1000 {{
                if i == 250 {{ small = elapsed(parts) }}
                parts.push("src/file" + i64_text(i) + ".kova")
                parts.push("{digest}")
            }}
            // 4x input, with room for allocator variance below quadratic growth.
            if small <= 0 || elapsed(parts) > 10 * small {{ return 2 }}
        }} else {{
            parts.push(".")
            parts.push("{digest}")
        }}
        parts.push("é:\\n")
        parts.push("")
        let expected = if parts.len() > 1000 {{ "{golden(normal + suffix)}" }} else {{ "{golden(fallback)}" }}
        if flight_digest(parts) != expected {{ return 1 }}
    }}
    return 0
}}
''')


if __name__ == "__main__":
    unittest.main()
