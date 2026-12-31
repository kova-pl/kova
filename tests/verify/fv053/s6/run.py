"""Build and independently check FV-S6 sidecars with KOVA_BIN and Z3."""
import concurrent.futures
import ctypes
import json
import os
from pathlib import Path
import struct
import sys
import subprocess
import tempfile
import unittest

KOVA = Path(os.environ["KOVA_BIN"]).resolve()
SOURCE = """package sample
@ensures(result == 0)
pub fn safe(x: i64) -> i64 { return x - x }
@ensures(result == 0)
pub fn other(y: i64) -> i64 { return y - y }
fn main() {}
"""


def digest(data):
    try:
        from blake3 import blake3
    except ImportError:
        # A compiler-only build can use the runtime next to its bootstrap RSP.
        root = Path(os.environ.get("KOVA_BACKEND_RSP", KOVA)).parent
        lib = next(root.glob("libkova_rt.*dylib"), root / "libkova_rt.so")
        function = ctypes.CDLL(str(lib)).kova_rt_blake3_hash
        function.argtypes = [ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p]
        out = ctypes.create_string_buffer(32)
        assert function(data, len(data), out) == 0
        return out.raw.hex()
    return blake3(data).hexdigest()


def framed(*fields):
    return digest("".join(f"{len(s.encode())}:{s}" for s in fields).encode())


