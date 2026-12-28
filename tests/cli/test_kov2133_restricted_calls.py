"""Cross-check checked and built CBPIR. Only execute the known safe fixtures."""
import copy
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "tests/fixtures/manager_flow/restricted"
KOVA = Path(sys.argv[1]).resolve() if __name__ == "__main__" else None
ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KOVA_STD_DIR=str(ROOT / "std"),
           KEEL_SOURCE_ROOT=str(ROOT), KEEL_STD_DIR=str(ROOT / "std"),
           KOVA_CLEANUP_VERIFY="1", KOVA_NO_CACHE="1")
DENIED = (
    """import std.mem.{MemPolicy}
struct Wrong {}
impl MemPolicy for Wrong {
    pub fn admit(self, size: i64, align: i64) -> bool { return true }
    pub fn record(self, size: i64, align: i64, success: i64) -> void {}
}""",
    "import std.mem.{MemManager}\nfn bad(m: dyn MemManager) { m.reset() }",
    "import std.mem as mem\ntype Alias = mem.PoolMgr\nfn bad(m: Alias) { m.destroy() }",
    "import std.mem.{custom_mem_alloc}\nfn bad() { unsafe { let f = custom_mem_alloc } }",
    "fn bad(x: MaybeUninit[i64]) -> i64 { return unsafe { x.assume_init() } }",
    "fn bad[T](s: []T) -> *const T { return s.as_ptr() }\n"
    "fn use_slot(s: []MaybeUninit[i64]) { let _ = bad[MaybeUninit[i64]](s) }",
)


def invoke(root, *args, error=None, env=ENV):
    proc = subprocess.run(args, cwd=root, env=env, timeout=150, text=True, capture_output=True)
    log = proc.stdout + proc.stderr
    ok = proc.returncode == 0 if error is None else proc.returncode > 0 and error in log
    if not ok:
        raise AssertionError((root.name, args, error, proc.returncode, log[-3000:]))
    return proc.stdout


def parity(root, backend, opt, *libs):
    flags = [f"--backend={backend}", f"--opt={opt}"]
    exe = root / "client.exe"
    exe.unlink(missing_ok=True)
    invoke(root, KOVA, "check", "main.kova", *flags, "--emit-cbpir=check.cb")
    invoke(root, KOVA, "build", "main.kova", *flags, "--emit-cbpir=build.cb", *libs, "-o", exe)
    a, b = [(root / name).read_bytes() for name in ("check.cb", "build.cb")]
    if not a.startswith(b"CBPR") or a != b:
        pos = next((i for i, pair in enumerate(zip(a, b)) if pair[0] != pair[1]), min(len(a), len(b)))
        raise AssertionError((root.name, flags, libs, "first CBPIR mismatch", pos,
                              a[pos:pos+24].hex(), b[pos:pos+24].hex()))
    assert invoke(root, exe).strip() == "42"
    return a


def publish(root, name, backend, opt):
    src = root / (name + ".kova")
    raw = invoke(root, KOVA, "check", src, "--emit-bmeta")
    summary = json.loads(raw)["summary"]
    [fn] = summary["fns"]
    row = fn["restricted_call"]
    for field in ("params", "modes", "return", "scoped_mut_cb_mask", "effects_of_mask", "decl_effects"):
        assert row[field] == fn[field]
    assert row["params"] == ["i64"] and row["modes"] == ["borrow"] and row["return"] == "i64"
    assert row["instance"] == summary["package_instance"]
    assert row["callback"] == "unknown" and row["cleanup"] == "original_domain"
    assert row["projection_v5"] == [name, fn["name"], [0], 0, None, None, None, None,
                                    None, None, None, 159]
    assert "Lease" not in raw and "Gate" not in raw
    invoke(root, KOVA, "build", src, "--emit-obj", f"--backend={backend}", f"--opt={opt}",
           f"--emit-cbpir={name}.cb", "-o", name + ".o")
    ir = (root / (name + ".cb")).read_bytes()
    assert row["target"].encode() in ir
    if name == "provider":
        assert b"Lease.drop" in ir and b"PoolMgr.free_slot" in ir
    if backend == "llvm" and opt == 0:
        warm = dict(ENV, KOVA_NO_CACHE="0", KOVA_GLOBAL_CACHE_DIR=str(root / "cache"),
                    KEEL_GLOBAL_CACHE_DIR=str(root / "cache"))
        invoke(root, KOVA, "build", src, "--emit-obj", "-o", "warm.o", env=warm)
        assert json.loads(invoke(root, KOVA, "check", src, "--emit-bmeta", env=warm)) == json.loads(raw)
    src.unlink()
    (root / (name + ".bmeta")).write_text(raw)
    return row


