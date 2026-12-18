"""Run sanitized serde tests and optionally benchmark isolated cold builds."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
STD = HERE.parents[1] / "std"


def fixture(multi):
    lines = ["import kv", "import std.serde"] if multi else ["import std.json"]
    for i in range(20):
        if not multi:
            lines.append("@derive(Json)")
        lines.append(f"pub struct Row{i} {{ pub id: i64, pub label: String }}")
    lines.append("fn main() {")
    for i in range(20):
        row = f"Row{i}"
        value = f'{row} {{ id: {i}, label: "row" }}'
        if multi:
            for writer, reader, output in [
                ("JsonEncoder", "JsonDecoder", "finish()"),
                ("KvWriter", "KvReader", "output"),
            ]:
                lines.append(f"""{{
    let mut enc = {writer}.new()
    serialize_value[{row}, {writer}]({value}, mut enc) catch {{ assert(false) }}
    let dec = {reader}.open(enc.{output})
    let obj = deserialize_value[{row}, {reader}](dec) catch {{ assert(false); return }}
    assert_eq(obj.id, {i})
}}""")
        else:
            lines.append(f"""let v{i} = {value}
    let obj{i} = {row}.from_json(v{i}.to_json()) catch {{ assert(false); return }}
    assert_eq(obj{i}.id, {i})""")
    return "\n".join(lines + ["}"])


def run(tmp, compiler, bench):
    # Bundled annotations require the executable itself to be in this checkout.
    kova = tmp / "kova"
    shutil.copy2(compiler, kova)
    for lib in [*compiler.parent.glob("lib*.a"), compiler.parent / "kova_rt"]:
        if lib.exists():
            (tmp / lib.name).symlink_to(lib)

    def invoke(*args, std=STD):
        with tempfile.TemporaryFile() as log:
            result = subprocess.run(args, stdout=log, stderr=subprocess.STDOUT,
                                    env=dict(os.environ, KOVA_STD_DIR=str(std)), timeout=280)
            log.seek(0)
            output = log.read().decode(errors="replace")
            if result.returncode:
                raise SystemExit("\n".join(output.splitlines()[-80:]))
            return output

    for src in (STD / "serde").glob("*.kova"):
        if re.search(r"(?m)^\s*import\s+(x|compiler)\.", src.read_text()):
            raise SystemExit(f"forbidden dependency in {src}")
    for src in sorted(HERE.glob("*_test.kova")):
        report = json.loads(invoke(kova, "test", "--json", "--sanitize=mem",
                                   "--track-alloc=all", src))
        count = report["data"]["output"].count("[PASS]")
        if not report["success"] or not count or report["data"]["stderr"]:
            raise SystemExit(str(report))
        print("PASS", src.name, count, flush=True)
    if not bench:
        return

    shutil.copy2(HERE / "kv.kova", tmp)
    src = tmp / "main.kova"
    binary = tmp / "app"

    def build(source, std=STD):
        src.write_text(source)
        binary.unlink(missing_ok=True)
        cache = tempfile.mkdtemp(dir=tmp)
        start = time.monotonic()
        invoke(kova, "build", src, "-o", binary, "--global-cache-dir", cache, std=std)
        elapsed = time.monotonic() - start
        invoke(binary)
        return elapsed, binary.stat().st_size

    baseline = tmp / "std"
    baseline.mkdir()
    for item in STD.iterdir():
        if item.name != "serde":
            (baseline / item.name).symlink_to(item)
    hello = 'fn main() { println("Hello World") }\n'
    before = build(hello, baseline)[1]
    after = build(hello)[1]
    print(f"Hello {before} -> {after} ({after-before:+d} B)", flush=True)
    if before != after:
        raise SystemExit("Hello World size changed")
    times = {False: [], True: []}
    for iteration in range(3):
        for multi in (False, True) if iteration % 2 == 0 else (True, False):
            times[multi].append(build(fixture(multi))[0])
    for multi, samples in times.items():
        print("20 structs", "serde JSON+KV" if multi else "derive JSON",
              [round(t, 3) for t in samples], "seconds")
    base, both = [statistics.median(samples) for samples in times.values()]
    print(f"Overhead {both-base:+.3f}s ({100*(both/base-1):+.1f}%)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--bench", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(dir=HERE) as directory:
        run(Path(directory), args.compiler.resolve(), args.bench)
