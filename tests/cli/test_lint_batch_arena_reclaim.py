"""Regression tests for KOV-1713: bounded per-origin scratch reclaim in driver_lint_finish_batch."""

import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from test_print_link_args_and_perf_hints import CliTest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).absolute()
TRACE_LINE = re.compile(
    r"^kova stage memory: (\S+) rss_bytes=(\d+) peak_rss_bytes=(\d+) "
    r"arena_used_bytes=(\d+) arena_chunk_bytes=(\d+) arena_allocations=(\d+)\r?$",
    re.MULTILINE,
)


def _unquote_rsp_line(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith('"'):
        parts = shlex.split(stripped)
        return parts[0] if parts else ""
    return stripped


def _parse_backend_link_args(response: Path, search_dirs: list[Path]) -> list[str]:
    args: list[str] = []
    lines = iter(response.read_text(encoding="utf-8").splitlines())
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line == "-rpath":
            target = _unquote_rsp_line(next(lines, ""))
            if target:
                args.append(f"--link-lib=-Wl,-rpath,{target}")
            continue
        item = _unquote_rsp_line(line)
        if not item:
            continue
        # Exclude libkova_rt.a / kova_rt.lib because `kova build` already links it;
        # duplicate linking would split TLS arena scope state.
        if Path(item).name.lower() in ("libkova_rt.a", "kova_rt.lib"):
            continue
        args.append(f"--link-lib={item}")
    for directory in search_dirs:
        for stub_name in ("libkova_rt_obs_stub.a", "kova_rt_obs_stub.lib"):
            obs_stub = directory / stub_name
            if obs_stub.is_file():
                args.append(f"--link-lib={obs_stub}")
                return args
    return args


def _base_env(trace: bool = False) -> dict[str, str]:
    env = dict(
        os.environ,
        KOVA_INSTALLED_ROOT=str(ROOT),
        KOVA_SOURCE_ROOT=str(ROOT),
        KEEL_INSTALLED_ROOT=str(ROOT),
        KEEL_SOURCE_ROOT=str(ROOT),
        KOVA_STD_DIR=str(ROOT / "std"),
        KEEL_FRONTEND_CACHE="0",
    )
    if trace:
        env["KOVA_STAGE_MEM_TRACE"] = "1"
    else:
        env.pop("KOVA_STAGE_MEM_TRACE", None)
    return env


class LintBatchArenaReclaimTests(CliTest):
    def run_kova(self, *args, cwd=None, status=0, trace=False, timeout=300):
        proc = subprocess.run(
            [str(COMPILER), *map(str, args)],
            cwd=cwd or self.work,
            env=_base_env(trace=trace),
            capture_output=True,
            timeout=timeout,
        )
        stdout = proc.stdout.decode("utf-8").replace("\r\n", "\n")
        stderr = proc.stderr.decode("utf-8").replace("\r\n", "\n")
        lines = (stdout + "\n" + stderr).splitlines()
        errors = [line for line in lines if re.search(r"\[E\d+\]|^(?:kova: )?error:", line)]
        tail = "\n".join((errors or lines)[-80:])
        self.assertEqual(proc.returncode, status, tail)
        return stdout, stderr

    def test_self_lint_engine_has_no_unbounded_or_loop_arena_warnings(self):
        engine_path = ROOT / "compiler/lint/engine.kova"
        source = engine_path.read_text(encoding="utf-8")
        # Verify driver_lint_finish_batch has no W1210 exemption and no unbounded arena call.
        match = re.search(
            r"(?ms)(?:^@allow\([^\n]*\)\n)?^fn driver_lint_finish_batch\b.*?^\}",
            source,
        )
        self.assertIsNotNone(match, "driver_lint_finish_batch definition not found")
        body = match.group(0)
        self.assertNotIn("@allow(W1210", body)
        self.assertNotIn("ArenaMgr.unbounded", body)
        self.assertNotIn("9223372036854775807", body)

        proc = subprocess.run(
            [str(COMPILER), "lint", "--format=json", "--no-baseline", "--preset=agent", str(engine_path)],
            cwd=ROOT,
            env=_base_env(trace=False),
            capture_output=True,
            timeout=180,
        )
        # Strict UTF-8 decoding guards against UAF corruption in evacuated findings.
        self.assertIn(proc.returncode, (0, 1), proc.stderr.decode("utf-8", errors="replace"))
        report = json.loads(proc.stdout.decode("utf-8").replace("\r\n", "\n"))
        self.assertEqual(report["checked"], 1)
        self.assertEqual(report["errors"], [])
        fb_warnings = [w for w in report["warnings"] if w["symbol"] == "driver_lint_finish_batch"]
        self.assertEqual(fb_warnings, [], f"unexpected warnings on driver_lint_finish_batch: {fb_warnings}")

    def test_cli_multi_file_lint_valid_utf8_ordering_exit_codes_and_bounded_arena(self):
        (self.work / "mod.kova").write_text('Mod {name: "cli_batch_reclaim"}\n', encoding="utf-8")
        src = self.work / "src"
        src.mkdir()
        files = []
        for k in range(16):
            path = src / f"mod_{k:03}.kova"
            lines = [
                f"package cli_batch_reclaim.m{k:03}\n",
                '@allow(W1001, reason: "intentional catch")\n',
                f"pub fn ok_catch_{k}(r: Result[i64, i64]) -> i64 {{ return r catch {{}} }}\n",
                "@allow(W1105)\n",
                f"pub fn empty_if_{k}(c: bool) -> i64 {{ if c {{}}; return {k} }}\n",
            ]
            for j in range(8):
                lines.append(f"pub fn leaf_{k}_{j}(x: i64) -> i64 {{ return x + {j} }}\n")
            path.write_text("".join(lines), encoding="utf-8")
            files.append(path)

        stdout_1, stderr_1 = self.run_kova(
            "lint", "--format=json", "--no-baseline", "--ai-hints", "--show-acked", files[0],
            trace=True,
        )
        rep_1 = json.loads(stdout_1)
        self.assertEqual(rep_1["checked"], 1)
        self.assertEqual(rep_1["errors"], [])
        self.assertEqual(rep_1["acked_count"], 1)
        per_file_warnings = rep_1["warning_count"]
        self.assertGreater(per_file_warnings, 0)

        stdout_16, stderr_16 = self.run_kova(
            "lint", "--format=json", "--no-baseline", "--ai-hints", "--show-acked", *files,
            trace=True,
        )
        rep_16 = json.loads(stdout_16)
        self.assertEqual(rep_16["checked"], 16)
        self.assertEqual(rep_16["errors"], [])
        self.assertEqual(rep_16["acked_count"], 16)
        self.assertEqual(rep_16["warning_count"], per_file_warnings * 16)

        # Deterministic ordering independent of CLI file argument order.
        stdout_rev, _ = self.run_kova(
            "lint", "--format=json", "--no-baseline", "--ai-hints", "--show-acked", *reversed(files),
        )
        rep_rev = json.loads(stdout_rev)
        self.assertEqual(rep_16["warnings"], rep_rev["warnings"])

        # Per-origin scratch at lint_file_check stays constant across all 16 files.
        checks_1 = [int(m[3]) for m in TRACE_LINE.findall(stderr_1) if m[0] == "lint_file_check"]
        checks_16 = [int(m[3]) for m in TRACE_LINE.findall(stderr_16) if m[0] == "lint_file_check"]
        self.assertEqual(len(checks_1), 1)
        self.assertEqual(len(checks_16), 16)
        self.assertEqual(max(checks_16), checks_1[0])
        self.assertLess(max(checks_16), 8192)

        # Exit code checks: --deny-warnings -> 1; missing path / empty dir / bad --ack -> 2.
        self.run_kova("lint", "--format=json", "--no-baseline", "--deny-warnings", files[0], status=1)
        self.run_kova("lint", "--format=json", "--no-baseline", self.work / "does_not_exist.kova", status=2)
        empty_dir = self.work / "empty_dir"
        empty_dir.mkdir()
        self.run_kova("lint", "--format=json", "--no-baseline", empty_dir, status=2)
        self.run_kova("lint", "--format=json", "--ack-all", files[0], status=2)

    def test_multi_origin_finish_batch_reclaims_per_origin_scratch_and_preserves_order_and_dedup(self):
        build_candidates = []
        if os.environ.get("KOVA_BUILD_DIR"):
            build_candidates.append(Path(os.environ["KOVA_BUILD_DIR"]))
        build_candidates.extend([COMPILER.parent, COMPILER.parent.parent])
        build = next((d for d in build_candidates if (d / "keel_backend_libs.rsp").is_file()), None)
        if build is None:
            self.skipTest(f"stage1 backend response file not found in {build_candidates}")
        rsp = build / "keel_backend_libs.rsp"

        cases = self.work / "cases"
        cases.mkdir()
        shared_lines = ["package mo_reclaim\n\n"]
        shared_lines.append('@allow(W1001, reason: "inline allowed catch")\n')
        shared_lines.append("pub fn allowed_catch(r: Result[i64, i64]) -> i64 {\n    return r catch {}\n}\n")
        shared_lines.append("@allow(W1105)\n")
        shared_lines.append("pub fn bad_allow(c: bool) -> i64 {\n    if c {}\n    return 0\n}\n")
        for j in range(64):
            shared_lines.append(
                f"pub fn helper_{j:03}(n: i64, cond: bool) -> i64 {{\n"
                f"    if cond {{}}\n"
                f"    return n + {j}\n"
                f"}}\n"
            )
        shared_path = cases / "shared.kova"
        shared_path.write_text("".join(shared_lines), encoding="utf-8")

        for k in range(8):
            (cases / f"root_{k:03}.kova").write_text(
                f"package mo_reclaim\npub fn root_{k:03}() -> i64 {{ return {k} }}\n",
                encoding="utf-8",
            )

        # This harness joins kova_stage1 and exercises its internal descriptor
        # reads. All source files in that package must be under compiler/.
        source_dir = tempfile.TemporaryDirectory(dir=ROOT / "compiler", prefix="lint-harness-")
        self.addCleanup(source_dir.cleanup)
        harness = Path(source_dir.name) / "lint_batch_arena_reclaim_harness.kova"
        harness.write_text(
            textwrap.dedent(f"""\
                package kova_stage1

                import stage1.driver_tool_inputs
                import stage1.host_platform
                import stage1.runtime_abi
                import stage1.lint.engine
                import stage1.lint.model
                import stage1.storage.vec.{{DomainVec}}
                import std.crypto.{{sha256_hex}}
                import std.mem.{{ArenaMgr, ByteSize}}

                fn stage1_version() -> String {{ return "lint-batch-reclaim-test" }}
                fn host_content_sha256(text: String) -> String {{ return sha256_hex(text) }}

                fn make_diag(file: String, code: String, rule: String, msg: String,
                    line: i64, col: i64, offset: i64, length: i64) -> DriverToolDiagnostic {{
                    return DriverToolDiagnostic {{
                        file: file, code: code, rule: rule, severity: "warning", message: msg,
                        line: line, col: col, offset: offset, length: length,
                        end_line: line, end_col: col + length,
                    }}
                }}

                fn pad3(v: i64) -> String {{
                    if v < 10 {{ return "00" + i64_text(v) }}
                    if v < 100 {{ return "0" + i64_text(v) }}
                    return i64_text(v)
                }}

                fn parse_origin(path: String) -> i64 {{
                    let base = host_path_basename(path)
                    if str_len(base) < 13 {{ return 0 }}
                    let d0 = str_at(base, 5) - 48
                    let d1 = str_at(base, 6) - 48
                    let d2 = str_at(base, 7) - 48
                    return d0 * 100 + d1 * 10 + d2
                }}

                fn analyze_overlay_origin(path: String, _src: String) -> Result[String, String] {{
                    let cur = parse_origin(path)
                    let hname = "helper_" + pad3(cur)
                    let hline = 10 + cur * 4
                    let lints = "[{{\\"file\\":\\"shared.kova\\",\\"code\\":\\"W0102\\",\\"severity\\":\\"warning\\",\\"message\\":\\"shared dup\\",\\"line\\":11,\\"col\\":5,\\"offset\\":160,\\"length\\":4}},{{\\"file\\":\\"shared.kova\\",\\"code\\":\\"W0102\\",\\"severity\\":\\"warning\\",\\"message\\":\\"origin " + i64_text(cur) + " unique\\",\\"line\\":" + i64_text(hline) + ",\\"col\\":5,\\"offset\\":160,\\"length\\":4}}]"
                    let syms = "[{{\\"kind\\":\\"fn\\",\\"name\\":\\"" + hname + "\\",\\"qualified_name\\":\\"mo_reclaim." + hname + "\\",\\"file\\":\\"shared.kova\\",\\"line\\":" + i64_text(hline) + ",\\"effects\\":[]}}]"
                    let effects = "[{{\\"function\\":\\"mo_reclaim." + hname + "\\",\\"has_side_effects\\":false,\\"may_allocate\\":false}}]"
                    let files = "[{{\\"path\\":\\"" + path + "\\",\\"package\\":\\"mo_reclaim\\"}},{{\\"path\\":\\"shared.kova\\",\\"package\\":\\"mo_reclaim\\"}}]"
                    return Ok("{{\\"schema_version\\":2,\\"body_facts_available\\":true,\\"files\\":" + files + ",\\"symbols\\":" + syms + ",\\"inferred_effects\\":" + effects + ",\\"call_graph\\":[],\\"context_uses\\":[],\\"diagnostics\\":[],\\"lints\\":" + lints + "}}")
                }}

                fn run_batch(origins: i64) -> i64 {{
                    let root = {json.dumps(cases.as_posix())}
                    let shared = {json.dumps(shared_path.as_posix())}
                    let requested = DriverLintOptions {{ no_baseline: true, ai_hints: true, show_acked: true }}

                    // 1. Empty batch early-exit path.
                    let empty_ordered = DomainVec[DriverLintOrderedFinding].new()
                    defer empty_ordered.drop()
                    let empty_work = DomainVec[DriverLintFileWork].new()
                    defer empty_work.drop()
                    driver_lint_finish_batch(DriverLintFileBatch {{ path: shared, source: None, work: empty_work }}, root, requested, empty_ordered, true)
                    assert_eq(empty_ordered.len(), 0)

                    // 2. Multi-origin batch on the same shared file.
                    let work = DomainVec[DriverLintFileWork].new()
                    defer work.drop()
                    let full_rules = LINT_SOURCE_ALLOW | LINT_SOURCE_PHASE_ONE | LINT_SOURCE_LOOP | LINT_SOURCE_AI
                    for origin in 0..origins {{
                        let mut order: i64 = 0
                        work.push(DriverLintFileWork {{
                            path: shared, origin: origin, order: order,
                            task: DriverLintFileTask.Check(DriverLintSourceCheck {{ source_rules: full_rules, hints: None }}),
                        }})
                        order += 1
                        work.push(DriverLintFileWork {{
                            path: shared, origin: origin, order: order,
                            task: DriverLintFileTask.Finding(make_diag(shared, "W1001", "empty_catch",
                                "empty catch silently discards an error", 4, 14, 92, 5)),
                        }})
                        order += 1
                        for d in 0..4 {{
                            let dline = 12 + d * 4
                            work.push(DriverLintFileWork {{
                                path: shared, origin: origin, order: order,
                                task: DriverLintFileTask.Finding(make_diag(shared, "W0102", "unused_variables",
                                    "unused shared dup " + i64_text(d), dline, 5, 160 + d * 60, 4)),
                            }})
                            order += 1
                        }}
                        for f in 0..16 {{
                            let fline = 11 + ((origin + f) % 64) * 4
                            work.push(DriverLintFileWork {{
                                path: shared, origin: origin, order: order,
                                task: DriverLintFileTask.Finding(make_diag(shared, "W0102", "unused_variables",
                                    "origin " + i64_text(origin) + " item " + i64_text(f) + " scratch_payload_0123456789abcdef",
                                    fline, 5, 160 + ((origin + f) % 64) * 60, 6)),
                            }})
                            order += 1
                        }}
                    }}

                    let ordered = DomainVec[DriverLintOrderedFinding].new()
                    defer ordered.drop()
                    driver_lint_finish_batch(DriverLintFileBatch {{ path: shared, source: None, work: work }}, root, requested, ordered, true)
                    ordered.sort_by(|a: DriverLintOrderedFinding, b: DriverLintOrderedFinding| {{
                        if a.origin != b.origin {{ return a.origin < b.origin }}
                        if a.order != b.order {{ return a.order < b.order }}
                        return a.index < b.index
                    }})
                    assert_eq(ordered.len(), 204 + origins * 16)
                    let mut acked_inline: i64 = 0
                    let mut dup_count: i64 = 0
                    let mut prev_origin: i64 = -1
                    let mut prev_order: i64 = -1
                    let mut prev_index: i64 = -1
                    for i in 0..ordered.len() {{
                        let e = ordered.index_get(i)
                        if e.origin < prev_origin || (e.origin == prev_origin && e.order < prev_order) ||
                            (e.origin == prev_origin && e.order == prev_order && e.index < prev_index) {{
                            assert_msg(false, "discovery order violated")
                        }}
                        prev_origin = e.origin; prev_order = e.order; prev_index = e.index
                        let f = e.finding
                        assert_msg(str_len(f.finding_id) == 12, "evacuated finding_id corrupted")
                        if f.ack_status == "acked_inline" {{ acked_inline += 1 }}
                        if f.diagnostic.message == "unused shared dup 0" {{ dup_count += 1 }}
                    }}
                    assert_eq(acked_inline, 1)
                    assert_eq(dup_count, 1)

                    // 3. Multi-origin driver_lint_run_overlay with semantic hints (body_facts_available=true).
                    if origins == 8 {{
                        let inputs = DomainVec[String].new()
                        defer inputs.drop()
                        for k in 0..8 {{ inputs.push(root + "/root_" + pad3(k) + ".kova") }}
                        let report = driver_lint_run_overlay(inputs, requested, analyze_overlay_origin)
                        defer driver_lint_run_destroy(report)
                        assert_eq(report.status, 0)
                        assert_eq(report.errors.len(), 0)
                        // 1 shared dup + 8 origin-unique findings + 8*(W1203+W1204) + source checks on shared/roots
                        assert_msg(report.warnings.len() >= 25, "expected overlay multi-origin warnings")
                    }}

                    println("OK origins=" + i64_text(origins) + " ordered=" + i64_text(ordered.len()))
                    return 0
                }}

                fn main() -> i64 {{
                    let arena = ArenaMgr.create(ByteSize.b(134217728))
                    defer arena.destroy()
                    let s = host_env_get("MO_ORIGINS")
                    let origins = if s == "1" {{ 1 }} else if s == "8" {{ 8 }} else if s == "32" {{ 32 }} else {{ 64 }}
                    with (mem: arena) {{ return run_batch(origins) }}
                }}
            """),
            encoding="utf-8",
        )

        search_dirs = [build, COMPILER.parent]
        link_args = _parse_backend_link_args(rsp, search_dirs)

        exe_name = "lint_batch_arena_reclaim_harness.exe" if sys.platform == "win32" else "lint_batch_arena_reclaim_harness"
        exe = self.work / exe_name
        self.run_kova(
            "build", "--opt=0", harness, "-o", exe,
            *link_args,
            timeout=600,
        )

        if sys.platform == "win32":
            for directory in search_dirs:
                dll = directory / "kova_llvm_bridge.dll"
                if dll.is_file() and not (self.work / dll.name).exists():
                    shutil.copy2(dll, self.work / dll.name)

        max_used_by_origins = {}
        for origins in (1, 8, 32, 64):
            env = _base_env(trace=True)
            env["MO_ORIGINS"] = str(origins)
            if sys.platform == "win32":
                extra_path = os.pathsep.join(str(d) for d in search_dirs if d.is_dir())
                env["PATH"] = f"{extra_path}{os.pathsep}{env.get('PATH', '')}"
            proc = subprocess.run([str(exe)], cwd=self.work, env=env, capture_output=True, timeout=180)
            stdout = proc.stdout.decode("utf-8").replace("\r\n", "\n")
            stderr = proc.stderr.decode("utf-8").replace("\r\n", "\n")
            self.assertEqual(proc.returncode, 0, stdout + "\n" + stderr)
            self.assertIn(f"OK origins={origins} ordered={204 + origins * 16}", stdout)
            checks = [
                (int(m[3]), int(m[4]), int(m[5]))
                for m in TRACE_LINE.findall(stderr)
                if m[0] == "lint_file_check"
            ]
            # For origins==8, driver_lint_run_overlay also runs lint_file_check; inspect the first `origins` checks.
            batch_checks = checks[:origins]
            self.assertEqual(len(batch_checks), origins)
            used_vals = [c[0] for c in batch_checks]
            chunk_vals = [c[1] for c in batch_checks]
            alloc_vals = [c[2] for c in batch_checks]
            # Per-origin scratch MUST be reclaimed after every origin: no cross-origin retention.
            self.assertEqual(used_vals[0], used_vals[-1], f"arena grew across {origins} origins: {used_vals}")
            self.assertEqual(max(used_vals), used_vals[0])
            self.assertLess(max(used_vals), 8192)
            self.assertEqual(max(chunk_vals), 65536)
            self.assertEqual(max(alloc_vals), alloc_vals[0])
            max_used_by_origins[origins] = max(used_vals)

        self.assertEqual(max_used_by_origins[1], max_used_by_origins[64])


if __name__ == "__main__":
    unittest.main()
