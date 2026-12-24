"""White-box regression tests for request-scoped CPU grant env restoration in daemon_handle_exec."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
EXE = ".exe" if os.name == "nt" else ""
COMPILER = Path(os.environ.get("KOVA_BIN", ROOT / "build" / f"kova{EXE}")).resolve()


HARNESS_SOURCE = """package kova_stage1

import stage1.daemon_protocol
import stage1.daemon_worker
import stage1.storage.vec.{DomainVec}
import std.mem.{ArenaMgr, ByteSize}
import std.text.{byte_at, byte_len, byte_slice}

extern "C" fn keel_read_file(path: String) -> String

fn format_env_opt(val: Option[String]) -> String {
    return match val {
        Some(text) => "SET:" + text,
        None => "UNSET",
    }
}

fn probe_exec(_argv: DomainVec[String], _exe: String) -> i64 {
    println("EXEC_CALLED=1")
    println("EXEC_KOVA_JOB_CORES=" + format_env_opt(daemon_env_get("KOVA_JOB_CORES")))
    println("EXEC_KEEL_CGU_COUNT=" + format_env_opt(daemon_env_get("KEEL_CGU_COUNT")))
    println("EXEC_PROBE_CLIENT=" + format_env_opt(daemon_env_get("R34_CLIENT_TAG")))
    return 0
}

fn noop_reset() {}

fn make_request(env: DomainVec[DaemonEnvPair]) -> DaemonRequest {
    let argv = DomainVec[String].new()
    argv.push("kova")
    argv.push("check")
    return DaemonRequest {
        op: "exec",
        mode: "",
        protocol_version: DAEMON_PROTOCOL_VERSION,
        compiler_digest: "r34-digest",
        cwd: "",
        argv: argv,
        env: env,
        session_id: "",
        workspace_root: "",
        target: "",
        hotpatch_sock: "",
        watch_paths: DomainVec[String].new(),
        entry_path: "",
        sysroot_path: "",
    }
}

fn run_one(env: DomainVec[DaemonEnvPair], orig_c_argv: i64) {
    let req = make_request(env)
    defer daemon_request_destroy(req)
    println("===REQ_START===")
    println("BEFORE_KOVA_JOB_CORES=" + format_env_opt(daemon_env_get("KOVA_JOB_CORES")))
    println("BEFORE_KEEL_CGU_COUNT=" + format_env_opt(daemon_env_get("KEEL_CGU_COUNT")))
    println("BEFORE_PROBE_CLIENT=" + format_env_opt(daemon_env_get("R34_CLIENT_TAG")))
    let resp = daemon_handle_exec(req, "kova", "r34-digest", 1, orig_c_argv, probe_exec, noop_reset)
    println("RESP=" + resp)
    println("AFTER_KOVA_JOB_CORES=" + format_env_opt(daemon_env_get("KOVA_JOB_CORES")))
    println("AFTER_KEEL_CGU_COUNT=" + format_env_opt(daemon_env_get("KEEL_CGU_COUNT")))
    println("AFTER_PROBE_CLIENT=" + format_env_opt(daemon_env_get("R34_CLIENT_TAG")))
    println("===REQ_END===")
}

fn run_suite() -> i64 {
    let spec_path = daemon_env_get("R34_CASE_FILE") ?? { "" }
    if spec_path == "" {
        println("ERR=missing R34_CASE_FILE")
        return 2
    }
    let content = unsafe { keel_read_file(spec_path) }
    let orig_args = DomainVec[String].new()
    defer orig_args.drop()
    orig_args.push("kova")
    let orig_storage = DomainVec[i64].new()
    let orig_c_argv = daemon_build_c_argv(orig_args, orig_storage)
    defer daemon_free_c_argv(orig_c_argv, orig_storage)
    if orig_c_argv == 0 {
        println("ERR=cannot allocate orig argv")
        return 3
    }

    let n = byte_len(content)
    let mut pos: i64 = 0
    let mut has_req = false
    let mut cur_env = DomainVec[DaemonEnvPair].new()
    while pos < n {
        let mut end = pos
        while end < n && byte_at(content, end) != 10 {
            end += 1
        }
        let mut line_end = end
        if line_end > pos && byte_at(content, line_end - 1) == 13 {
            line_end -= 1
        }
        let line = byte_slice(content, pos, line_end)
        pos = if end < n { end + 1 } else { n }
        if line == "---REQ---" {
            if has_req {
                run_one(cur_env, orig_c_argv)
                cur_env = DomainVec[DaemonEnvPair].new()
            }
            has_req = true
            continue
        }
        if !has_req || byte_len(line) == 0 { continue }
        let line_len = byte_len(line)
        let mut eq: i64 = -1
        let mut i: i64 = 0
        while i < line_len {
            if byte_at(line, i) == 61 {
                eq = i
                break
            }
            i += 1
        }
        if eq > 0 {
            let k = byte_slice(line, 0, eq)
            let v = byte_slice(line, eq + 1, line_len)
            cur_env.push(DaemonEnvPair { key: k, value: v })
        }
    }
    if has_req {
        run_one(cur_env, orig_c_argv)
    } else {
        cur_env.drop()
    }
    return 0
}

