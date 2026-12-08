#!/usr/bin/env python3
"""Build, verify, measure, and publish the B9 benchmark suite."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import html
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile


SUITE = Path(__file__).resolve().parent
REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT = REPO_ROOT
CHROME_MAC = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
LOADER = ROOT / "std/wasm/loader/keel-ui-resume.mjs"
SSR_ROWS = 1000
OPERATIONS = ("create", "update", "swap", "select", "clear")
SSR_OUTPUT_STORAGE = {
    "keel": "reused",
    "go_template": "fresh",
    "go_builder": "fresh",
    "rust": "reused",
    "node": "fresh",
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def build_directories():
    directories = [REPO_ROOT / "build", REPO_ROOT / "build/macos-arm64-release"]
    external_root = os.environ.get("KOVA_ROOT") or os.environ.get("KEEL_ROOT")
    if external_root:
        root = Path(external_root).expanduser()
        directories.extend((root / "build", root / "build/macos-arm64-release"))
    return tuple(directories)


def compiler_candidates():
    candidates = []
    kova_bin = os.environ.get("KOVA_BIN")
    if kova_bin:
        candidates.append(Path(kova_bin).expanduser())
    roots = [REPO_ROOT]
    external_root = os.environ.get("KOVA_ROOT") or os.environ.get("KEEL_ROOT")
    if external_root:
        roots.append(Path(external_root).expanduser())
    for root in roots:
        candidates.extend((
            root / "build/kova",
            root / "build/macos-arm64-release/kova",
            root / "build/keelc",
            root / "build/macos-arm64-release/keelc",
        ))
    return tuple(candidates)


def positive_int(value):
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("round count must be positive")
    return parsed


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keelc", type=Path, help="path to prebuilt keelc (default: auto-detect)")
    parser.add_argument("--rounds", type=positive_int, default=3, help="measured rounds (default: 3)")
    parser.add_argument("--smoke", action="store_true", help="run one measured round with reduced iterations")
    parser.add_argument("--verify-sync", action="store_true", help="verify the existing report pair and exit")
    parser.add_argument("--out-dir", type=Path, default=SUITE, help="directory for results.json and results.md")
    return parser.parse_args(argv)


def command(args, *, cwd=ROOT, env=None, timeout=30):
    with subprocess.Popen(args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
    if process.returncode:
        diagnostic = (stderr + b"\n" + stdout).decode(errors="replace").strip()
        raise ValueError(f"{args[0]} exited {process.returncode}\n{diagnostic}")
    return stdout, stderr


def value(*args, **kwargs):
    return command(args, **kwargs)[0].decode().strip()


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def file_sha(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def find_keelc(explicit):
    candidates = compiler_candidates()
    if explicit is None:
        explicit = next((path for path in candidates if path.is_file() and os.access(path, os.X_OK)), None)
    require(explicit is not None and explicit.is_file() and os.access(explicit, os.X_OK),
            f"no executable prebuilt keelc found ({explicit or 'use --keelc'})")
    return explicit.resolve()


def find_tools(keelc):
    tools = {"keelc": keelc}
    for name in ("clang++", "go", "rustc", "node"):
        path = shutil.which(name)
        require(path is not None, f"missing toolchain executable {name}")
        tools[name] = path
    chrome = CHROME_MAC if CHROME_MAC.is_file() else next(
        (path for name in ("google-chrome", "chromium", "chromium-browser") if (path := shutil.which(name))), None)
    require(chrome is not None, "could not find headless Chrome")
    tools["chrome"] = chrome
    return tools


def prebuilt_inputs(keelc):
    compiler_dir = keelc.parent
    archive = next((path for path in (compiler_dir.parent / "lib/libkeel_rt.a",
                                     compiler_dir / "libkeel_rt.a") if path.is_file()), None)
    require(archive is not None, f"libkeel_rt.a is missing beside {keelc}")
    inputs = {"keelc": keelc, "libkeel_rt": archive}
    directories = (compiler_dir, compiler_dir.parent / "lib", *build_directories())
    for directory in directories:
        libraries = {name: directory / f"{name}.a" for name in ("libkeel_view_backend", "libkeel_common")}
        if all(path.is_file() for path in libraries.values()):
            inputs.update(libraries)
            break
    return inputs


def source_sha():
    digest = hashlib.sha256()
    paths = sorted(path for path in SUITE.rglob("*")
                   if path.suffix in {".py", ".mjs", ".go", ".rs", ".cpp", ".html", ".keel", ".md"}
                   and path.name != "results.md" and path.is_file())
    paths.extend(sorted((ROOT / "src/view_backend").glob("*.[ch]*")))
    paths.extend(sorted((ROOT / "include/keel/view_backend").glob("*.hpp")))
    paths.extend([LOADER, ROOT / "runtime/abi/include/keel/runtime/rt_types.h", ROOT / "include/keel/common/sha256.hpp"])
    for path in paths:
        digest.update(str(path.relative_to(ROOT)).encode() + b"\0")
        digest.update(bytes.fromhex(file_sha(path)))
    return digest.hexdigest()


def benchmark_env(work):
    return {
        **os.environ,
        "TMPDIR": str(work),
        "TMP": str(work),
        "TEMP": str(work),
        "KEEL_GLOBAL_CACHE_DIR": str(work / "keel-cas"),
        "KEEL_LOCAL_CACHE_DIR": str(work / "keel-local"),
        "GOPATH": str(work / "go"),
        "GOCACHE": str(work / "go-cache"),
        "GOMODCACHE": str(work / "go-mod-cache"),
        "GOTOOLCHAIN": "local",
        "GOENV": "off",
        "GO111MODULE": "off",
        "GOWORK": "off",
        "GOFLAGS": "",
        "GOPROXY": "off",
        "GOSUMDB": "off",
        "CGO_ENABLED": "0",
    }


def provenance(tools, inputs, work, env, rounds, warmup, smoke):
    toolchains = {
        name: {"path": str(executable),
               "version": value(executable, "version" if name == "go" else "--version", cwd=work, env=env)}
        for name, executable in tools.items()
    }
    node_version = toolchains["node"]["version"]
    require(re.match(r"v(\d+)\.", node_version) and int(node_version[1:].split(".")[0]) >= 26,
            f"Node.js v26 or later is required, found {node_version}")
    toolchains["python"] = {"path": sys.executable, "version": platform.python_version()}
    if platform.system() == "Darwin":
        cpu = value("sysctl", "-n", "machdep.cpu.brand_string")
        memory = int(value("sysctl", "-n", "hw.memsize"))
    else:
        cpuinfo = Path("/proc/cpuinfo").read_text()
        model = re.search(r"^model name\s*:\s*(.+)", cpuinfo, re.M)
        cpu = model[1] if model else platform.machine()
        memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    return {
        "git_head_sha": value("git", "rev-parse", "HEAD"),
        "git_dirty": bool(value("git", "status", "--porcelain", "--untracked-files=normal")),
        **{f"{name}_sha256": file_sha(path) for name, path in inputs.items()},
        "platform": platform.platform(),
        "cpu": cpu,
        "logical_cpus": os.cpu_count(),
        "memory_bytes": memory,
        "rounds": rounds,
        "warmup": warmup,
        "smoke": smoke,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "suite_sources_sha256": source_sha(),
        "resume_loader_sha256": file_sha(LOADER),
        "load_average_start": list(os.getloadavg()),
        "toolchains": toolchains,
    }


def summary(values):
    return {"median": statistics.median(values), "min": min(values), "max": max(values), "rounds": values}


def summarize_rounds(rounds):
    return {metric: summary([row[metric] for row in rounds]) for metric in rounds[0]}


def expected_table(keyed):
    parts = ["<table><tbody><!--k:10-->"]
    for row in range(1001, 1001 + SSR_ROWS):
        key = str(row)
        value = key + " <script>&\"'"
        if keyed:
            parts.append(f"<!--keel-row:{key.encode().hex()}-->")
        attr = html.escape(value, quote=True).replace("&#x27;", "&#39;")
        text = html.escape(value, quote=False)
        parts.append(f'<tr><!--k:21--><td data-keel-node="21" aria-label="{attr}">'
                     f'<!--k:21-->{text}<!--/k:21--></td><!--/k:21--></tr>')
        if keyed:
            parts.append("<!--/keel-row-->")
    parts.append("<!--/k:10--></tbody></table>")
    return "".join(parts).encode()


def build_ssr(tools, inputs, work, env):
    sources = SUITE / "ssr"
    if "libkeel_view_backend" in inputs:
        backend = [inputs["libkeel_view_backend"], inputs["libkeel_common"]]
    else:
        backend = sorted((ROOT / "src/view_backend").glob("*.cpp"))
    command([tools["clang++"], "-std=c++20", "-O3", "-DNDEBUG", "-I", ROOT / "runtime/abi/include",
             sources / "keel_ssr_bench.cpp", *backend, "-o", work / "keel-ssr"],
            cwd=work, env=env, timeout=120)
    command([tools["go"], "build", "-trimpath", "-o", work / "go-ssr", sources / "go_ssr.go"],
            cwd=work, env=env, timeout=180)
    command([tools["rustc"], "--edition=2021", "-C", "opt-level=3", sources / "rust_ssr.rs", "-o", work / "rust-ssr"],
            cwd=work, env=env, timeout=120)
    return {
        "keel": [work / "keel-ssr"],
        "go_template": [work / "go-ssr", "template"],
        "go_builder": [work / "go-ssr", "builder"],
        "rust": [work / "rust-ssr"],
        "node": [tools["node"], sources / "node_ssr.mjs"],
    }


def rss_command():
    if platform.system() == "Darwin":
        return ["/usr/bin/time", "-l"], rb"^\s*(\d+)\s+maximum resident set size\s*$", 1
    return ["/usr/bin/time", "-f", "b9_rss_kib=%M"], rb"^b9_rss_kib=(\d+)$", 1024


def run_ssr(tools, inputs, work, env, rounds, warmup, smoke):
    commands = build_ssr(tools, inputs, work, env)
    timer, rss_pattern, scale = rss_command()
    iterations = 7 if smoke else 301
    metrics = {"rows": SSR_ROWS, "renders_per_round": iterations, "profiles": {}}
    keyed_table = work / "keel-keyed.html"
    for profile in ("keyed", "unkeyed"):
        expected = expected_table(profile == "keyed")
        digest = sha256(expected)
        checksums = {}
        renderers = {name: [] for name in commands}
        names = list(commands)
        wire_sha = None
        for index in range(rounds):
            offset = index % len(names)
            for renderer in names[offset:] + names[:offset]:
                output = work / f"{renderer}-{profile}.html"
                args = [*commands[renderer], profile, str(iterations), str(warmup * iterations), output]
                if renderer == "keel":
                    wire = work / f"{profile}.kview"
                    args.append(wire)
                stdout, stderr = command(timer + args, cwd=work, env=env, timeout=120)
                rss = re.search(rss_pattern, stderr, re.M)
                require(rss is not None and int(rss[1]) > 0, f"{renderer} did not report peak RSS")
                timings = json.loads(stdout)
                samples = timings["samples_ns"]
                require(len(samples) == iterations and all(isinstance(n, int) and n > 0 for n in samples),
                        f"{renderer} returned invalid render timings")
                actual = output.read_bytes()
                require(actual == expected, f"{renderer} {profile} HTML differs from {digest}: {sha256(actual)}")
                checksums[renderer] = sha256(actual)
                median_ns = statistics.median(samples)
                row = {"render_us": median_ns / 1000, "renders_per_second": 1e9 / median_ns,
                       "peak_rss_bytes": int(rss[1]) * scale}
                if renderer == "keel":
                    heap = timings.get("heap_allocations")
                    require(isinstance(heap, int) and heap >= 0, "missing Keel allocation counter")
                    row["heap_allocations_per_render"] = heap / iterations
                    actual_wire_sha = file_sha(wire)
                    require(wire_sha is None or wire_sha == actual_wire_sha, "unstable .kview artifact")
                    wire_sha = actual_wire_sha
                renderers[renderer].append(row)
        metrics["profiles"][profile] = {"html_sha256": digest, "renderer_sha256": checksums,
                                        "html_bytes": len(expected), "kview_sha256": wire_sha,
                                        "renderers": {name: summarize_rounds(values)
                                                      for name, values in renderers.items()}}
        print(f"SSR {profile} SHA-256 {digest} matched all five renderers", flush=True)
    return metrics, keyed_table


def run_browser(tools, work, env, table, rounds, warmup, smoke):
    browser = SUITE / "browser"
    wasm = work / "handler.wasm"
    command([tools["keelc"], "build", browser / "handler.keel", "--release", "--target=wasm32-unknown-unknown",
             "--wasm-chunks=single", "-Oz", "-o", wasm], cwd=work, env=env, timeout=120)
    rows = 200 if smoke else SSR_ROWS
    stdout, _ = command([tools["node"], browser / "cdp_bench.mjs", tools["chrome"], work / "chrome-profile",
                         table, LOADER, wasm, str(rounds), str(warmup), str(rows)],
                        cwd=work, env=env, timeout=45 + 12 * (rounds + warmup))
    result = json.loads(stdout)
    require(result["console_errors"] == 0, "Chrome reported console errors")
    require(set(result["checksums"]) == set(OPERATIONS), "missing Chrome DOM checksums")
    require(set(result["results"]) == {"resume", "rehydrate"}
            and all(len(rows) == rounds for rows in result["results"].values()), "missing Chrome rounds")
    print(f"Chrome CDP passed with 0 console errors and matching {rows}-row DOM checksums", flush=True)
    return {
        "ssr_rows": SSR_ROWS, "dom_rows": rows, "console_errors": result["console_errors"],
        "dom_sha256": result["checksums"], "handler_wasm_sha256": file_sha(wasm),
        "profiles": {name: summarize_rounds(values) for name, values in result["results"].items()},
    }


def refresh_latencies(values):
    ordered = sorted(values)
    return {"p50_ms": statistics.median(ordered), "p95_ms": ordered[math.ceil(0.95 * len(ordered)) - 1],
            "max_ms": ordered[-1]}


def summarize_refresh(raw):
    metrics = {}
    for count, result in raw.items():
        profiles = {}
        for profile in ("keel_path0", "node_rebundle"):
            rounds = result[profile]
            profiles[profile] = {
                **summarize_rounds([refresh_latencies(round_values) for round_values in rounds]),
                "pooled": refresh_latencies([value for round_values in rounds for value in round_values]),
                "save_ms_by_round": rounds,
            }
        metrics[count] = {"patch_payload_sha256_by_round": result["patch_payload_sha256"], "profiles": profiles}
        print(f"Fast Refresh {count} packages passed with matching patch checksums", flush=True)
    return metrics


def table(lines, headings, rows):
    lines.extend(["| " + " | ".join(headings) + " |",
                  "| " + " | ".join("---" for _ in headings) + " |"])
    lines.extend("| " + " | ".join(str(value) for value in row) + " |" for row in rows)
    lines.append("")


def report_markdown(report, json_sha256):
    metrics = report["metrics"]
    lines = ["# B9 UI, SSR, and Web benchmarks", "", "## A. Streaming SSR", ""]
    ssr = metrics["ssr"]
    lines.append(f"Each profile renders {ssr['rows']:,} rows and uses {ssr['renders_per_round']} renders per round.")
    lines.append("")
    rows = []
    for profile, data in ssr["profiles"].items():
        for renderer, stats in data["renderers"].items():
            allocs = stats.get("heap_allocations_per_render")
            rows.append((profile, renderer, SSR_OUTPUT_STORAGE[renderer],
                         f"{stats['render_us']['median']:.2f}",
                         f"{stats['renders_per_second']['median']:,.0f}",
                         f"{stats['peak_rss_bytes']['max'] / 2**20:.2f}",
                         f"{allocs['median']:.2f}" if allocs else "—"))
    table(lines, ("Profile", "Renderer", "Output storage", "Median µs/render", "Renders/s",
                  "Peak RSS MiB", "C++ new calls/render"), rows)
    lines.extend(f"- {profile} SHA-256 `{data['html_sha256']}` ({data['html_bytes']:,} bytes)"
                 for profile, data in ssr["profiles"].items())
    browser = metrics["browser"]
    lines.extend(["", "## B. Chrome WASM and DOM", "",
                  f"Cold pages contain {browser['ssr_rows']:,} SSR rows. "
                  f"DOM operations use {browser['dom_rows']:,} rows. "
                  f"Chrome recorded {browser['console_errors']} errors.", ""])
    rows = []
    for profile, stats in browser["profiles"].items():
        durations = ("fcp_ms", "tti_ms", "first_click_ms", "html_to_first_handler_ms")
        sizes = ("resume_gzip_bytes", "resume_transfer_bytes", "wasm_transfer_bytes", "total_transfer_bytes")
        rows.append((profile, *(f"{stats[key]['median']:.2f}" for key in durations),
                     *(f"{stats[key]['median']:,.0f}" for key in sizes), int(stats["preserved_rows"]["median"])))
    table(lines, ("Profile", "FCP ms", "TTI proxy ms", "Click to handler ms", "HTML to handler ms",
                  "Loader gzip B", "Loader transfer B", "WASM transfer B", "Total transfer B", "SSR rows preserved"), rows)
    rows = [(op, profile, f"{stats[op + '_mutation_ms']['median']:.2f}", f"{stats[op + '_ms']['median']:.2f}")
            for op in OPERATIONS for profile, stats in browser["profiles"].items()]
    table(lines, ("DOM operation", "Profile", "Mutation ms", "Mutation through paint ms"), rows)
    lines.extend(["## C. Fast Refresh", "",
                  "Latency percentiles pool all measured saves for each package count and engine.", ""])
    rows = []
    for packages, result in metrics["fast_refresh"].items():
        for profile, stats in result["profiles"].items():
            values = stats["pooled"]
            rows.append((packages, profile, *(f"{values[key]:.2f}" for key in ("p50_ms", "p95_ms", "max_ms"))))
    table(lines, ("Packages", "Profile", "P50 ms", "P95 ms", "Max ms"), rows)
    lines.extend(["## Provenance", "", "```json", json.dumps(report["provenance"], indent=2),
                  "```", "", f"Report JSON SHA-256 `{json_sha256}`", ""])
    return "\n".join(lines)


@contextmanager
def report_lock(directory, mode):
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, mode)
        yield
    finally:
        os.close(fd)


def publish_reports(report, directory):
    json_data = (json.dumps(report, indent=2, allow_nan=False) + "\n").encode()
    markdown = report_markdown(report, sha256(json_data))
    directory.mkdir(parents=True, exist_ok=True)
    json_path, md_path = directory / "results.json", directory / "results.md"
    with report_lock(directory, fcntl.LOCK_EX), tempfile.TemporaryDirectory(
        dir=directory, prefix=".benchmark-"
    ) as staging:
        staged_json, staged_md = Path(staging) / json_path.name, Path(staging) / md_path.name
        for path, data in ((staged_json, json_data), (staged_md, markdown.encode())):
            with path.open("wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        previous_json = Path(staging) / "previous.json"
        previous_md = Path(staging) / "previous.md"
        had_json, had_markdown = json_path.exists(), md_path.exists()
        if json_path.exists():
            os.link(json_path, previous_json)
        if md_path.exists():
            os.link(md_path, previous_md)
        staged_md_stat = staged_md.stat()
        try:
            os.replace(staged_json, json_path)
            os.replace(staged_md, md_path)
        except BaseException:
            if had_json:
                os.replace(previous_json, json_path)
            else:
                json_path.unlink(missing_ok=True)
            try:
                current_md = md_path.stat()
            except FileNotFoundError:
                current_md = None
            if current_md is not None and (current_md.st_dev, current_md.st_ino) == (
                    staged_md_stat.st_dev, staged_md_stat.st_ino):
                if had_markdown:
                    os.replace(previous_md, md_path)
                else:
                    md_path.unlink(missing_ok=True)
            raise


def verify_sync(directory):
    with report_lock(directory, fcntl.LOCK_SH):
        json_data = (directory / "results.json").read_bytes()
        markdown = (directory / "results.md").read_bytes()
    report = json.loads(json_data)
    require(isinstance(report, dict) and report.get("schema_version") == "1.0"
            and report.get("suite") == SUITE.name and isinstance(report.get("provenance"), dict),
            "invalid B9 report schema")
    canonical_json = (json.dumps(report, indent=2, allow_nan=False) + "\n").encode()
    require(canonical_json == json_data, "results.json is not canonical deterministic JSON")
    digest = sha256(canonical_json)
    require(f"Report JSON SHA-256 `{digest}`\n".encode() in markdown, "report JSON SHA-256 mismatch")
    require(report_markdown(report, digest).encode() == markdown,
            "Markdown does not match the report metrics or provenance")


def run(args):
    # Keep Python's generated import cache confined to transient artifacts too.
    sys.dont_write_bytecode = True
    from fast_refresh.fr_bench import run_refresh

    rounds, warmup = (1 if args.smoke else args.rounds), 1
    keelc = find_keelc(args.keelc)
    tools = find_tools(keelc)
    inputs = prebuilt_inputs(keelc)
    with tempfile.TemporaryDirectory(prefix="b9-ui-ssr-web-") as temporary:
        work = Path(temporary)
        env = benchmark_env(work)
        meta = provenance(tools, inputs, work, env, rounds, warmup, args.smoke)
        ssr, keyed_table = run_ssr(tools, inputs, work, env, rounds, warmup, args.smoke)
        browser = run_browser(tools, work, env, keyed_table, rounds, warmup, args.smoke)
        refresh = summarize_refresh(run_refresh(keelc, tools["node"], work, env, rounds, warmup, args.smoke))
        require(value("git", "rev-parse", "HEAD") == meta["git_head_sha"], "Git HEAD changed during measurement")
        require(source_sha() == meta["suite_sources_sha256"], "benchmark sources changed during measurement")
        for name, path in inputs.items():
            require(file_sha(path) == meta[f"{name}_sha256"], f"{name} changed during measurement")
        meta["load_average_end"] = list(os.getloadavg())
        report = {
            "schema_version": "1.0", "suite": SUITE.name, "provenance": meta,
            "metrics": {"ssr": ssr, "browser": browser, "fast_refresh": refresh},
        }
    publish_reports(report, args.out_dir)
    verify_sync(args.out_dir)
    print(f"Wrote synchronized reports in {args.out_dir.resolve()}")


def main(argv=None):
    args = parse_args(argv)
    try:
        if args.verify_sync:
            verify_sync(args.out_dir)
            print(f"Reports are in sync in {args.out_dir.resolve()}")
        else:
            run(args)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
        print(f"B9 benchmark failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
