#!/usr/bin/env python3
"""Black-box migration of tests/test_ephemeral_probe.cpp.

Public entry points are ``kova run --probe`` and ``kova test --probe`` for
source probes, plus ``check --emit-sema-json`` and ``check --emit-bmeta`` for
the snapshot branch.  Each case owns a temporary project and cache directory.

Skipped cases identify the native assertions that require additional public
observability or, for the cross-stage comparison, matching Stage-0 bmeta.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


if __package__:
    from .compiler_sidecar import stage_distribution_compiler
else:
    from compiler_sidecar import stage_distribution_compiler


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/stage1_conformance/rfc6_p1_sensitive_anchors.kova"
COMPILER = None
STAGE0_BMETA = None


def resolve_compiler(value=None):
    value = value or os.environ.get("KOVA")
    candidates = (Path(value),) if value else (
        ROOT / "build/macos-arm64-release/kova",
        ROOT / "build/macos-arm64-debug/kova",
        ROOT / "build/linux-x64-release/kova",
        ROOT / "build/linux-x64-debug/kova",
        ROOT / "build/windows-x64-release/kova.exe",
        ROOT / "build/windows-x64-debug/kova.exe",
        ROOT / "build/kova",
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()
    if value:
        raise ValueError(f"compiler path is missing or non-executable: {value}")
    raise ValueError("kova not found; pass a compiler path, set KOVA, or build the preset")


def run(command, cwd, env, timeout=180):
    return subprocess.run(
        [str(item) for item in command], cwd=cwd, env=env,
        capture_output=True, timeout=timeout,
    )


def probe(compiler, command, source, spec, work, env, *options):
    return run(
        [compiler, command, source, "--json",
         "--global-cache-dir=" + str(work / "global-cache"), "--probe", spec, *options],
        work, env,
    )


def json_stdout(result):
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(
            f"invalid JSON from probe ({result.returncode}): {result.stdout!r}\n{result.stderr!r}"
        ) from error


def probe_result(compiler, command, source, spec, work, env, expect=0):
    result = probe(compiler, command, source, spec, work, env)
    if result.returncode != expect:
        raise AssertionError(
            f"probe {spec!r} exited {result.returncode}, expected {expect}\n"
            f"stdout={result.stdout!r}\nstderr={result.stderr!r}"
        )
    return json_stdout(result)


ORDER_FIXTURE = """package pkg.order

@annotation(targets: [.struct, .field, .variant])
struct sensitive {}

@annotation(targets: [.fn])
struct observable {}

struct Nested {
    @sensitive
    pub secret: i64,
    pub value: i64,
}

pub enum RecordState {
    Ready,
    @sensitive
    Hidden,
}

struct Order {
    pub qty: i64,
    @sensitive
    pub credential: i64,
    pub status: i64,
    pub verified: bool,
    pub nested: Nested,
    pub text: String,
    pub type_tag: RecordState,
    @sensitive
    pub derived_secret: i64,
}

@observable
fn settle(order: Order) -> i64 { return order.qty }

fn make_order(qty: i64, credential: i64, status: i64, verified: bool, secret: i64,
              value: i64, text: String, tag: RecordState, derived: i64) -> Order {
    return Order {
        qty: qty,
        credential: credential,
        status: status,
        verified: verified,
        nested: Nested { secret: secret, value: value },
        text: text,
        type_tag: tag,
        derived_secret: derived,
    }
}