def reject(root, reason, backend):
    exe = root / "illegal.exe"
    for mode in ("check", "build"):
        flags = ["-o", exe] if mode == "build" else []
        invoke(root, KOVA, mode, "main.kova", f"--backend={backend}", *flags, error=reason)
        assert not exe.exists()


def corrupt(root, backend):
    path = root / "provider.bmeta"
    raw = path.read_text()
    original = json.loads(raw)
    path.write_text(json.dumps({"schema_version": 1, "declarations": original["declarations"]}))
    reject(root, "rebuild", backend)
    docs = [original]
    for old, new in (("arg0: i64", "arg0: f64"), ("arg0:", "move arg0:"),
                     ("arg0:", "mut arg0:"), ("-> i64", "-> f64"),
                     ("pub extern", "@no_io\npub extern")):
        doc = copy.deepcopy(original)
        assert old in doc["declarations"]
        doc["declarations"] = doc["declarations"].replace(old, new, 1)
        docs.append(doc)
    for key, value in (("target", "other"), ("instance", "0" * 64), ("callback", "zero_cost"),
                       ("cleanup", "early_release"), ("entry", "direct"), ("missing", None),
                       ("movable", True), ("migratable", True), (6, 0), (8, 0), (10, 0)):
        doc = copy.deepcopy(original)
        fn = doc["summary"]["fns"][0]
        if key == "missing":
            del fn["restricted_call"]
        elif isinstance(key, int):
            fn["restricted_call"]["projection_v5"][key] = value
        else:
            fn["restricted_call"][key] = value
        docs.append(doc)
    # Recompute the envelope using Kova's own BLAKE3 so each negative
    # reaches the independent consumer contract check. No candidate is run.
    helper = root / "digest"
    helper.mkdir()
    (helper / "mod.kova").write_text(
        'Mod { name: "digest", paths: ["."], allow_experimental: ["std.crypto"] }\n')
    body = ['package digest', 'import std.crypto.{blake3_hex}', 'fn main() -> i64 {']
    for doc in docs:
        summary = json.dumps(doc["summary"], sort_keys=True, separators=(",", ":"))
        body.append('println(blake3_hex("kova.public.v1\\n" + blake3_hex(' +
                    json.dumps(doc["declarations"]) + ') + "\\n" + ' + json.dumps(summary) + '))')
    (helper / "main.kova").write_text("\n".join(body + ["return 0", "}"]))
    hashes = invoke(helper, KOVA, "run", "--opt=0", "main.kova").splitlines()
    assert len(hashes) == len(docs) and hashes[0] == original["digest"]
    for doc, digest in zip(docs[1:], hashes[1:]):
        doc["digest"] = digest
        path.write_text(json.dumps(doc))
        reject(root, "restricted call contract mismatch", backend)
    path.write_text(raw)


def exercise(root, backend, opt):
    shutil.copytree(FIX, root)
    sync = ROOT / "tests/stage1_conformance/kov2133_function_value_test.kova"
    invoke(root, KOVA, "build", sync, f"--backend={backend}", f"--opt={opt}", "-o", "sync.exe")
    invoke(root, root / "sync.exe")
    parity(root, backend, opt)
    provider = publish(root, "provider", backend, opt)
    link = "--link-lib=provider.o"
    mixed = parity(root, backend, opt, link)
    assert provider["entry"] == "resumable" and (provider["target"] + "$sl_init").encode() in mixed
    relay = publish(root, "relay", backend, opt)
    client = parity(root, backend, opt, "--link-lib=relay.o", link)
    assert relay["target"].encode() in client
    if opt == 0:
        corrupt(root, backend)
        # A different valid producer has identical declarations but different code.
        other = root / "other"
        other.mkdir()
        (other / "provider.kova").write_text((FIX / "provider.kova").read_text().replace(
            "return x + offset", "return x + offset + 1"))
        publish(other, "provider", backend, opt)
        invoke(root, KOVA, "build", "main.kova", f"--backend={backend}", "--link-lib=relay.o",
               "--link-lib=other/provider.o", "-o", "wrong.exe", error=provider["target"])
        assert not (root / "wrong.exe").exists()
        shutil.copy(other / "provider.bmeta", root)
        reject(root, "identity mismatch", backend)


