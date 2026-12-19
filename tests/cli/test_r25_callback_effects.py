"""Regression tests for PR-03: HIR conservative preservation of suspend effects
for nested callbacks in compound types, sync imported factories, and non-local
indirect calls (`hooks.on_io()`, `callbacks[i]()`, `make_cb()()`).
"""

import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KOVA_BIN = Path(os.environ.get("KOVA_BIN", str(ROOT / "build" / "kova")))

# CBPIR v1 wire constants (compiler/pir/cbpir_format.kova)
CBPIR_MAGIC = 0x52504243  # b"CBPR"
CBPIR_NONE = 0xFFFFFFFF
CBPIR_MOD_HAS_CORO = 0x00000004
CBPIR_MOD_CORO_SPLIT_DONE = 0x00000010
CBPIR_FN_MAY_SUSPEND = 0x00000008
CBPIR_FN_NO_SUSPEND = 0x00000010
CBPIR_OP_INVOKE = 93
CBPIR_IF_DYN_SYNC = 0x0040

CBPIR_SEC_STRTAB = 1
CBPIR_SEC_SYMTAB = 2
CBPIR_SEC_FUNCDECLTAB = 7
CBPIR_SEC_PODTAB = 8
CBPIR_SEC_INSTTAB = 10


def parse_cbpir(blob: bytes) -> dict:
    """Decode CBPIR v1 module flags, function flags, and per-function INVOKE flags."""
    if len(blob) < 64:
        raise AssertionError(f"CBPIR blob too small: {len(blob)}")
    (
        magic,
        version,
        _hdr_size,
        _total_size,
        dir_offset,
        section_count,
        module_flags,
        _pkg_name_sym,
        _entry_fn_id,
        _blake3,
    ) = struct.unpack_from("<IHHQQIIII24s", blob, 0)
    if magic != CBPIR_MAGIC or version != 1:
        raise AssertionError(f"Invalid CBPIR header: magic={magic:#x} version={version}")

    sections = {}
    for idx in range(section_count):
        kind, stride, offset, count = struct.unpack_from("<IIQQ", blob, dir_offset + idx * 24)
        sections[kind] = (stride, offset, count)

    _, str_off, str_len = sections[CBPIR_SEC_STRTAB]
    strtab = blob[str_off : str_off + str_len]

    sym_stride, sym_off, sym_count = sections[CBPIR_SEC_SYMTAB]
    syms = []
    for i in range(sym_count):
        s_off, s_len, _s_hash = struct.unpack_from("<IIQ", blob, sym_off + i * sym_stride)
        syms.append(strtab[s_off : s_off + s_len].decode("utf-8", errors="replace"))

    pod_stride, pod_off, pod_count = sections[CBPIR_SEC_PODTAB]
    pods = []
    for i in range(pod_count):
        vals = struct.unpack_from("<12I", blob, pod_off + i * pod_stride)
        pods.append({
            "fn_id": vals[0],
            "insts_start": vals[3],
            "insts_len": vals[4],
        })

    inst_stride, inst_off, inst_count = sections[CBPIR_SEC_INSTTAB]
    insts = []
    for i in range(inst_count):
        opcode, flags, result_id, type_id, op0, op1, op2, span_id, scope_id = struct.unpack_from(
            "<HHIIIIIII", blob, inst_off + i * inst_stride
        )
        insts.append((opcode, flags))

    fn_stride, fn_off, fn_count = sections[CBPIR_SEC_FUNCDECLTAB]
    funcs = {}
    for i in range(fn_count):
        (
            name_sym,
            _link_sym,
            _export_sym,
            _ret_type,
            _params_start,
            _params_len,
            _decl_span,
            _tls_dtor_fn,
            flags,
            pod_index,
            effect_mask,
        ) = struct.unpack_from("<IIIIIIIIIIQ", blob, fn_off + i * fn_stride)
        name = syms[name_sym] if name_sym < len(syms) else f"<sym:{name_sym}>"
        invokes = []
        if pod_index != CBPIR_NONE and pod_index < len(pods):
            pod = pods[pod_index]
            start = pod["insts_start"]
            end = start + pod["insts_len"]
            for op, ifl in insts[start:end]:
                if op == CBPIR_OP_INVOKE:
                    invokes.append({
                        "flags": ifl,
                        "dyn_sync": bool(ifl & CBPIR_IF_DYN_SYNC),
                    })
        funcs[name] = {
            "flags": flags,
            "may_suspend": bool(flags & CBPIR_FN_MAY_SUSPEND),
            "no_suspend": bool(flags & CBPIR_FN_NO_SUSPEND),
            "effect_mask": effect_mask,
            "invokes": invokes,
        }

    for name, info in funcs.items():
        if not name.endswith("$sl_init") and not name.endswith("$sl_resume") and not name.endswith("$sl_destroy"):
            info["is_coro_split"] = (
                f"{name}$sl_init" in funcs or f"{name}$sl_raw_init" in funcs
            )

    return {
        "module_flags": module_flags,
        "has_coro": bool(module_flags & (CBPIR_MOD_HAS_CORO | CBPIR_MOD_CORO_SPLIT_DONE)),
        "funcs": funcs,
    }