fn main() -> i64 {
    let arena = ArenaMgr.create(ByteSize.b(8388608))
    defer arena.destroy()
    with (mem: arena) { return run_suite() }
}
"""


INTERPOSE_C_SOURCE = r"""#define _GNU_SOURCE
#include <errno.h>
#include <stdlib.h>
#include <string.h>

static int fail_once_triggered = 0;

static int should_fail_grant(const char *name, const char *value) {
    if (fail_once_triggered || !name || !value) {
        return 0;
    }
    const char *target = getenv("R34_FAIL_SETENV_KEY");
    if (!target || target[0] == '\0') {
        return 0;
    }
    if (strcmp(name, target) == 0 && strcmp(value, "1") == 0) {
        fail_once_triggered = 1;
        return 1;
    }
    return 0;
}

#if defined(__APPLE__)
#define DYLD_INTERPOSE(_replacement, _replacee) \
    __attribute__((used)) static struct { \
        const void *replacement; \
        const void *replacee; \
    } _interpose_##_replacee __attribute__((section("__DATA,__interpose"))) = { \
        (const void *)(unsigned long)&_replacement, \
        (const void *)(unsigned long)&_replacee \
    };

static int r34_setenv(const char *name, const char *value, int overwrite) {
    if (should_fail_grant(name, value)) {
        errno = ENOMEM;
        return -1;
    }
    return setenv(name, value, overwrite);
}

DYLD_INTERPOSE(r34_setenv, setenv)
#else
#include <dlfcn.h>

typedef int (*setenv_fn)(const char *, const char *, int);