def trait_origins(root, backend, opt):
    # Both generic providers import a different trait at local ID zero.
    # The consumer must resolve each call using its own trait table.
    root.mkdir()
    (root / "keys.kova").write_text("""package keys
pub trait Key { fn value(self) -> i64 }
""")
    (root / "other.kova").write_text("""package other
pub trait Other { fn unrelated(self) -> i64 }
""")
    (root / "generic.kova").write_text("""package generic
import keys
pub struct Reader[T] { pub k: T }
impl[T: Key] Reader[T] {
    pub fn read(self) -> i64 { return self.k.value() }
}
""")
    (root / "extra.kova").write_text("""package extra
import other
pub struct Box[T] { pub n: T }
impl[T: Other] Box[T] { pub fn get(self) -> i64 { return self.n.unrelated() } }
""")
    (root / "main.kova").write_text("""package main
import generic.{Reader}
import extra.{Box}
struct Item {}
impl Key for Item { pub fn value(self) -> i64 { return 42 } }
impl Other for Item { pub fn unrelated(self) -> i64 { return 0 } }
fn main() -> i64 {
    println(Reader[Item] { k: Item {} }.read() + Box[Item] { n: Item {} }.get())
    return 0
}
""")
    parity(root, backend, opt)


def diamond(root, backend, opt, cross=False):
    root.mkdir()
    flags = [f"--backend={backend}", f"--opt={opt}"]
    if cross:
        flags.append("--target=aarch64-unknown-linux-gnu")
    (root / "common.kova").write_text(
        "package common\n@inline(never)\npub fn diamond_helper(n: i64) -> i64 { return n + 1 }\n")
    sources = {
        "provider": "pub fn safe(n: i64) -> i64 { return diamond_helper(n) }\n",
        "relay": "import provider.{safe}\npub fn via(n: i64) -> i64 { return diamond_helper(safe(n)) }\n",
    }
    for name, body in sources.items():
        src = root / (name + ".kova")
        src.write_text(f"package {name}\nimport common.{{diamond_helper}}\n" + body)
        raw = invoke(root, KOVA, "check", src, *flags, "--emit-bmeta")
        obj = name + ".o"
        invoke(root, KOVA, "build", src, *flags, "--emit-obj", "-o", obj)
        src.unlink()
        (root / (name + ".bmeta")).write_text(raw)
        if backend == "direct-strict" and (cross or sys.platform == "linux"):
            target = json.loads(raw)["summary"]["fns"][0]["restricted_call"]["target"]
            reader = shutil.which("llvm-readelf") or "readelf"
            symbols = invoke(root, reader, "-Ws", obj).splitlines()
            for symbol, binding in (("kova_fn_common__diamond_helper", "LOCAL"), (target, "GLOBAL")):
                rows = [line.split() for line in symbols if line.split()[-1:] == [symbol]]
                assert len(rows) == 1 and rows[0][3:5] == ["FUNC", binding] and rows[0][6] != "UND", rows
    if cross:
        invoke(root, "ld.lld", "-r", "provider.o", "relay.o", "-o", "diamond.o")
    else:
        (root / "main.kova").write_text(
            "package main\nimport relay.{via}\nfn main() -> i64 { println(via(40)); return 0 }\n")
        parity(root, backend, opt, "--link-lib=relay.o", "--link-lib=provider.o")


def main():
    cases = [("llvm", 0), ("llvm", 2)]
    if platform.machine().lower() in ("arm64", "aarch64") and sys.platform in ("darwin", "linux"):
        cases.append(("direct-strict", 0))
    with tempfile.TemporaryDirectory(prefix="kov2133-") as tmp:
        for backend, opt in cases:
            root = Path(tmp).resolve() / (backend + str(opt))
            print(root.name, flush=True)
            exercise(root, backend, opt)
            trait_origins(root / "origins", backend, opt)
            diamond(root / "diamond", backend, opt)
            if (backend == "direct-strict" and sys.platform == "darwin" and shutil.which("ld.lld")
                    and shutil.which("llvm-objcopy") and shutil.which("llvm-readelf")):
                print("cross Linux arm64 ELF diamond", flush=True)
                diamond(root / "elf", backend, opt, cross=True)
            if opt == 0:
                probe = root / "negative"
                probe.mkdir()
                for source in DENIED:
                    (probe / "main.kova").write_text("package main\n" + source +
                                                     "\nfn main() -> i64 { return 0 }\n")
                    reject(probe, "E0223", backend)


if __name__ == "__main__":
    main()