def bmeta_func_effects(doc: dict) -> dict:
    """Extract function-level may_suspend / no_suspend facts from --emit-bmeta JSON."""
    summary = doc.get("summary", {})
    out = {}
    for rec in summary.get("inferred_effects", []):
        fn_name = rec.get("function", "")
        short = fn_name.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
        out[short] = rec
    for rec in summary.get("functions", []) + summary.get("funcs", []):
        fn_name = rec.get("name", "")
        short = fn_name.rsplit(".", 1)[-1]
        out.setdefault(short, rec)
    return out


class TestR25CallbackEffects(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="kova_r25_cb_"))
        self.env = os.environ.copy()
        self.env.update({
            "KEEL_CGU_COUNT": "1",
            "KEEL_FRONTEND_CACHE": "0",
            "KEEL_CGU_CACHE": "0",
            "KOVA_NO_CACHE": "1",
            "KOVA_TEST_CARRIERS": "local",
        })

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rel: str, content: str) -> Path:
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return p

    def run_kova(self, *args, expected: int = 0, env_extra: dict | None = None) -> subprocess.CompletedProcess:
        env = self.env.copy()
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(
            [str(KOVA_BIN), *[str(a) for a in args]],
            cwd=self.tmp,
            env=env,
            text=True,
            capture_output=True,
            timeout=120,
        )
        self.assertEqual(
            proc.returncode,
            expected,
            f"kova {' '.join(map(str, args))} exited {proc.returncode} (want {expected})\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
        return proc

    def emit_cbpir_and_bmeta(self, src: Path, tag: str) -> tuple[dict, dict]:
        cbpir_path = self.tmp / f"{tag}.cbpir"
        bmeta_raw = self.run_kova("check", src, "--emit-bmeta", "--emit-cbpir", cbpir_path).stdout
        cbpir = parse_cbpir(cbpir_path.read_bytes())
        bmeta = json.loads(bmeta_raw) if bmeta_raw.strip() else {}
        return cbpir, bmeta

    def compile_and_run_pair(
        self,
        provider_src: str,
        client_src: str,
        *,
        tag: str,
        expected_exit: int = 42,
    ) -> tuple[dict, dict, subprocess.CompletedProcess]:
        pair_dir = self.tmp / tag
        pair_dir.mkdir(parents=True, exist_ok=True)
        prov = pair_dir / "provider.kova"
        prov.write_text(provider_src, encoding="utf-8")
        prov_cbpir = pair_dir / "provider.cbpir"
        self.run_kova(
            "check", prov, "--coro-mode=stackless",
            "--emit-cbpir", prov_cbpir,
        )

        cli = pair_dir / "client.kova"
        cli.write_text(client_src, encoding="utf-8")
        cli_cbpir = pair_dir / "client.cbpir"
        exe = pair_dir / f"{tag}_exe"
        self.run_kova(
            "build", cli, "--opt=0", "--coro-mode=stackless",
            "--emit-cbpir", cli_cbpir, "-o", exe,
        )
        run = subprocess.run(
            [str(exe)],
            cwd=pair_dir,
            env=self.env,
            text=True,
            capture_output=True,
            timeout=60,
        )
        self.assertEqual(
            run.returncode,
            expected_exit,
            f"binary {exe} exited {run.returncode} (want {expected_exit})\n"
            f"stdout:\n{run.stdout}\nstderr:\n{run.stderr}",
        )
        return parse_cbpir(prov_cbpir.read_bytes()), parse_cbpir(cli_cbpir.read_bytes()), run

    def test_pub_fn_struct_callback_and_field_call_owner(self):
        """Public fn taking struct with callback + `hooks.on_io()` + unrelated local-0 fn."""
        provider = """package provider
pub struct Hooks {
    pub on_io: fn() -> i64,
}

pub fn unrelated_local0(x: i64) -> i64 {
    let y = x + 1
    return y
}

pub fn invoke_hooks(hooks: Hooks) -> i64 {
    return hooks.on_io()
}
"""
        client = """package client
import provider.{Hooks, invoke_hooks, unrelated_local0}

fn suspending_io() -> i64 {
    return select { tick_ns(0) => 41 }
}

fn main() -> i64 {
    let h = Hooks { on_io: suspending_io }
    let a = invoke_hooks(h)
    let b = unrelated_local0(0)
    return a + b
}
"""
        prov_cbpir, _cli_cbpir, _run = self.compile_and_run_pair(
            provider, client, tag="struct_hooks", expected_exit=42
        )
        self.assertTrue(prov_cbpir["has_coro"])
        self.assertTrue(
            prov_cbpir["funcs"]["invoke_hooks"]["may_suspend"]
            or prov_cbpir["funcs"]["invoke_hooks"]["is_coro_split"]
        )
        self.assertFalse(
            prov_cbpir["funcs"]["unrelated_local0"]["may_suspend"]
            or prov_cbpir["funcs"]["unrelated_local0"]["is_coro_split"],
            "unrelated_local0 owning local 0 must not inherit suspend effect from hooks.on_io()",
        )
        self.assertIn("invoke_hooks$sl_resume", prov_cbpir["funcs"])

    def test_option_array_slice_callbacks_and_index_call(self):
        """Callbacks inside Option, array, slice, and `callbacks[i]()` preserve suspend effects."""
        provider = """package provider
pub fn unrelated_local0(v: i64) -> i64 {
    return v + 1
}

pub fn call_opt(opt_cb: Option[fn() -> i64]) -> i64 {
    match opt_cb {
        Some(f) => { return f() },
        None => { return 0 },
    }
}

pub fn call_array(callbacks: [2]fn() -> i64, i: i64) -> i64 {
    return callbacks[i]()
}

pub fn call_slice(callbacks: []fn() -> i64, i: i64) -> i64 {
    return callbacks[i]()
}
"""
        client = """package client
import provider.{call_opt, call_array, call_slice, unrelated_local0}

fn step_a() -> i64 {
    return select { tick_ns(0) => 20 }
}

fn step_b() -> i64 {
    return select { tick_ns(0) => 21 }
}

fn main() -> i64 {
    let arr: [2]fn() -> i64 = [step_a, step_b]
    let x = call_opt(Some(step_a))
    let y = call_array(arr, 1)
    let z = unrelated_local0(0)
    return x + y + z
}
"""
        prov_cbpir, _cli_cbpir, _run = self.compile_and_run_pair(
            provider, client, tag="compound_cb", expected_exit=42
        )
        self.assertTrue(prov_cbpir["has_coro"])
        self.assertFalse(
            prov_cbpir["funcs"]["unrelated_local0"]["may_suspend"]
            or prov_cbpir["funcs"]["unrelated_local0"]["is_coro_split"]
        )
        for fn_name in ("call_opt", "call_array", "call_slice"):
            with self.subTest(fn=fn_name):
                info = prov_cbpir["funcs"][fn_name]
                self.assertTrue(
                    info["may_suspend"] or info["is_coro_split"],
                    f"{fn_name} must preserve MAY_SUSPEND / coroutine split",
                )
                self.assertIn(f"{fn_name}$sl_resume", prov_cbpir["funcs"])

    def test_sync_imported_factory_returning_suspending_callback_and_zero_local_caller(self):
        """Sync imported factory returning suspending callback + `make_cb()()` in zero-local fn."""
        provider = """package provider
fn remote_susp() -> i64 {
    return select { tick_ns(0) => 42 }
}

@no_suspend
pub fn make_cb() -> fn() -> i64 {
    return remote_susp
}
"""
        client = """package client
import provider.{make_cb}

fn unrelated_local0(x: i64) -> i64 {
    return x
}

fn call_factory_zero_locals() -> i64 {
    return make_cb()()
}

fn main() -> i64 {
    let _ = unrelated_local0(0)
    return call_factory_zero_locals()
}
"""
        prov_cbpir, cli_cbpir, _run = self.compile_and_run_pair(
            provider, client, tag="sync_factory", expected_exit=42
        )
        self.assertFalse(
            prov_cbpir["funcs"]["make_cb"]["may_suspend"]
            or prov_cbpir["funcs"]["make_cb"]["is_coro_split"]
        )
        self.assertTrue(cli_cbpir["has_coro"])
        self.assertFalse(
            cli_cbpir["funcs"]["unrelated_local0"]["may_suspend"]
            or cli_cbpir["funcs"]["unrelated_local0"]["is_coro_split"]
        )
        self.assertTrue(
            cli_cbpir["funcs"]["call_factory_zero_locals"]["may_suspend"]
            or cli_cbpir["funcs"]["call_factory_zero_locals"]["is_coro_split"],
            "zero-local caller of `make_cb()()` must retain MAY_SUSPEND / coroutine split",
        )
        self.assertIn("call_factory_zero_locals$sl_resume", cli_cbpir["funcs"])

    def test_pure_sync_closures_and_explicit_no_suspend_keep_elision(self):
        """Pure sync closures and explicit `@no_suspend` callbacks still elide coroutine split."""
        src = self.write("sync_only.kova", """package sync_only
struct Hooks {
    on_step: @no_suspend fn(i64) -> i64,
}

@no_suspend
fn inc(x: i64) -> i64 {
    return x + 1
}

fn run_sync(h: Hooks, x: i64) -> i64 {
    let f = |v: i64| -> i64 { return v * 2 }
    return h.on_step(f(x))
}

fn main() -> i64 {
    let h = Hooks { on_step: inc }
    return run_sync(h, 20) + 1
}
""")
        cbpir, _bmeta = self.emit_cbpir_and_bmeta(src, "sync_only")
        self.assertFalse(cbpir["has_coro"], "pure sync package must not set CBPIR_MOD_HAS_CORO")
        self.assertFalse(cbpir["funcs"]["run_sync"]["may_suspend"])
        invokes = cbpir["funcs"]["run_sync"]["invokes"]
        self.assertTrue(invokes)
        self.assertTrue(
            all(inv["dyn_sync"] for inv in invokes),
            f"pure sync indirect calls must retain CBPIR_IF_DYN_SYNC: {invokes}",
        )
        exe = self.tmp / "sync_only_exe"
        self.run_kova("build", src, "--opt=0", "--coro-mode=stackless", "-o", exe)
        run = subprocess.run([str(exe)], cwd=self.tmp, env=self.env, capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 42)

    def test_nested_dyn_and_lifted_closure_suspend_preserved(self):
        """Existing f5e03ca6c fixes for lifted suspending closures and dyn calls remain intact."""
        src = self.write("lifted_dyn.kova", """package lifted_dyn
trait Step {
    fn run(self) -> i64
}

struct Delayed {
    val: i64,
}

impl Step for Delayed {
    fn run(self) -> i64 {
        return select { tick_ns(0) => self.val }
    }
}

fn call_dyn(s: dyn Step) -> i64 {
    return s.run()
}

fn main() -> i64 {
    let base: i64 = 20
    let lifted = || -> i64 {
        let v = select { tick_ns(0) => base + 2 }
        return v
    }
    let d: dyn Step = Delayed { val: 20 }
    return lifted() + call_dyn(d)
}
""")
        cbpir, _bmeta = self.emit_cbpir_and_bmeta(src, "lifted_dyn")
        self.assertTrue(cbpir["has_coro"])
        self.assertTrue(
            cbpir["funcs"]["call_dyn"]["may_suspend"]
            or cbpir["funcs"]["call_dyn"]["is_coro_split"]
        )
        self.assertTrue(
            cbpir["funcs"]["main"]["may_suspend"]
            or cbpir["funcs"]["main"]["is_coro_split"]
        )
        exe = self.tmp / "lifted_dyn_exe"
        self.run_kova("build", src, "--opt=0", "--coro-mode=stackless", "-o", exe)
        run = subprocess.run([str(exe)], cwd=self.tmp, env=self.env, capture_output=True, timeout=60)
        self.assertEqual(run.returncode, 42)

    def test_no_suspend_diag_rejects_non_local_indirect_call(self):
        """E0971 still fires when a `@no_suspend` function calls a non-local suspending callback."""
        src = self.write("diag_e0971.kova", """package diag_e0971
pub struct Hooks {
    pub on_io: fn() -> i64,
}

@no_suspend
pub fn bad(hooks: Hooks) -> i64 {
    return hooks.on_io()
}
""")
        proc = self.run_kova("check", src, expected=1)
        combined = proc.stdout + proc.stderr
        self.assertTrue(
            "E0971" in combined or "E0220" in combined,
            f"expected suspend violation diagnostic for hooks.on_io(), got:\n{combined}",
        )


if __name__ == "__main__":
    unittest.main()