fn main() {
    let a = make_order(42, 7, 2, false, 1, 2, "text", RecordState.Ready, 9)
    let b = make_order(150, 8, -2, false, 1, 2, "text", RecordState.Ready, 9)
    let c = make_order(150, 8, 3, true, 1, 2, "text", RecordState.Ready, 9)
    let minimum = -9223372036854775807 - 1
    let d = make_order(minimum, 8, 3, false, 1, 2, "text", RecordState.Ready, 9)
    assert_eq(settle(a), 42)
    assert_eq(settle(b), 150)
    assert_eq(settle(c), 150)
    assert_eq(settle(d), minimum)
}
"""


def make_fixture(work):
    path = work / "live.kova"
    path.write_bytes(FIXTURE.read_bytes())
    return path


def make_order_fixture(work):
    path = work / "order.kova"
    path.write_text(ORDER_FIXTURE, encoding="utf-8", newline="\n")
    return path


def probe_env(work, distribution, runtime):
    return {
        **os.environ,
        "TMPDIR": str(work), "TMP": str(work), "TEMP": str(work),
        "KEEL_INSTALLED_ROOT": str(distribution),
        "KEEL_STD_DIR": str(distribution / "std"),
        "KOVA_STD_DIR": str(distribution / "std"),
        "KEEL_RT_LIB": str(runtime),
        "KEEL_CACHE_DIR": str(work / "cache"),
        "KEEL_GLOBAL_CACHE_DIR": str(work / "global-cache"),
        "KEEL_FRONTEND_CACHE": "0",
    }


def hit_values(parsed):
    return [hit["values"] for hit in parsed["data"]["hits"]]


class EphemeralProbeMigration(unittest.TestCase):
    def assert_denied(self, parsed):
        self.assertEqual(parsed["schema_version"], 1, parsed)
        self.assertEqual(parsed["status"], "denied", parsed)
        self.assertEqual(parsed["data"], {"status": "denied", "candidates": []}, parsed)
        self.assertIsNone(parsed["build_id"], parsed)
        self.assertIsNone(parsed["coverage"]["window"], parsed)
        self.assertEqual(parsed["coverage"]["dropped"], 0, parsed)
        self.assertEqual(parsed["coverage"]["missing"], ["probe_capture"], parsed)

    def assert_status_ok(self, parsed):
        self.assertEqual(parsed["schema_version"], 1, parsed)
        self.assertEqual(parsed["status"], "ok", parsed)
        self.assertTrue(parsed["build_id"], parsed)
        self.assertEqual(parsed["coverage"]["shard_epochs"], [], parsed)
        self.assertEqual(parsed["coverage"]["dropped"], 0, parsed)
        self.assertEqual(parsed["coverage"]["missing"], [], parsed)
        self.assertEqual(parsed["data"]["causal_edges"], [], parsed)
        self.assertEqual(parsed["data"]["correlated"], [], parsed)

    @classmethod
    def setUpClass(cls):
        compiler = COMPILER or resolve_compiler()
        scratch = tempfile.TemporaryDirectory(
            prefix="keel-ephemeral-probe-", ignore_cleanup_errors=(os.name == "nt")
        )
        cls.addClassCleanup(scratch.cleanup)
        cls.distribution = Path(scratch.name) / "distribution"
        cls.compiler = stage_distribution_compiler(compiler, cls.distribution)
        for directory in ("std", "core", "runtime"):
            shutil.copytree(ROOT / directory, cls.distribution / directory, symlinks=True)
        cls.runtime = compiler.with_name("libkeel_rt.a")
        if not cls.runtime.is_file():
            cls.runtime = compiler.parent.parent / "libkeel_rt.a"

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=self.distribution / "std")
        self.addCleanup(scratch.cleanup)
        self.work = Path(scratch.name)
        self.env = self.probe_env(self.work)

    def probe_env(self, work):
        return probe_env(work, self.distribution, self.runtime)

    def probe(self, *args, **kwargs):
        return probe(self.compiler, *args, **kwargs)

    def probe_result(self, *args, **kwargs):
        return probe_result(self.compiler, *args, **kwargs)

    @unittest.skipUnless(sys.platform.startswith("linux"), "musl is selected by the Linux linker")
    def test_observed_and_probe_links_honor_explicit_musl(self):
        source = make_fixture(self.work)
        sysroot = self.work / "empty-sysroot"
        sysroot.mkdir()
        env = dict(self.env, KOVA_SYSROOT_DIR=str(sysroot), KOVA_STATIC_TOOLCHAIN_SYSROOT="")
        expected = "musl link requested but no musl sysroot was found"

        for opt in ("-O0", "-O3"):
            with self.subTest(opt=opt):
                result = run(
                    [self.compiler, "build", source, "--obs-anchors=explicit", "--libc=musl",
                     opt, "-o", self.work / "observed"],
                    self.work, env,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(expected.encode(), result.stderr)

        result = self.probe("run", source, "at rfc6_p1_sensitive_anchors::observe capture {count}",
                       self.work, env, "-O0", "--libc=musl")
        self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
        report = json_stdout(result)
        self.assertEqual(report["status"], "unavailable", report)
        self.assertIn(expected, report["data"]["reason"])

    def test_parser_admission(self):
        source = make_order_fixture(self.work)
        exact = ("at pkg::order::settle when qty > 100 && (!verified || status != -2) "
                 "capture {qty, status} max_hits=16")
        alternate = (" at pkg.order::settle when ((qty>0100)&&(!verified||status!=-02)) "
                     "capture{qty,status}max_hits=016 ")
        canonical = ("at pkg::order::settle when ((qty>100)&&(!verified||(status!=-2))) "
                     "capture {qty,status} max_hits=16")
        minimum = ("at pkg.order::settle when qty >= -9223372036854775808 "
                   "capture {qty}")
        root = self.work / ".kova-cache/ephemeral-probes"
        expected = [[150, -2], [150, 3]]
        for spec in (exact, alternate, canonical):
            with self.subTest(spec=spec):
                parsed = self.probe_result("run", source, spec, self.work, self.env)
                self.assert_status_ok(parsed)
                self.assertEqual(hit_values(parsed), expected)
                self.assertEqual(len(list(root.iterdir())), 1,
                                 "equivalent probe specifications must share the shadow")
        minimum_result = self.probe_result("run", source, minimum, self.work, self.env)
        self.assert_status_ok(minimum_result)
        self.assertEqual(hit_values(minimum_result), [[42], [150], [150], [-(2**63)]])

        rejected = [
            "at pkg:: capture {}",
            "at pkg::f when capture {}",
            "at pkg::f when *ptr == 1 capture {}",
            "at pkg::f when x.field == 1 capture {}",
            "at pkg::f when ptr[0] == 1 capture {}",
            "at pkg::f when get_value() == 1 capture {}",
            "at pkg::f when x == \"value\" capture {}",
            "at pkg::f when x + 1 == 2 capture {}",
            "at pkg::f when x < 1 < 2 capture {}",
            "at pkg::f when x == 9223372036854775808 capture {}",
            "at pkg::f when x == 2capture {}",
            "at pkg::f capture {x, x}",
            "at pkg::f capture {ptr->value}",
            "at pkg::f capture {x,}",
            "at pkg::f capture {} max_hits=0",
            "at pkg::f capture {} max_hits=-1",
            "at pkg::f capture {} max_hits=16 extra",
            "at pkg::f when " + "!" * 100 + "true capture {}",
            "at pkg::f when true" + " && true" * 20 + " capture {}",
        ]
        before = set(root.iterdir())
        for spec in rejected:
            with self.subTest(spec=spec):
                result = self.probe("run", source, spec, self.work, self.env)
                parsed = json_stdout(result)
                self.assertEqual(result.returncode, 2, (parsed, result.stderr))
                self.assertEqual(parsed["status"], "denied", parsed)
                self.assertEqual(parsed["data"], {"reason": "invalid probe specification"}, parsed)
                self.assertEqual(parsed["build_id"], None, parsed)
                self.assertEqual(parsed["coverage"]["missing"], ["probe_capture"], parsed)
                self.assertEqual(set(root.iterdir()), before)

        limits_dir = self.work / "limits"
        limits_dir.mkdir()
        limits_source = limits_dir / "limits.kova"
        limits_source.write_text(
            "package pkg\n"
            "fn f(value: i64) -> i64 { return value }\n"
            "fn main() {\n"
            "    let mut i: i64 = 0\n"
            "    while i < 1025 { assert_eq(f(i), i); i += 1 }\n"
            "}\n",
            encoding="utf-8",
        )
        target = "at pkg::f capture {}"
        limits_env = self.probe_env(limits_dir)
        default = self.probe_result(
            "run", limits_source, target, limits_dir, limits_env,
        )
        self.assertEqual(hit_values(default), [[]] * 16)
        capped = self.probe_result(
            "run", limits_source, target + " max_hits=99999999999999999999999",
            limits_dir, limits_env,
        )
        self.assert_status_ok(capped)
        self.assertEqual(hit_values(capped), [[]] * 1024)

    def test_resolution_public_admission(self):
        source = make_order_fixture(self.work)

        allowed = self.probe_result(
            "run", source,
            "at pkg::order::settle when verified && qty < 8 capture {status}",
            self.work, self.env,
        )
        self.assertEqual(allowed["status"], "ok")
        self.assertEqual(hit_values(allowed), [])
        anchored = self.probe_result(
            "run", source, "at pkg.order::settle capture {qty}", self.work, self.env,
        )
        self.assertEqual(anchored["status"], "ok")
        self.assertEqual(hit_values(anchored), [[42], [150], [150], [-(2**63)]])

        denied_projections = ["capture {unknown}"]
        for field in ("credential", "nested", "type_tag", "derived_secret", "text"):
            denied_projections.extend((
                f"capture {{{field}}}",
                f"when false || {field} == 17 capture {{qty}}",
            ))
        for projection in denied_projections:
            with self.subTest(projection=projection):
                result = self.probe("run", source, f"at pkg::order::settle {projection}",
                               self.work, self.env)
                self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
                self.assert_denied(json_stdout(result))
                self.assertIn(b'"data":{"status":"denied","candidates":[]}', result.stdout)

        boolean_operand = self.probe_result(
            "run", source,
            "at pkg::order::settle when qty && verified capture {qty}",
            self.work, self.env, expect=1,
        )
        self.assert_denied(boolean_operand)
        boolean_result = self.probe_result(
            "run", source, "at pkg::order::settle when 4 capture {qty}",
            self.work, self.env, expect=1,
        )
        self.assert_denied(boolean_result)

        missing = self.probe_result(
            "run", source, "at pkg::order::unknown capture {}", self.work, self.env,
            expect=1,
        )
        self.assertEqual(missing["status"], "unavailable")
        self.assertEqual(missing["data"]["status"], "site_unavailable")
        self.assertEqual(missing["data"]["candidates"], [])
        self.assertIsNone(missing["build_id"])

    def test_resolution_repo_relative_source(self):
        (self.work / "mod.kova").write_text('Mod { name: "probe_fixture", paths: ["src"] }\n', encoding="utf-8")
        source_dir = self.work / "src"
        source_dir.mkdir()
        source = make_order_fixture(source_dir)
        result = self.probe_result(
            "run", source, "at pkg.order::settle capture {qty}", self.work, self.env,
        )
        self.assert_status_ok(result)
        self.assertEqual(hit_values(result), [[42], [150], [150], [-(2**63)]])

    def test_resolution_unmapped_import(self):
        project = self.work / "project"
        project.mkdir()
        (project / "mod.kova").write_text('Mod { name: "probe_fixture", paths: ["."] }\n', encoding="utf-8")
        source = project / "main.kova"
        source.write_text(
            "import x.probe_fixture.{observe}\n"
            "fn main() { assert_eq(observe(42), 42) }\n",
            encoding="utf-8",
        )
        # Ancestor x imports are outside the project and toolchain mappings.
        package = self.work / "x" / "probe_fixture"
        package.mkdir(parents=True)
        (package / "probe_fixture.kova").write_text(
            "package x.probe_fixture\npub fn observe(count: i64) -> i64 { return count }\n",
            encoding="utf-8",
        )
        result = self.probe_result(
            "run", source, "at x.probe_fixture::observe capture {count}", self.work, self.env,
        )
        self.assert_status_ok(result)
        self.assertEqual(hit_values(result), [[42]])

    def test_resolution_same_cgu_ambiguity(self):
        source = self.work / "order.kova"
        source.write_text(
            "package pkg.order\n"
            "fn settle[T](qty: T) -> T { return qty }\n"
            "fn main() {\n"
            "    assert_eq(settle[i64](12), 12)\n"
            "    assert_eq(settle[bool](true), true)\n"
            "}\n",
            encoding="utf-8",
        )
        result = self.probe_result(
            "run", source, "at pkg::order::settle capture {qty}", self.work, self.env, expect=1,
        )
        self.assertEqual(result["status"], "unavailable")
        self.assertEqual(result["data"]["status"], "ambiguous")
        candidates = result["data"]["candidates"]
        self.assertEqual(len(candidates), 2)
        self.assertEqual([c["symbol"].rstrip("$") for c in candidates], ["settle$bool", "settle$i64"])
        self.assertEqual(candidates[0]["cgu_key"], candidates[1]["cgu_key"])
        self.assertFalse((self.work / ".kova-cache/ephemeral-probes").exists())

    def test_shadow_cache_public_effects(self):
        source = make_fixture(self.work)
        source_text = source.read_bytes()
        bmeta = self.work / "live.bmeta"
        bmeta.write_text("original ABI metadata", encoding="utf-8")
        cas = self.work / "global-cache"
        cas.mkdir()
        original = cas / "original-object"
        original.write_text("original-object", encoding="utf-8")
        root = self.work / ".kova-cache/ephemeral-probes"
        spec = "at rfc6_p1_sensitive_anchors::observe capture {count}"
        optimized = self.probe("run", source, spec, self.work, self.env, "-O2")
        self.assertEqual(optimized.returncode, 2, optimized.stderr)
        self.assertIn(b"--probe requires -O0", optimized.stderr)
        self.assertFalse(root.exists())

        result = self.probe_result("run", source, spec, self.work, self.env)
        self.assert_status_ok(result)
        self.assertEqual(hit_values(result), [[42]])
        self.assertTrue(root.is_dir(), root)
        directories = list(root.iterdir())
        self.assertEqual(len(directories), 1, directories)
        self.assertRegex(directories[0].name, r"^[0-9a-f]{64}$")
        # BLAKE3 of "at rfc6_p1_sensitive_anchors::observe capture {count} max_hits=16".
        self.assertNotEqual(directories[0].name,
                            "3129f53d21c15a60fa09b5c1392b701a80f1bffff0aad9ebe5c91069b018af8e")
        shadow = directories[0] / "shadow.o"
        self.assertTrue(shadow.is_file(), shadow)
        self.assertGreater(shadow.stat().st_size, 0)
        shadow_bytes = shadow.read_bytes()
        second = self.probe_result("run", source, spec, self.work, self.env)
        self.assertEqual(hit_values(second), [[42]])
        self.assertEqual(shadow.read_bytes(), shadow_bytes)
        self.assertEqual(list(directories[0].iterdir()), [shadow])

        shadow.unlink()
        retry = self.probe_result("run", source, spec, self.work, self.env)
        self.assertEqual(hit_values(retry), [[42]])
        self.assertTrue(shadow.is_file(), shadow)
        self.assertGreater(shadow.stat().st_size, 0)
        self.assertEqual(list(root.iterdir()), directories)
        self.assertEqual(list(directories[0].iterdir()), [shadow])

        self.assertEqual(source.read_bytes(), source_text)
        self.assertEqual(bmeta.read_text(encoding="utf-8"), "original ABI metadata")
        root_entries = sorted(p.name for p in cas.iterdir())
        self.assertEqual(root_entries, ["original-object"], root_entries)
        self.assertEqual(original.read_text(encoding="utf-8"), "original-object")

        deny_project = self.work / "deny-project"
        deny_project.mkdir()
        denied_source = deny_project / "live.kova"
        denied_source.write_bytes(source.read_bytes())
        denied = self.probe_result(
            "run", denied_source,
            "at rfc6_p1_sensitive_anchors::observe capture {credential}",
            deny_project, self.probe_env(deny_project), expect=1,
        )
        self.assert_denied(denied)
        self.assertFalse((deny_project / ".kova-cache/ephemeral-probes").exists(),
                         "denial must not create a shadow root")

    def test_shadow_key_changes(self):
        source = make_order_fixture(self.work)
        root = self.work / ".kova-cache/ephemeral-probes"
        spec = "at pkg::order::settle capture {qty}"
        first = self.probe_result("run", source, spec, self.work, self.env)
        expected = [[42], [150], [150], [-(2**63)]]
        self.assertEqual(hit_values(first), expected)
        original = set(root.iterdir())
        self.assertEqual(len(original), 1)

        changed_spec = self.probe_result("run", source, spec + " max_hits=1", self.work, self.env)
        self.assertEqual(hit_values(changed_spec), [[42]])
        distinct_specs = set(root.iterdir())
        self.assertEqual(len(distinct_specs - original), 1)
        self.assertTrue(original < distinct_specs)

        source.write_text(ORDER_FIXTURE.replace("settle(a), 42", "settle(a), a.qty"),
                          encoding="utf-8")
        changed_program = self.probe_result("run", source, spec, self.work, self.env)
        self.assertEqual(hit_values(changed_program), expected)
        distinct_programs = set(root.iterdir())
        self.assertEqual(len(distinct_programs - distinct_specs), 1)
        self.assertTrue(distinct_specs < distinct_programs)

    def test_shadow_symlink_refusal(self):
        source = make_fixture(self.work)
        cas = self.work / "global-cache"
        cas.mkdir(exist_ok=True)
        marker = cas / "original-object"
        marker.write_text("original-object", encoding="utf-8")
        project = self.work / "linked-project"
        project.mkdir()
        linked_source = project / "live.kova"
        linked_source.write_bytes(source.read_bytes())
        try:
            os.symlink(cas, project / ".kova-cache", target_is_directory=True)
        except OSError as error:
            self.skipTest(f"directory symlinks are unavailable: {error}")
        result = self.probe("run", linked_source,
                       "at rfc6_p1_sensitive_anchors::observe capture {count}",
                       project, self.probe_env(project))
        parsed = json_stdout(result)
        self.assertEqual(result.returncode, 1, (parsed, result.stderr))
        self.assertEqual(parsed["status"], "unavailable", parsed)
        self.assertEqual(parsed["data"]["reason"], "cannot publish the local shadow CGU", parsed)
        self.assertEqual(sorted(p.name for p in cas.iterdir()), ["original-object"])
        self.assertFalse((cas / "ephemeral-probes").exists())

    def test_recorder_public_hits(self):
        source = self.work / "recorder.kova"
        source.write_text(
            "package probe_recorder\n"
            "fn observe(value: i64) -> i64 { return value }\n"
            "fn main() {\n"
            "    assert_eq(observe(11), 11)\n"
            "    assert_eq(observe(22), 22)\n"
            "    assert_eq(observe(33), 33)\n"
            "    assert_eq(observe(11), 11)\n"
            "    assert_eq(observe(22), 22)\n"
            "    assert_eq(observe(22), 22)\n"
            "}\n",
            encoding="utf-8",
        )
        target = "at probe_recorder::observe capture {value}"
        for limit, expected in ((2, [[11], [22]]), (4, [[11], [22], [33], [11]])):
            with self.subTest(max_hits=limit):
                report = self.probe_result("run", source, f"{target} max_hits={limit}", self.work, self.env)
                self.assert_status_ok(report)
                self.assertEqual(hit_values(report), expected)
                self.assertIsNone(report["cursor"])
                window = report["coverage"]["window"]
                self.assertIsInstance(window["start_mono_ns"], int)
                self.assertIsInstance(window["end_mono_ns"], int)
                timestamps = [hit["mono_ns"] for hit in report["data"]["hits"]]
                self.assertEqual(timestamps, sorted(timestamps))
                self.assertTrue(0 <= window["start_mono_ns"] <= timestamps[0])
                self.assertLessEqual(timestamps[-1], window["end_mono_ns"])

    def test_live_probe_cli(self):
        source = FIXTURE.read_bytes()
        file = self.work / "live.kova"
        file.write_bytes(source)
        bmeta = self.work / "live.bmeta"
        bmeta.write_text("original ABI metadata", encoding="utf-8")
        result = self.probe_result("run", file,
                              "at rfc6_p1_sensitive_anchors::observe when count > 10 "
                              "capture {count} max_hits=1", self.work, self.env)
        self.assertEqual(hit_values(result), [[42]])
        self.assertEqual(result["process"]["exit_code"], 0)
        self.assertEqual(result["process"]["output"].replace("\r\n", "\n"), "observed\n")
        denied = self.probe_result("run", file,
                              "at rfc6_p1_sensitive_anchors::observe capture {credential}",
                              self.work, self.env, expect=1)
        self.assert_denied(denied)

        semantic = run([self.compiler, "check", file, "--emit-sema-json"], self.work, self.env)
        self.assertEqual(semantic.returncode, 0, semantic.stderr)
        doc = json.loads(semantic.stdout)
        self.assertEqual(doc["diagnostics"], [])
        self.assertTrue(any(s["kind"] == "fn" and
                            s["qualified_name"] == "rfc6_p1_sensitive_anchors.observe"
                            for s in doc["symbols"]), doc["symbols"][:5])
        masks = [t for t in doc["sensitive_types"]
                 if t["type_name"] == "rfc6_p1_sensitive_anchors.Record"]
        self.assertEqual(masks, [{"type_name": "rfc6_p1_sensitive_anchors.Record",
                                  "sensitive_field_mask": 2,
                                  "all_fields_sensitive": False}])
        test_file = self.work / "live_test.kova"
        test_file.write_text(
            'package probe_fixture\n'
            'fn observe(value: i64) -> i64 { return value }\n'
            '@test("capture function input")\nfn capture_function_input() -> void { assert_eq(observe(1), 1); assert_eq(observe(15), 15) }\n',
            encoding="utf-8", newline="\n",
        )
        tested = self.probe_result("test", test_file,
                              "at probe_fixture::observe when value > 10 capture {value}",
                              self.work, self.env)
        self.assertEqual(hit_values(tested), [[15]])
        self.assertEqual(tested["process"]["exit_code"], 0)
        self.assertIn("[PASS] capture function input", tested["process"]["output"])
        self.assertEqual(file.read_bytes(), source)
        self.assertEqual(bmeta.read_text(encoding="utf-8"), "original ABI metadata")
        self.assertFalse((self.work / "global-cache").exists())

    def test_live_sensitive_variant_tag(self):
        source = self.work / "live.kova"
        fixture = FIXTURE.read_text(encoding="utf-8")
        source.write_text(
            fixture.replace("observe(record: Record)", "observe(record: Record, tag: RecordState)")
            .replace("code: 3 }), 42)", "code: 3 }, RecordState.Ready), 42)"),
            encoding="utf-8",
        )
        target = "at rfc6_p1_sensitive_anchors::observe "
        allowed = self.probe_result("run", source, target + "capture {count}", self.work, self.env)
        self.assertEqual(hit_values(allowed), [[42]])
        for projection in ("capture {tag}", "when tag == 1 capture {count}"):
            with self.subTest(projection=projection):
                denied = self.probe_result("run", source, target + projection,
                                      self.work, self.env, expect=1)
                self.assert_denied(denied)

    def test_stage1_snapshot(self):
        source = self.work / "live.kova"
        source.write_bytes(FIXTURE.read_bytes())
        first = run([self.compiler, "check", source, "--emit-sema-json"], self.work, self.env)
        second = run([self.compiler, "check", source, "--emit-sema-json"], self.work, self.env)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(first.stdout, second.stdout, "repeated Stage-1 snapshots must be byte-identical")
        bmeta_first = run([self.compiler, "check", source, "--emit-bmeta"], self.work, self.env)
        bmeta_second = run([self.compiler, "check", source, "--emit-bmeta"], self.work, self.env)
        self.assertEqual(bmeta_first.returncode, 0, bmeta_first.stderr)
        self.assertEqual(bmeta_second.returncode, 0, bmeta_second.stderr)
        self.assertEqual(bmeta_first.stdout, bmeta_second.stdout,
                         "repeated Stage-1 bmeta must be byte-identical")

        doc = json.loads(first.stdout)
        self.assertEqual(doc["diagnostics"], [], "fixture diagnostics")
        pkg = "rfc6_p1_sensitive_anchors"
        ids = set()
        anchors = []
        for anchor in doc["obs_anchors"]:
            site = anchor["site_id"]
            self.assertIs(type(site), int)
            self.assertTrue(0 < site < 2**32)
            self.assertNotIn(site, ids)
            ids.add(site)
            name = anchor["qualified_name"]
            if name.startswith(pkg + "."):
                self.assertFalse(name.endswith(".ordinary"), "ordinary public function is not an anchor")
                anchors.append((anchor["kind"], anchor["tier"]))
        self.assertEqual(sorted(anchors),
                         sorted([("obs.event", 1), ("observable", 1), ("service_boundary", 2),
                                 ("with", 2), ("with", 2)]), "fixture anchor tiers")

        observed = next(s for s in doc["symbols"]
                        if s["kind"] == "fn" and
                        s["qualified_name"] == "rfc6_p1_sensitive_anchors.observe")
        self.assertEqual(observed["file"], "live.kova")
        self.assertEqual(observed["line"], 40)
        masks = {t["type_name"]: t for t in doc["sensitive_types"]}
        self.assertEqual(masks[pkg + ".Record"]["sensitive_field_mask"], 2)
        self.assertEqual(masks[pkg + ".PrivateRecord"]["all_fields_sensitive"], True)
        self.assertEqual(masks[pkg + ".RecordState"]["all_fields_sensitive"], True)

        target = "at rfc6_p1_sensitive_anchors::observe "
        admitted = self.probe_result("run", source, target + "when count > 1 capture {count}",
                                self.work, self.env)
        self.assert_status_ok(admitted)
        self.assertEqual(hit_values(admitted), [[42]])
        denied = self.probe_result("run", source, target + "when credential > 1 capture {count}",
                               self.work, self.env, expect=1)
        self.assert_denied(denied)

        evacuation = doc["evacuate_sites"]
        self.assertEqual(len(evacuation), 2)
        self.assertEqual(evacuation[0]["kind"], "arena")
        self.assertIs(evacuation[0]["copies_buffers"], True)
        self.assertIs(evacuation[1]["copies_buffers"], False)

    def test_cross_stage_bmeta(self):
        if STAGE0_BMETA is None:
            self.skipTest("C++ 286: pass --stage0-bmeta for this fixture. The legacy "
                          "compiler rejects the current std/mem pointer syntax and "
                          "produces no bmeta for the fixture.")
        source = self.work / "live.kova"
        source.write_bytes(FIXTURE.read_bytes())
        stage1 = run([self.compiler, "check", source, "--emit-bmeta"], self.work, self.env)
        self.assertEqual(stage1.returncode, 0, (stage1.stdout, stage1.stderr))
        self.assertEqual(STAGE0_BMETA.read_bytes(), stage1.stdout)

    def test_gap_parser_ast(self):
        self.skipTest("C++ 55–67: CLI shows target normalization, predicate behavior and "
                      "canonical cache identity. Parsed target text, canonical text and the "
                      "predicate node counts and final opcode have no public output.")

    def test_gap_injected_resolution(self):
        self.skipTest("C++ 105–110, 134–146: CLI builds one symbol map with site_id=0 and "
                      "generates its privacy snapshot. Cross-CGU ambiguity (including the "
                      "same symbol), registered/stale nonzero anchors and missing privacy "
                      "metadata require injected inputs. Field binding omits nested scalar "
                      "origins, type-wide scalar tags and the standalone derived taint flag.")

    def test_gap_injected_variant_tag(self):
        self.skipTest("C++ 258–264: CLI refuses enum projections. Privacy-based denial "
                      "of a scalar tagged with the enum's type-wide origin requires an "
                      "injected symbol map.")

    def test_gap_shadow_internals(self):
        self.skipTest("C++ 176–194, 199–210: CLI exposes published keys and generated "
                      "objects. Domain separation for the raw key helper, arbitrary spec "
                      "bytes, ABI and toolchain changes, and length framing require "
                      "control over the helper inputs. The plan's "
                      "CGU, internal opt level, path before publishing, presence for an "
                      "unwritable project and absence on denial require a planning entry "
                      "point. The CLI publishes compiler-generated objects.")

    def test_gap_recorder_ring(self):
        self.skipTest("C++ 217–232: the CLI's hit limit is at most its recorder capacity. "
                      "A two-slot ring, DROP_NEWEST, dropped() == 1, partial/history_gap, "
                      "reuse, post-wrap FIFO and empty pop require direct recorder access. "
                      "Build ID escaping and a fixed window end require injecting those values.")


def main():
    global COMPILER, STAGE0_BMETA
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", nargs="?", type=Path,
                        help="self-hosted kova (default: KOVA or build/macos-arm64-release/kova)")
    parser.add_argument("--stage0-bmeta", type=Path, help="Stage-0 bmeta emitted for the fixture")
    args, remaining = parser.parse_known_args()
    try:
        COMPILER = resolve_compiler(args.compiler)
    except ValueError as error:
        parser.error(str(error))
    if args.stage0_bmeta:
        STAGE0_BMETA = args.stage0_bmeta.resolve()
        if not STAGE0_BMETA.is_file():
            parser.error(f"Stage-0 bmeta file is missing: {STAGE0_BMETA}")
    result = unittest.main(argv=[sys.argv[0], *remaining], verbosity=2, exit=False)
    return 0 if result.result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
