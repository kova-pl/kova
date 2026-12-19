"""Regression tests for overflow-safe range validation in decode_pkg_exports_sidecar_range (PR-06)."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


KOVA_HARNESS = r'''
import stage1.kova_hir_pool.{PkgExports}
import stage1.kova_query_cache.{
    decode_pkg_exports_sidecar_range,
    encode_pkg_exports_sidecar,
}
import stage1.kova_query_graph.{CguObjectHandle}
import stage1.storage.bytes.{DomainBytes}
import stage1.storage.vec.{DomainVec}

fn expect_err(
    bytes: DomainBytes,
    start: i64,
    total: i64,
    expected_msg: String,
    label: String,
) -> Result[void, String] {
    match decode_pkg_exports_sidecar_range(bytes, start, total) {
        Ok(sc) => {
            sc.destroy()
            return Err(label + ": expected Err, got Ok")
        },
        Err(msg) => {
            if msg != expected_msg {
                return Err(label + ": expected '" + expected_msg + "', got '" + msg + "'")
            }
            return Ok(void)
        },
    }
}

fn expect_ok(
    bytes: DomainBytes,
    start: i64,
    total: i64,
    expected_pkg: String,
    expected_input: u64,
    expected_exports: u64,
    expected_hir: u64,
    expected_cbpir: u64,
    label: String,
) -> Result[void, String] {
    let sc = decode_pkg_exports_sidecar_range(bytes, start, total) catch err {
        return Err(label + ": expected Ok, got Err: " + err)
    }
    defer sc.destroy()
    if sc.exports.pkg_name != expected_pkg {
        return Err(label + ": pkg_name mismatch")
    }
    if sc.input_digest != expected_input {
        return Err(label + ": input_digest mismatch")
    }
    if sc.exports_digest != expected_exports {
        return Err(label + ": exports_digest mismatch")
    }
    if sc.hir_digest != expected_hir {
        return Err(label + ": hir_digest mismatch")
    }
    if sc.cbpir_digest != expected_cbpir {
        return Err(label + ": cbpir_digest mismatch")
    }
    if sc.cgus.len() != 0 {
        return Err(label + ": expected 0 cgus")
    }
    return Ok(void)
}

fn push_padding(buf: DomainBytes, count: i64, fill: u8) -> Result[void, String] {
    let mut i: i64 = 0
    while i < count {
        buf.push_byte(fill) catch { return Err("oom pushing padding") }
        i += 1
    }
    return Ok(void)
}

fn check() -> Result[void, String] {
    let pkg_name = "r25.sidecar.range.test"
    let input_digest: u64 = 0x1122334455667788
    let hir_digest: u64 = 0x2233445566778899
    let cbpir_digest: u64 = 0x33445566778899aa

    let mut exp = PkgExports.new(pkg_name)
    defer exp.destroy()
    exp.exports_digest = exp.compute_digest()
    let expected_exports_digest = exp.exports_digest

    let cgus = DomainVec[CguObjectHandle].new()
    defer cgus.destroy()

    let sidecar = encode_pkg_exports_sidecar(
        exp,
        input_digest,
        hir_digest,
        cbpir_digest,
        cgus,
    )?
    defer sidecar.drop()

    let sidecar_len = sidecar.len()
    if sidecar_len < 48 {
        return Err("encoded sidecar unexpectedly shorter than 48 bytes")
    }

    let i64_max: i64 = 9223372036854775807
    let too_short = "cache: sidecar too short"

    // 1. start = -1 -> Err
    expect_err(sidecar, -1, sidecar_len, too_short, "start=-1")?

    // 2. total = -1 -> Err
    expect_err(sidecar, 0, -1, too_short, "total=-1")?

    // 3. total = 47 -> Err
    expect_err(sidecar, 0, 47, too_short, "total=47")?

    // 4. start = i64::MAX - 10, total = 64 -> Err, no signed overflow trap
    expect_err(sidecar, i64_max - 10, 64, too_short, "start=i64_max-10,total=64")?

    // 5. start = 1, total = i64::MAX -> Err, no signed overflow trap
    expect_err(sidecar, 1, i64_max, too_short, "start=1,total=i64_max")?

    // 6. Valid sidecar embedded in a larger buffer (prefix + sidecar + suffix)
    let prefix_len: i64 = 17
    let suffix_len: i64 = 29
    let embedded = DomainBytes.owned_with_capacity(prefix_len + sidecar_len + suffix_len) catch {
        return Err("oom allocating embedded buffer")
    }
    defer embedded.drop()
    push_padding(embedded, prefix_len, 0xaa)?
    embedded.append_bytes(sidecar) catch { return Err("oom appending sidecar to embedded") }
    push_padding(embedded, suffix_len, 0x55)?
    expect_ok(
        embedded,
        prefix_len,
        sidecar_len,
        pkg_name,
        input_digest,
        expected_exports_digest,
        hir_digest,
        cbpir_digest,
        "embedded_in_larger_buffer",
    )?

    // 7. Valid range reaching the exact end of the buffer (prefix + sidecar)
    let tail_prefix: i64 = 13
    let exact_end = DomainBytes.owned_with_capacity(tail_prefix + sidecar_len) catch {
        return Err("oom allocating exact_end buffer")
    }
    defer exact_end.drop()
    push_padding(exact_end, tail_prefix, 0xcc)?
    exact_end.append_bytes(sidecar) catch { return Err("oom appending sidecar to exact_end") }
    expect_ok(
        exact_end,
        tail_prefix,
        sidecar_len,
        pkg_name,
        input_digest,
        expected_exports_digest,
        hir_digest,
        cbpir_digest,
        "valid_range_exact_end",
    )?

    // 8. Corrupted checksum preserves original checksum error
    let tamper_idx = tail_prefix + 20
    let prev_b = exact_end.at(tamper_idx) ?? 0
    exact_end.set(tamper_idx, prev_b ^ 0xff) catch { return Err("failed to tamper byte") }
    expect_err(
        exact_end,
        tail_prefix,
        sidecar_len,
        "cache: sidecar checksum mismatch",
        "corrupted_checksum",
    )?

    return Ok(void)
}

fn main() -> i64 {
    check() catch err {
        println(err)
        return 1
    }
    println("r25_sidecar_range_ok")
    return 0
}
'''


class SidecarRangeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="kova-r25-sidecar-range-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_decode_pkg_exports_sidecar_range_bounds_and_checksum(self):
        case_dir = Path(tempfile.mkdtemp(prefix="sidecar-range-", dir=self.root))
        src = case_dir / "main.kova"
        src.write_text(KOVA_HARNESS, encoding="utf-8")
        exe_name = "sidecar_range.exe" if os.name == "nt" else "sidecar_range"
        exe = case_dir / exe_name
        cache = tempfile.mkdtemp(prefix="cache-", dir=case_dir)
        env = dict(
            os.environ,
            KEEL_SOURCE_ROOT=str(ROOT),
            KOVA_GLOBAL_CACHE_DIR=cache,
            KEEL_GLOBAL_CACHE_DIR=cache,
            KOVA_LOCAL_CACHE_DIR=cache,
            KEEL_LOCAL_CACHE_DIR=cache,
        )
        build = subprocess.run(
            [str(KOVA), "build", "--opt=0", str(src), "-o", str(exe), f"--global-cache-dir={cache}"],
            capture_output=True,
            text=True,
            env=env,
            timeout=240,
        )
        self.assertEqual(
            build.returncode,
            0,
            f"build failed:\nstdout:\n{build.stdout}\nstderr:\n{build.stderr}",
        )
        run = subprocess.run([str(exe)], capture_output=True, text=True, timeout=120)
        self.assertEqual(
            run.returncode,
            0,
            f"harness failed:\nstdout:\n{run.stdout}\nstderr:\n{run.stderr}",
        )
        self.assertEqual(run.stdout.replace("\r\n", "\n").strip(), "r25_sidecar_range_ok")


if __name__ == "__main__":
    unittest.main()
