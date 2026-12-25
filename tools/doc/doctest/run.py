#!/usr/bin/env python3
"""Run documentation examples with an existing Stage-1 kova."""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from collections import Counter
from pathlib import Path

sys.dont_write_bytecode = True
from extract import Location, extract
from snippets import SOURCE, context_for, mount_sources, prepare

SUFFIXES = {".kova", ".md", ".markdown"}
SKIP_DIRS = {"build", "kova-out", "__pycache__"}
KILL_REAP_TIMEOUT = 2.0


def discover(paths):
    files = set()
    for path in paths:
        if path.is_file() and path.suffix in SUFFIXES:
            files.add(path.resolve())
        elif path.is_dir():
            for directory, subdirs, names in os.walk(path):
                subdirs[:] = [name for name in subdirs
                              if not name.startswith(".") and name not in SKIP_DIRS]
                files.update((Path(directory) / name).resolve() for name in names
                             if Path(name).suffix in SUFFIXES)
        else:
            raise ValueError(f"expected a Keel file, Markdown file or directory: {path}")
    return sorted(files)


def _decode_stream(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _salvage_output(process, primary, secondary, *, is_stderr=False):
    if primary is not None:
        return _decode_stream(primary)
    if secondary is not None:
        return _decode_stream(secondary)
    buff = getattr(process, "_stderr_buff" if is_stderr else "_stdout_buff", None)
    if buff:
        return _decode_stream(buff[0])
    fileobj_map = getattr(process, "_fileobj2output", None)
    stream = process.stderr if is_stderr else process.stdout
    if fileobj_map and stream in fileobj_map and fileobj_map[stream]:
        chunks = fileobj_map[stream]
        if isinstance(chunks[0], bytes):
            return _decode_stream(b"".join(chunks))
        return "".join(chunks)
    return ""


def _close_pipes(process):
    for stream_attr, thread_attr in (("stdout", "stdout_thread"), ("stderr", "stderr_thread")):
        stream = getattr(process, stream_attr, None)
        if stream is None:
            continue
        reader_thread = getattr(process, thread_attr, None)
        if reader_thread is not None and reader_thread.is_alive():
            setattr(process, stream_attr, None)
            continue
        try:
            stream.close()
        except OSError:
            pass


def _wait_bounded(process):
    try:
        process.wait(timeout=KILL_REAP_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _terminate_process_tree(process):
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except PermissionError:
            pass
    elif os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=KILL_REAP_TIMEOUT,
            )
            if result.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        process.kill()
    except OSError:
        pass


def invoke(command, directory, env, timeout):
    process = subprocess.Popen(
        command,
        cwd=directory,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=os.name == "posix",
    )
    try:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            _terminate_process_tree(process)
            try:
                stdout, stderr = process.communicate(timeout=KILL_REAP_TIMEOUT)
            except subprocess.TimeoutExpired as reap_exc:
                stdout = _salvage_output(process, reap_exc.stdout, exc.stdout, is_stderr=False)
                stderr = _salvage_output(process, reap_exc.stderr, exc.stderr, is_stderr=True)
            return None, stdout, stderr
        return process.returncode, stdout, stderr
    finally:
        _close_pipes(process)
        if process.returncode is None:
            _wait_bounded(process)


def decode(text):
    try:
        value = json.loads(text)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def source_location(file, line, column, example, snippet, directory, source_paths, *, map_eof=False):
    if not file or not line:
        return example.location, False
    if Path(file).name == SOURCE:
        location = snippet.locate(line, column)
        if map_eof and location is None and line >= len(snippet.lines):
            location = snippet.eof()
        return location or example.location, location is not None
    path = Path(file)
    virtual_root = Path("/keel-ws/stage1_kir")
    if path.is_relative_to(virtual_root):
        path = path.relative_to(virtual_root)
    source = (directory / path).resolve()
    return Location(source_paths.get(source, source), line, max(column, 1)), False


def diagnostic(location, message, code=None):
    return dict(location.json(), message=message, code=code)


def compiler_errors(stdout, example, snippet, directory, source_paths):
    errors = []
    for item in decode(stdout).get("diagnostics", []):
        if item.get("severity") != "error":
            continue
        location, in_example = source_location(
            item.get("file"), item.get("line"), item.get("col", 1), example, snippet, directory, source_paths,
            map_eof=True,
        )
        errors.append((diagnostic(location, item["message"], item.get("code")), in_example))
    return errors


def matches(expected, item):
    if expected is None:
        return True
    if re.fullmatch(r"E\d+", expected):
        return expected == item["code"]
    return expected in item["message"]


def read_crash(compiler, packet, directory, env, timeout, example, snippet, source_paths):
    if not packet.is_file() or packet.stat().st_size == 0:
        return None, []
    _, output, _ = invoke([compiler, "debug", "decode", str(packet), "--symbols", str(directory), "--json"],
                          directory, env, timeout)
    report = decode(output)
    data = report.get("data", {})
    if not data:
        return None, []
    locations = []
    for frame in report.get("frames", []):
        for entry in frame.get("inline_chain", []):
            if not entry.get("file") or not entry.get("line"):
                continue
            location, in_example = source_location(
                entry["file"], entry["line"], entry["column"], example, snippet, directory, source_paths
            )
            # Synthetic entry frames and hashed external paths have no source file.
            if not in_example and (Path(entry["file"]).name == SOURCE or not location.file.is_file()):
                continue
            if location not in locations:
                locations.append(location)
    return report, locations


def execute(example, context, args):
    mode = example.options.mode
    expected = example.options.expected
    if example.error:
        return "failed", [diagnostic(example.location, example.error)]
    if mode == "ignore":
        return "skipped", []

    with tempfile.TemporaryDirectory(prefix=".kova-doctest-", dir=context.root) as temp:
        directory = Path(temp).resolve()
        source_paths, alias_paths = mount_sources(context, directory)

        snippet = prepare(example.lines, "keel_doctest_" + uuid.uuid4().hex,
                          context.module, alias_paths)
        (directory / SOURCE).write_text(snippet.text(), encoding="utf-8")
        executable = directory / (".program.exe" if os.name == "nt" else ".program")
        packet = directory / ".crash.packet"
        env = dict(os.environ, KEEL_FRONTEND_CACHE="0")
        if args.sanitize:
            env["KEEL_SANITIZE_MEM"] = "1"

        command = [args.compiler, "check" if mode in {"compile_fail", "no_run"} else "build",
                   SOURCE, "--format=json"]
        if command[1] == "build":
            # Stage-1's release line tables retain per-statement locations
            # for multi-module KIR, including panic call sites.
            command.extend(["-o", str(executable), "-O2", "--release-symbols=line-tables"])
        status, stdout, stderr = invoke(command, directory, env, args.timeout)
        errors = compiler_errors(stdout, example, snippet, directory, source_paths)
        details = [item for item, _ in errors]
        if status is None:
            return "failed", [diagnostic(example.location, "compiler timed out")]
        if mode == "compile_fail":
            if status == 1 and errors and all(in_example for _, in_example in errors):
                matching = [item for item in details if matches(expected, item)]
                if matching:
                    return "passed", matching
            if status == 0:
                reason = "expected compilation to fail, but it succeeded"
            elif expected is not None:
                reason = f"expected compilation error {expected!r} in the example"
            else:
                reason = "expected a compilation error in the example"
            if status != 0 and not details and (stderr.strip() or stdout.strip()):
                reason += "\n" + (stderr.strip() or stdout.strip())
            return "failed", [diagnostic(example.location, reason), *details]
        if status != 0:
            return "failed", details or [diagnostic(
                example.location, stderr.strip() or stdout.strip() or f"compiler exited with status {status}"
            )]
        if mode == "no_run":
            return "passed", []

        if example.options.isolation == "domain":
            return "failed", [diagnostic(
                example.location, "DocDomain isolation is unavailable with the native doctest runner"
            )]

        env["KEEL_CRASH_OUT"] = str(packet)
        status, stdout, stderr = invoke([str(executable)], directory, env, args.timeout)
        if status is None:
            return "failed", [diagnostic(example.location, "example timed out")]
        if status == 0:
            if mode == "should_panic":
                return "failed", [diagnostic(example.location, "expected a panic, but the example exited successfully")]
            return "passed", []

        report, locations = read_crash(args.compiler, packet, directory, env, args.timeout,
                                       example, snippet, source_paths)
        if report:
            data = report["data"]
            details = [diagnostic(location, data["message"], data["kind"])
                       for location in locations or [example.location]]
            if (mode == "should_panic" and report["packet_kind"] == "fatal_trap_v1"
                    and matches(expected, details[0])):
                return "passed", details
        else:
            details = [diagnostic(example.location, stderr.strip() or stdout.strip() or
                                  f"example exited with status {status}")]
        if mode == "should_panic":
            reason = "expected a Keel panic" + (f" containing {expected!r}" if expected else "")
            details.append(diagnostic(example.location, reason))
        return "failed", details


def compiler_path(requested):
    if requested:
        paths = [requested]
    else:
        repo = Path(__file__).resolve().parents[3]
        paths = [repo / "build/kova", "kova"]
    for path in paths:
        if executable := shutil.which(path):
            return str(Path(executable).resolve())
    raise ValueError("kova not found; set KOVA or pass --compiler")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="*", type=Path, default=[Path(".")])
    parser.add_argument("--compiler", default=os.environ.get("KOVA"))
    parser.add_argument("--package-root", type=Path, help="package containing mod.kova for external Markdown")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    parser.add_argument("--timeout", type=float, default=30, help="seconds allowed per subprocess")
    parser.add_argument("--sanitize", choices=["mem"], help="enable Keel's memory sanitizer")
    args = parser.parse_args()
    if not 0 < args.timeout < float("inf"):
        parser.error("--timeout must be finite and positive")
    if args.package_root is not None:
        args.package_root = args.package_root.resolve()
        if not (args.package_root / "mod.kova").is_file():
            parser.error("--package-root must contain mod.kova")
    counts = Counter(checked=0, passed=0, failed=0, skipped=0)
    results = []
    try:
        args.compiler = compiler_path(args.compiler)
        for file in discover(args.paths):
            text = file.read_text(encoding="utf-8")
            context = None
            for example in extract(file, text):
                try:
                    if context is None and not example.error and example.options.mode != "ignore":
                        context = context_for(file, args.package_root)
                    status, diagnostics = execute(example, context, args)
                except OSError as error:
                    status, diagnostics = "failed", [diagnostic(example.location, str(error))]
                counts[status] += 1
                counts["checked"] += status != "skipped"
                results.append(dict(example.location.json(), status=status, mode=example.options.mode,
                                    isolation=example.options.isolation, expected=example.options.expected,
                                    diagnostics=diagnostics))
    except (OSError, ValueError) as error:
        parser.exit(2, f"keel-doctest: {error}\n")

    if args.json:
        print(json.dumps({"summary": counts, "examples": results}, ensure_ascii=False))
    else:
        for result in results:
            print(f"{result['file']}:{result['line']}:{result['column']}: {result['status']} ({result['mode']})")
            if result["status"] == "failed":
                for item in result["diagnostics"]:
                    code = f" [{item['code']}]" if item["code"] else ""
                    print(f"{item['file']}:{item['line']}:{item['column']}:{code} {item['message']}")
        print(", ".join(f"{count} {status}" for status, count in counts.items()))
    return int(counts["failed"] != 0)


if __name__ == "__main__":
    sys.exit(main())