int setenv(const char *name, const char *value, int overwrite) {
    static setenv_fn real_setenv = NULL;
    if (!real_setenv) {
        real_setenv = (setenv_fn)dlsym(RTLD_NEXT, "setenv");
    }
    if (should_fail_grant(name, value)) {
        errno = ENOMEM;
        return -1;
    }
    return real_setenv(name, value, overwrite);
}
#endif
"""


def parse_request_blocks(stdout: str) -> list[dict[str, str]]:
    blocks: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in stdout.splitlines():
        if line == "===REQ_START===":
            current = {}
            continue
        if line == "===REQ_END===":
            if current is not None:
                blocks.append(current)
                current = None
            continue
        if current is not None and "=" in line:
            key, val = line.split("=", 1)
            current[key] = val
    return blocks


def format_spec(requests: list[list[tuple[str, str]]]) -> str:
    lines: list[str] = []
    for req_env in requests:
        lines.append("---REQ---")
        for key, value in req_env:
            lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"


@unittest.skipIf(os.name == "nt", "POSIX white-box daemon_handle_exec harness")
class DaemonGrantEnvRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not COMPILER.is_file():
            raise AssertionError(f"Set KOVA_BIN to a Stage-1 compiler ({COMPILER})")
        cls._build_dir = tempfile.TemporaryDirectory(prefix="kova-r34-grant-env-")
        cls.build_root = Path(cls._build_dir.name).resolve()
        cls.build_env = dict(
            os.environ,
            KEEL_INSTALLED_ROOT=str(ROOT),
            KEEL_SOURCE_ROOT=str(ROOT),
            KEEL_STD_DIR=str(ROOT / "std"),
            KOVA_STD_DIR=str(ROOT / "std"),
            KOVA_CACHE_GC_INTERVAL_SECONDS="disabled",
        )
        build_dir = COMPILER.parent
        rsp = build_dir / "keel_backend_libs.rsp"
        link_args: list[str] = []
        if rsp.is_file():
            cls.build_env["KEEL_BACKEND_RSP"] = str(rsp)
            for line in rsp.read_text(encoding="utf-8").splitlines():
                entry = line.strip()
                if entry:
                    link_args.append(f"--link-lib={entry}")
        obs_stub = build_dir / "libkova_rt_obs_stub.a"
        if obs_stub.is_file():
            link_args.append(f"--link-lib={obs_stub}")

        src = cls.build_root / "r34_daemon_grant_harness.kova"
        src.write_text(HARNESS_SOURCE, encoding="utf-8")
        cls.harness = cls.build_root / f"r34_daemon_grant_harness{EXE}"
        result = subprocess.run(
            [str(COMPILER), "build", str(src), "-o", str(cls.harness), "-O0", *link_args],
            cwd=cls.build_root,
            env=cls.build_env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        if result.returncode != 0 or not cls.harness.is_file():
            raise AssertionError(
                f"Failed to build R34 daemon grant harness:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )

        cls.interpose_lib: Path | None = None
        cc = shutil.which("cc") or shutil.which("clang") or shutil.which("gcc")
        if cc:
            c_src = cls.build_root / "r34_interpose.c"
            c_src.write_text(INTERPOSE_C_SOURCE, encoding="utf-8")
            if sys.platform == "darwin":
                out_lib = cls.build_root / "libr34_interpose.dylib"
                cc_cmd = [cc, "-dynamiclib", "-O2", "-o", str(out_lib), str(c_src)]
            else:
                out_lib = cls.build_root / "libr34_interpose.so"
                cc_cmd = [cc, "-shared", "-fPIC", "-O2", "-o", str(out_lib), str(c_src), "-ldl"]
            cc_res = subprocess.run(cc_cmd, cwd=cls.build_root, capture_output=True, text=True, timeout=60)
            if cc_res.returncode != 0 or not out_lib.is_file():
                raise AssertionError(
                    f"Failed to compile setenv interposer:\nstdout:\n{cc_res.stdout}\nstderr:\n{cc_res.stderr}"
                )
            cls.interpose_lib = out_lib

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_build_dir"):
            cls._build_dir.cleanup()

    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory(prefix="kova-r34-case-")
        self.addCleanup(td.cleanup)
        self.work = Path(td.name).resolve()

    def _run_case(
        self,
        *,
        initial_cores: str | None,
        initial_cgu: str | None,
        requests: list[list[tuple[str, str]]],
        extra_initial_env: dict[str, str] | None = None,
        fail_setenv_key: str | None = None,
    ) -> list[dict[str, str]]:
        spec_file = self.work / "requests.spec"
        spec_file.write_text(format_spec(requests), encoding="utf-8")

        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("KOVA_JOB_CORES", "KEEL_CGU_COUNT", "R34_CLIENT_TAG", "R34_FAIL_SETENV_KEY")
        }
        if initial_cores is not None:
            env["KOVA_JOB_CORES"] = initial_cores
        if initial_cgu is not None:
            env["KEEL_CGU_COUNT"] = initial_cgu
        if extra_initial_env:
            env.update(extra_initial_env)
        env["R34_CASE_FILE"] = str(spec_file)

        if fail_setenv_key is not None:
            self.assertIsNotNone(self.interpose_lib, "C compiler required to build setenv failure interposer")
            env["R34_FAIL_SETENV_KEY"] = fail_setenv_key
            if sys.platform == "darwin":
                env["DYLD_INSERT_LIBRARIES"] = str(self.interpose_lib)
            else:
                env["LD_PRELOAD"] = str(self.interpose_lib)

        proc = subprocess.run(
            [str(self.harness)],
            cwd=self.work,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        blocks = parse_request_blocks(proc.stdout)
        self.assertEqual(len(blocks), len(requests), proc.stdout)
        return blocks

    def test_both_unset_empty_request_restores_unset(self):
        (blk,) = self._run_case(initial_cores=None, initial_cgu=None, requests=[[]])
        self.assertEqual(blk["BEFORE_KOVA_JOB_CORES"], "UNSET")
        self.assertEqual(blk["BEFORE_KEEL_CGU_COUNT"], "UNSET")
        self.assertEqual(blk["EXEC_CALLED"], "1")
        self.assertEqual(blk["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertTrue(json.loads(blk["RESP"])["ok"], blk["RESP"])
        self.assertEqual(blk["AFTER_KOVA_JOB_CORES"], "UNSET")
        self.assertEqual(blk["AFTER_KEEL_CGU_COUNT"], "UNSET")

    def test_existing_values_empty_request_restores_values(self):
        (blk,) = self._run_case(initial_cores="8", initial_cgu="4", requests=[[]])
        self.assertEqual(blk["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertTrue(json.loads(blk["RESP"])["ok"], blk["RESP"])
        self.assertEqual(blk["AFTER_KOVA_JOB_CORES"], "SET:8")
        self.assertEqual(blk["AFTER_KEEL_CGU_COUNT"], "SET:4")

    def test_existing_values_nonempty_request_missing_both_keys(self):
        # Incremental client env (no PATH) and full snapshot client env (with PATH).
        for req_env in (
            [("R34_CLIENT_TAG", "inc")],
            [("PATH", os.environ.get("PATH", "/usr/bin")), ("R34_CLIENT_TAG", "snap")],
        ):
            with self.subTest(req_env=req_env):
                (blk,) = self._run_case(initial_cores="8", initial_cgu="4", requests=[req_env])
                self.assertEqual(blk["EXEC_KOVA_JOB_CORES"], "SET:1")
                self.assertEqual(blk["EXEC_KEEL_CGU_COUNT"], "SET:1")
                self.assertEqual(blk["EXEC_PROBE_CLIENT"], f"SET:{req_env[-1][1]}")
                self.assertTrue(json.loads(blk["RESP"])["ok"], blk["RESP"])
                self.assertEqual(blk["AFTER_KOVA_JOB_CORES"], "SET:8")
                self.assertEqual(blk["AFTER_KEEL_CGU_COUNT"], "SET:4")
                self.assertEqual(blk["AFTER_PROBE_CLIENT"], "UNSET")

    def test_existing_values_client_same_values(self):
        (blk,) = self._run_case(
            initial_cores="8",
            initial_cgu="4",
            requests=[[("KOVA_JOB_CORES", "8"), ("KEEL_CGU_COUNT", "4")]],
        )
        self.assertEqual(blk["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertTrue(json.loads(blk["RESP"])["ok"], blk["RESP"])
        self.assertEqual(blk["AFTER_KOVA_JOB_CORES"], "SET:8")
        self.assertEqual(blk["AFTER_KEEL_CGU_COUNT"], "SET:4")

    def test_existing_values_client_different_values(self):
        (blk,) = self._run_case(
            initial_cores="8",
            initial_cgu="4",
            requests=[[("KOVA_JOB_CORES", "16"), ("KEEL_CGU_COUNT", "2")]],
        )
        self.assertEqual(blk["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertTrue(json.loads(blk["RESP"])["ok"], blk["RESP"])
        self.assertEqual(blk["AFTER_KOVA_JOB_CORES"], "SET:8")
        self.assertEqual(blk["AFTER_KEEL_CGU_COUNT"], "SET:4")

    def test_one_key_unset_mixed_request_exact_per_key_restore(self):
        (blk_a,) = self._run_case(
            initial_cores="8",
            initial_cgu=None,
            requests=[[("KEEL_CGU_COUNT", "3"), ("R34_CLIENT_TAG", "mix_a")]],
        )
        self.assertEqual(blk_a["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk_a["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertEqual(blk_a["AFTER_KOVA_JOB_CORES"], "SET:8")
        self.assertEqual(blk_a["AFTER_KEEL_CGU_COUNT"], "UNSET")
        self.assertEqual(blk_a["AFTER_PROBE_CLIENT"], "UNSET")

        (blk_b,) = self._run_case(
            initial_cores=None,
            initial_cgu="4",
            requests=[[("KOVA_JOB_CORES", "12"), ("R34_CLIENT_TAG", "mix_b")]],
        )
        self.assertEqual(blk_b["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk_b["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertEqual(blk_b["AFTER_KOVA_JOB_CORES"], "UNSET")
        self.assertEqual(blk_b["AFTER_KEEL_CGU_COUNT"], "SET:4")
        self.assertEqual(blk_b["AFTER_PROBE_CLIENT"], "UNSET")

    def test_empty_string_values_preserved_distinct_from_unset(self):
        (blk,) = self._run_case(initial_cores="", initial_cgu="", requests=[[]])
        self.assertEqual(blk["BEFORE_KOVA_JOB_CORES"], "SET:")
        self.assertEqual(blk["BEFORE_KEEL_CGU_COUNT"], "SET:")
        self.assertEqual(blk["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertTrue(json.loads(blk["RESP"])["ok"], blk["RESP"])
        self.assertEqual(blk["AFTER_KOVA_JOB_CORES"], "SET:")
        self.assertEqual(blk["AFTER_KEEL_CGU_COUNT"], "SET:")

    def test_two_consecutive_requests_no_cross_request_pollution(self):
        blk1, blk2 = self._run_case(
            initial_cores="8",
            initial_cgu=None,
            requests=[
                [("KOVA_JOB_CORES", "16"), ("KEEL_CGU_COUNT", "6"), ("R34_CLIENT_TAG", "first")],
                [("R34_CLIENT_TAG", "second")],
            ],
        )
        self.assertEqual(blk1["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk1["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertEqual(blk1["EXEC_PROBE_CLIENT"], "SET:first")
        self.assertEqual(blk1["AFTER_KOVA_JOB_CORES"], "SET:8")
        self.assertEqual(blk1["AFTER_KEEL_CGU_COUNT"], "UNSET")
        self.assertEqual(blk1["AFTER_PROBE_CLIENT"], "UNSET")

        self.assertEqual(blk2["BEFORE_KOVA_JOB_CORES"], "SET:8")
        self.assertEqual(blk2["BEFORE_KEEL_CGU_COUNT"], "UNSET")
        self.assertEqual(blk2["BEFORE_PROBE_CLIENT"], "UNSET")
        self.assertEqual(blk2["EXEC_KOVA_JOB_CORES"], "SET:1")
        self.assertEqual(blk2["EXEC_KEEL_CGU_COUNT"], "SET:1")
        self.assertEqual(blk2["EXEC_PROBE_CLIENT"], "SET:second")
        self.assertEqual(blk2["AFTER_KOVA_JOB_CORES"], "SET:8")
        self.assertEqual(blk2["AFTER_KEEL_CGU_COUNT"], "UNSET")
        self.assertEqual(blk2["AFTER_PROBE_CLIENT"], "UNSET")

    def test_second_grant_write_failure_rolls_back_first_key_and_client_env(self):
        # Case A: empty request with pre-existing values.
        (blk_a,) = self._run_case(
            initial_cores="8",
            initial_cgu="4",
            requests=[[]],
            fail_setenv_key="KEEL_CGU_COUNT",
        )
        resp_a = json.loads(blk_a["RESP"])
        self.assertFalse(resp_a["ok"], resp_a)
        self.assertIn("cannot apply CPU grant", resp_a["error"])
        self.assertNotIn("EXEC_CALLED", blk_a)
        self.assertEqual(blk_a["AFTER_KOVA_JOB_CORES"], "SET:8")
        self.assertEqual(blk_a["AFTER_KEEL_CGU_COUNT"], "SET:4")

        # Case B: unset first key + client env mutations must all roll back cleanly.
        (blk_b,) = self._run_case(
            initial_cores=None,
            initial_cgu="4",
            requests=[[("KOVA_JOB_CORES", "16"), ("R34_CLIENT_TAG", "rollback_me")]],
            fail_setenv_key="KEEL_CGU_COUNT",
        )
        resp_b = json.loads(blk_b["RESP"])
        self.assertFalse(resp_b["ok"], resp_b)
        self.assertIn("cannot apply CPU grant", resp_b["error"])
        self.assertNotIn("EXEC_CALLED", blk_b)
        self.assertEqual(blk_b["AFTER_KOVA_JOB_CORES"], "UNSET")
        self.assertEqual(blk_b["AFTER_KEEL_CGU_COUNT"], "SET:4")
        self.assertEqual(blk_b["AFTER_PROBE_CLIENT"], "UNSET")


if __name__ == "__main__":
    unittest.main()