def canonical(doc):
    return json.dumps(doc, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


class SidecarTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "sample.kova"
        self.source.write_text(SOURCE)

    def build(self, name, count, *options):
        out = self.root / name
        result = subprocess.run(
            [KOVA, "build", "--prove-stats", "--use-verified-facts=live",
             *options, "--opt=0", "-o", out, self.source],
            capture_output=True, text=True, timeout=240,
            env=dict(os.environ, KOVA_VERIFY_CACHE_DIR=str(self.root / "proofs"),
                     KOVA_GLOBAL_CACHE_DIR=str(self.root / "cache")))
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn(f"pco-stats: elided={count}\n", result.stderr)
        self.assertIn(f"prove-stats: traps_eliminated={count} ", result.stderr)
        raw = Path(str(out) + ".kova.opt-evidence.json").read_text()
        doc = json.loads(raw)
        self.assertEqual(raw, canonical(doc) + "\n")
        self.assertEqual(doc["schema"], "kova.optimization-evidence.v1")
        self.assertEqual(doc.pop("manifest_digest"), framed(doc["schema"], canonical(doc)))
        self.assertEqual(doc["artifact_digest"], digest(out.read_bytes()))
        self.assertEqual(doc["code_epoch"], framed("kova.code-epoch.v1", doc["build_id"],
                         doc["artifact_digest"], doc["plan_digest"], doc["codegen_config_digest"]))
        self.assertEqual(len(doc["phase_digests"]), 6)
        for key in ("removed_count", "validated_count", "reconciled"):
            self.assertEqual(doc[key], count)
        for key in ("orphan_removed_checks", "duplicate_authorities", "stale_authorities",
                    "quarantined_authorities", "uncovered_authorized_removals"):
            self.assertEqual(doc[key], 0)
        fields = ("concrete_fn_id", "operation_id", "emitted_operation_id", "original_check", "backend")
        keys = [tuple(row[k] for k in fields) for row in doc["rows"]]
        self.assertEqual(doc["proof_snapshot_digest"], framed(*(
            row[key] for row in doc["rows"]
            for key in ("site_key", "proof_vc_key", "entry_authority_digest"))))
        self.assertEqual(len(keys), count)
        self.assertEqual(keys, sorted(set(keys)))
        for row in doc["rows"]:
            self.assertEqual(row["code_epoch"], doc["code_epoch"])
            self.assertEqual(row["build_id"], doc["build_id"])
            self.assertEqual(row["tv_coverage"], "validated")
            self.assertEqual(row["justification_kind"], "VerifiedVC")
            self.assertEqual(row["original_check"], "NO_OVERFLOW")
            self.assertNotEqual(row["original_pod_digest"], row["transformed_pod_digest"])
            for key in ("validation_receipt_digest", "proof_vc_key", "entry_authority_digest"):
                self.assertRegex(row[key], r"^[a-f0-9]{64}$")
        self.assertEqual(doc["coverage"]["linked_image"], "uncovered")
        return doc, result.stderr

    def test_ir_replay_and_siblings(self):
        first, _ = self.build("sample.ll", 2, "--emit-llvm")
        self.assertEqual(first["build_id"], "blake3:" + first["artifact_digest"])
        self.assertEqual(first["coverage"]["lowered_llvm_ir"], "validated")
        self.assertEqual(self.build("sample.ll", 2, "--emit-llvm")[0], first)
        self.source.write_text(SOURCE.replace("x - x", "x - 1"))
        second, _ = self.build("sample.ll", 1, "--emit-llvm")
        self.assertNotEqual(first["code_epoch"], second["code_epoch"])
        self.assertIn("other", second["rows"][0]["backend_location"])
        self.assertIn("llvm.ssub.with.overflow", (self.root / "sample.ll").read_text())

    def test_suspended_update_and_index(self):
        self.source.write_text("""package sample
extern "C" fn keel_coro_yield()
pub fn step(mut xs: []mut i64, n: i64) -> i64 {
    let mut i = n
    xs[i] = 7
    let x = xs[i]
    unsafe { keel_coro_yield() }
    i += 1
    return i + x
}
fn main() {}
""")
        self.build("resume.ll", 0, "--emit-llvm")
        self.assertIn("$sl_resume", (self.root / "resume.ll").read_text())
        # Constant folding leaves no SSA operation to validate. Re-run the
        # entire package checked, including the mandatory coroutine split.
        self.source.write_text(self.source.read_text() + "pub fn folded() -> i32 { return 1 + 2 }\n")
        path = self.root / "retry.cbpir"
        _, log = self.build("retry.ll", 0, "--emit-llvm", f"--emit-cbpir={path}")
        self.assertIn("PCO: retaining checks after", log)
        retry = (self.root / "retry.ll").read_text()
        self.assertIn("$sl_resume", retry)
        self.assertIn("icmp ult i64", retry)
        self.assertIn("icmp uge i64", retry)

        # Read the v1 image handed to the bridge. The two signed additions
        # in the resume body must retain all overflow checks across retry.
        blob = path.read_bytes()

        def section(number):
            _, stride, start, count = struct.unpack_from("<IIQQ", blob, 64 + 24 * (number - 1))
            return [start + i * stride for i in range(count)]

        types, funcs, instructions = section(3), section(7), section(10)
        adds = []
        for pod in section(8):
            fid, _, _, start, count = struct.unpack_from("<5I", blob, pod)
            flags, = struct.unpack_from("<I", blob, funcs[fid] + 32)
            if not flags & 0x00200000:  # CBPIR_FN_SL_ENTRY
                continue
            for at in instructions[start:start + count]:
                opcode, flags, _, tid = struct.unpack_from("<HHII", blob, at)
                if opcode == 7 and blob[types[tid]] == 6:  # ADD on I64
                    adds.append(flags & 0x0203)  # NO_OVERFLOW, NSW, NUW
        self.assertEqual(adds, [0, 0])

    def test_checked_retry(self):
        self.source.write_text("package sample\npub fn folded() -> i32 { return 1 + 2 }\nfn main() {}\n")
        doc, log = self.build("fold.ll", 0, "--emit-llvm")
        self.assertIn("PCO: retaining checks after", log)
        self.assertEqual(doc["coverage"]["lowered_llvm_ir"], "uncovered")

    def test_concurrent_publication(self):
        out = self.root / "shared.ll"

        def publish(name):
            src = self.root / f"{name}.kova"
            src.write_text(SOURCE.replace("safe", name))
            result = subprocess.run(
                [KOVA, "build", "--use-verified-facts=live", "--emit-llvm",
                 "--opt=0", "-o", out, src], capture_output=True, timeout=240,
                env=dict(os.environ, KOVA_GLOBAL_CACHE_DIR=str(self.root / name)))
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])

        names = ("first_candidate", "second_candidate")
        with concurrent.futures.ThreadPoolExecutor(2) as workers:
            list(workers.map(publish, names))
        doc = json.loads(Path(str(out) + ".kova.opt-evidence.json").read_text())
        self.assertEqual(doc["artifact_digest"], digest(out.read_bytes()))
        for name in names:
            self.assertEqual(name in out.read_text(),
                             any(name in row["backend_location"] for row in doc["rows"]))

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "POSIX rename interposition")
    def test_publication_rollback(self):
        shim = self.root / "publication_fault.so"
        mac = sys.platform == "darwin"
        subprocess.run(["cc", "-dynamiclib" if mac else "-shared", "-fPIC",
                        Path(__file__).with_name("publication_fault.c"), "-o", shim,
                        *([] if mac else ["-ldl"])], check=True, capture_output=True, timeout=240)
        suffix = ".kova.opt-evidence.json"
        for mode, existing in (("artifact", True), ("evidence", True), ("evidence", False)):
            with self.subTest(failure=mode, prior_pair=existing):
                out = self.root / f"{mode}-{existing}.ll"
                sidecar = Path(str(out) + suffix)
                if existing:
                    self.build(out.name, 2, "--emit-llvm")
                    original = (out.read_bytes(), sidecar.read_bytes())
                    inodes = (out.stat().st_ino, sidecar.stat().st_ino)
                self.source.write_text(SOURCE.replace("safe", "changed"))
                marker = self.root / f"marker-{mode}-{existing}"
                target = out.name if mode == "artifact" else sidecar.name
                env = dict(os.environ, KOVA_TEST_FAIL_RENAME=target,
                           KOVA_TEST_PARENT=str(os.getpid()), KOVA_TEST_MARKER=str(marker),
                           KOVA_VERIFY_CACHE_DIR=str(self.root / "proofs"),
                           KOVA_GLOBAL_CACHE_DIR=str(self.root / f"fault-cache-{mode}-{existing}"))
                env["DYLD_INSERT_LIBRARIES" if mac else "LD_PRELOAD"] = str(shim)
                result = subprocess.run(
                    [KOVA, "build", "--use-verified-facts=live", "--emit-llvm", "--opt=0",
                     "-o", out, self.source], capture_output=True, text=True, timeout=240, env=env)
                self.assertTrue(marker.exists(), result.stderr[-2000:])
                self.assertNotEqual(result.returncode, 0, result.stderr)
                if existing:
                    self.assertEqual((out.read_bytes(), sidecar.read_bytes()), original)
                    self.assertEqual((out.stat().st_ino, sidecar.stat().st_ino), inodes)
                else:
                    self.assertFalse(out.exists())
                    self.assertFalse(sidecar.exists())
                self.source.write_text(SOURCE)

        for mode in ("artifact", "evidence"):
            with self.subTest(bundle_failure=mode):
                self.source.write_text("package sample\nfn main() {}\n")
                out = self.root / f"bundle-{mode}"
                sidecar = Path(str(out) + suffix)
                command = [KOVA, "build", "--target=wasm32-unknown-unknown", "--release",
                           "--wasm-chunks=layered", "-o", out, self.source]
                env = dict(os.environ, KOVA_GLOBAL_CACHE_DIR=str(self.root / f"bundle-cache-{mode}"))
                initial = subprocess.run(command, capture_output=True, text=True, timeout=240, env=env)
                self.assertEqual(initial.returncode, 0, initial.stderr[-2000:])
                original = {p.name: p.read_bytes() for p in out.iterdir()}
                original_sidecar = sidecar.read_bytes()
                inodes = (out.stat().st_ino, sidecar.stat().st_ino)
                self.source.write_text("package sample\npub fn changed() -> i32 { return 42 }\nfn main() {}\n")
                marker = self.root / f"marker-bundle-{mode}"
                env.update(KOVA_TEST_FAIL_RENAME=out.name if mode == "artifact" else sidecar.name,
                           KOVA_TEST_PARENT=str(os.getpid()), KOVA_TEST_MARKER=str(marker))
                env["DYLD_INSERT_LIBRARIES" if mac else "LD_PRELOAD"] = str(shim)
                result = subprocess.run(command, capture_output=True, text=True, timeout=240, env=env)
                self.assertTrue(marker.exists(), result.stderr[-2000:])
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()}, original)
                self.assertEqual(sidecar.read_bytes(), original_sidecar)
                self.assertEqual((out.stat().st_ino, sidecar.stat().st_ino), inodes)

    def test_layered_release(self):
        self.source.write_text("package sample\nfn main() {}\n")
        out = self.root / "bundle"
        result = subprocess.run(
            [KOVA, "build", "--target=wasm32-unknown-unknown", "--release",
             "--wasm-chunks=layered", "-o", out, self.source],
            capture_output=True, text=True, timeout=240,
            env=dict(os.environ, KOVA_GLOBAL_CACHE_DIR=str(self.root / "cache")))
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        doc = json.loads(Path(str(out) + ".kova.opt-evidence.json").read_text())
        members = sorted(p for p in out.iterdir() if p.name != "importmap.json")
        self.assertTrue(any(p.suffix == ".wasm" for p in members))
        expected = framed("kova.wasm-bundle.v1", digest((out / "importmap.json").read_bytes()),
                          *(field for p in members for field in (p.name, digest(p.read_bytes()))))
        self.assertEqual(doc["artifact_digest"], expected)
        self.assertEqual(doc["build_id"], "blake3:" + expected)

    def test_linked_file(self):
        doc, _ = self.build("sample", 2, "--release")
        self.assertTrue(doc["build_id"])
        subprocess.run([self.root / "sample"], check=True, timeout=240)

    def test_direct_run_retries_without_native_coverage(self):
        result = subprocess.run(
            [KOVA, "run", "--backend=direct-strict", "--use-verified-facts=live",
             "--opt=0", self.source], capture_output=True, text=True, timeout=240,
            env=dict(os.environ, KOVA_GLOBAL_CACHE_DIR=str(self.root / "cache")))
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn("retaining checks after native object coverage unavailable", result.stderr)

    def test_diagnostic_ir_with_direct_object(self):
        doc, _ = self.build("combined.o", 2, "--backend=direct-strict", "--emit-llvm", "--emit-obj")
        self.assertEqual(doc["coverage"]["object"], "validated")
        self.assertEqual(doc["coverage"]["lowered_llvm_ir"], "uncovered")

    def test_direct_object(self):
        doc, _ = self.build("sample.o", 2, "--backend=direct-strict", "--emit-obj")
        self.assertEqual(doc["coverage"]["object"], "validated")
        self.assertEqual(doc["object_digests"], [doc["artifact_digest"]])
        self.assertTrue(all(row["backend"] == "direct" for row in doc["rows"]))
        obj = bytearray((self.root / "sample.o").read_bytes())
        row = doc["rows"][0]
        symbol, section, function, registers, start, end = row["backend_location"].split("/")
        arm = doc["target_triple"].startswith(("aarch64", "arm64"))
        # Flip Rm or ModRM.reg while preserving the opcode.
        obj[int(start) + 2] ^= 1 if arm else 8
        (self.root / "tampered.o").write_bytes(obj)
        result = subprocess.run(
            [KOVA, "test", Path(__file__).with_name("receipt_test.kova")],
            capture_output=True, text=True, timeout=240,
            env=dict(os.environ, KOVA_RECEIPT_ROOT=str(self.root),
                     KOVA_RECEIPT_ARCH="aarch64" if arm else "x86_64",
                     KOVA_RECEIPT_ID=row["operation_id"], KOVA_RECEIPT_SYMBOL=symbol,
                     KOVA_RECEIPT_FUNCTION=function, KOVA_RECEIPT_REGISTERS=registers,
                     KOVA_RECEIPT_SECTION=section, KOVA_RECEIPT_START=start, KOVA_RECEIPT_END=end))
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr)[-2000:])


if __name__ == "__main__":
    unittest.main()
