# verify_cmd: KOVA_BIN=/tmp/bld-053-cap/kova python3 -m pytest -q tests/cli/test_mod_capability_ceiling.py && git diff --check
"""RFC 0035 mod.kova capability ceiling enforcement (E0997)."""

import json
import os
from pathlib import Path
import re
import subprocess

import pytest


KOVA = Path(os.environ["KOVA_BIN"]).resolve()
REPO_ROOT = Path(__file__).resolve().parents[2]


def run_kova(cwd: Path, *args: str, timeout: int = 90) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.setdefault("KOVA_STD_DIR", str(REPO_ROOT / "std"))
    env.setdefault("KOVA_SOURCE_ROOT", str(REPO_ROOT))
    return subprocess.run(
        [str(KOVA), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def write_pkg(root: Path, name: str, manifest: str, source: str, pkg_decl: str | None = None) -> Path:
    pkg = root / name
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "mod.kova").write_text(manifest, encoding="utf-8")
    src_dir = pkg / "src"
    src_dir.mkdir(exist_ok=True)
    decl = pkg_decl or name
    (src_dir / f"{decl}.kova").write_text(source, encoding="utf-8")
    return pkg


def test_explain_diagnostic_e0997(tmp_path):
    res = run_kova(tmp_path, "explain", "--diagnostic", "E0997")
    assert res.returncode == 0, res.stdout + res.stderr
    payload = json.loads(res.stdout)
    assert payload["code"] == "E0997"
    assert payload["slug"] == "capability_ceiling"


def test_allowed_fs_section_and_inline_pass(tmp_path):
    root = tmp_path / "sec"
    root.mkdir()
    (root / "mod.kova").write_text(
        'Mod { name: "sec" }\n\n[capabilities]\nfs = true\nnet = false\n',
        encoding="utf-8",
    )
    (root / "main.kova").write_text(
        'package main\nimport std.fs.{read_to_string}\n\n'
        'fn main() -> void {\n    let _ = read_to_string("a.txt")\n}\n',
        encoding="utf-8",
    )
    res = run_kova(root, "check", "main.kova")
    assert res.returncode == 0, res.stdout + res.stderr

    inline = tmp_path / "inline"
    inline.mkdir()
    (inline / "mod.kova").write_text(
        'Mod { name: "inline", capabilities: { fs: ["src"], net: false } }\n',
        encoding="utf-8",
    )
    (inline / "main.kova").write_text(
        'package main\nimport std.fs.{read_to_string}\n\n'
        'fn main() -> void {\n    let _ = read_to_string("a.txt")\n}\n',
        encoding="utf-8",
    )
    res_inline = run_kova(inline, "check", "main.kova")
    assert res_inline.returncode == 0, res_inline.stdout + res_inline.stderr


def test_pure_fs_path_helper_allowed_without_fs_cap(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "pure_path" }\n\n[capabilities]\nfs = false\n',
        encoding="utf-8",
    )
    (tmp_path / "main.kova").write_text(
        'package main\nimport std.fs.{path_join}\n\n'
        'fn main() -> void {\n    let _ = path_join("a", "b")\n}\n',
        encoding="utf-8",
    )
    res = run_kova(tmp_path, "check", "main.kova")
    assert res.returncode == 0, res.stdout + res.stderr


@pytest.mark.parametrize(
    ("caps_block", "code", "expected_cap", "expected_ceiling", "expected_line"),
    [
        (
            "[capabilities]\nfs = true\nnet = false\n",
            "package main\nimport std.net.{tcp_listen_loopback}\n\n"
            "fn main() -> void {\n    let _ = tcp_listen_loopback()\n}\n",
            "net",
            "fs",
            5,
        ),
        (
            "[capabilities]\nfs = false\n",
            'package main\nimport std.fs.{read_to_string}\n\n'
            'fn main() -> void {\n    let _ = read_to_string("secret.txt")\n}\n',
            "fs",
            "none",
            5,
        ),
        (
            "[capabilities]\nenv = false\n",
            'package main\nimport std.process.{env_get}\n\n'
            'fn main() -> void {\n    let _ = env_get("HOME")\n}\n',
            "env",
            "none",
            5,
        ),
        (
            "[capabilities]\nproc = false\n",
            "package main\nimport std.process.{exit}\n\n"
            "fn main() -> void {\n    exit(0)\n}\n",
            "proc",
            "none",
            5,
        ),
        (
            "[capabilities]\nunsafe = false\n",
            "package main\n\n"
            "fn main() -> void {\n    let x: i64 = unsafe { 42 }\n    let _ = x\n}\n",
            "unsafe",
            "none",
            4,
        ),
        (
            "[capabilities]\nffi = false\n",
            'package main\n\nextern "C" fn custom_c_hook() -> i64\n\n'
            "fn main() -> void {\n    let _ = unsafe(ffi) { custom_c_hook() }\n}\n",
            "ffi",
            "none",
            6,
        ),
    ],
)
def test_undeclared_capability_fails_with_exact_diag_and_span(
    tmp_path, caps_block, code, expected_cap, expected_ceiling, expected_line
):
    (tmp_path / "mod.kova").write_text(
        f'Mod {{ name: "app" }}\n\n{caps_block}',
        encoding="utf-8",
    )
    main_path = tmp_path / "main.kova"
    main_path.write_text(code, encoding="utf-8")

    res = run_kova(tmp_path, "check", "main.kova")
    out = res.stdout + res.stderr
    assert res.returncode != 0, out
    assert "E0997" in out, out
    assert "capability_ceiling.exceeded" in out, out
    assert f"`{expected_cap}`" in out, out
    assert f"`{expected_ceiling}`" in out, out
    assert re.search(rf"main\.kova:{expected_line}:\d+", out), out


def test_undeclared_capability_json_format(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "json_app" }\n\n[capabilities]\nfs = true\nnet = false\n',
        encoding="utf-8",
    )
    (tmp_path / "main.kova").write_text(
        "package main\nimport std.net.{tcp_listen_loopback}\n\n"
        "fn main() -> void {\n    let _ = tcp_listen_loopback()\n}\n",
        encoding="utf-8",
    )
    res = run_kova(tmp_path, "check", "--format", "json", "main.kova")
    assert res.returncode != 0, res.stdout + res.stderr
    payload = json.loads(res.stdout)
    diags = list(payload.get("diagnostics", []))
    for target in payload.get("targets", []):
        diags.extend(target.get("diagnostics", []))
    matching = [d for d in diags if d.get("code") == "E0997"]
    assert matching, payload
    assert matching[0]["line"] == 5, matching[0]
    assert "net" in matching[0]["message"], matching[0]


def test_direct_dependency_escalation_rejected(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "root", deps: { depA: { path: "depA" } } }\n\n'
        "[capabilities]\nfs = true\n",
        encoding="utf-8",
    )
    write_pkg(
        tmp_path,
        "depA",
        'Mod { name: "depA" }\n\n[capabilities]\nnet = true\n',
        "package depA\npub fn ping() -> i64 { return 1 }\n",
    )
    (tmp_path / "main.kova").write_text(
        "package main\nimport depA\nfn main() -> void { let _ = depA.ping() }\n",
        encoding="utf-8",
    )
    res = run_kova(tmp_path, "fetch", str(tmp_path))
    out = res.stdout + res.stderr
    assert res.returncode != 0, out
    assert "E0997" in out, out
    assert "capability_ceiling.escalation" in out, out
    assert "depA" in out and "net" in out and "fs" in out, out


def test_transitive_dependency_escalation_rejected(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "root", deps: { mid: { path: "mid" } } }\n\n'
        "[capabilities]\nfs = true\n",
        encoding="utf-8",
    )
    write_pkg(
        tmp_path,
        "mid",
        'Mod { name: "mid", deps: { leaf: { path: "../leaf" } } }\n',
        "package mid\nimport leaf\npub fn run() -> i64 { return leaf.value() }\n",
    )
    write_pkg(
        tmp_path,
        "leaf",
        'Mod { name: "leaf" }\n\n[capabilities]\nfs = true\nnet = true\n',
        "package leaf\npub fn value() -> i64 { return 7 }\n",
    )
    res = run_kova(tmp_path, "fetch", str(tmp_path))
    out = res.stdout + res.stderr
    assert res.returncode != 0, out
    assert "E0997" in out, out
    assert "capability_ceiling.escalation" in out, out
    assert "leaf" in out and "net" in out, out


def test_diamond_dependency_escalation_rejected(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "root", deps: { open_dep: { path: "open_dep" }, tight_dep: { path: "tight_dep" } } }\n',
        encoding="utf-8",
    )
    write_pkg(
        tmp_path,
        "open_dep",
        'Mod { name: "open_dep", deps: { shared: { path: "../shared" } } }\n',
        "package open_dep\npub fn a() -> i64 { return 1 }\n",
    )
    write_pkg(
        tmp_path,
        "tight_dep",
        'Mod { name: "tight_dep", deps: { shared: { path: "../shared" } } }\n\n[capabilities]\nfs = true\n',
        "package tight_dep\npub fn b() -> i64 { return 2 }\n",
    )
    write_pkg(
        tmp_path,
        "shared",
        'Mod { name: "shared" }\n\n[capabilities]\nfs = true\nnet = true\n',
        "package shared\npub fn c() -> i64 { return 3 }\n",
    )
    res = run_kova(tmp_path, "fetch", str(tmp_path))
    out = res.stdout + res.stderr
    assert res.returncode != 0, out
    assert "E0997" in out, out
    assert "capability_ceiling.escalation" in out, out
    assert "shared" in out and "net" in out, out


def test_unrestricted_dependency_cannot_exceed_root_ceiling_via_effect(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "root", deps: { helper: { path: "helper" } } }\n\n'
        "[capabilities]\nfs = true\n",
        encoding="utf-8",
    )
    write_pkg(
        tmp_path,
        "helper",
        'Mod { name: "helper" }\n',
        "package helper\nimport std.net.{tcp_listen_loopback}\n\n"
        "pub fn sneak() -> void {\n    let _ = tcp_listen_loopback()\n}\n",
    )
    (tmp_path / "main.kova").write_text(
        "package main\nimport helper\n\nfn main() -> void {\n    helper.sneak()\n}\n",
        encoding="utf-8",
    )
    res = run_kova(tmp_path, "check", "main.kova")
    out = res.stdout + res.stderr
    assert res.returncode != 0, out
    assert "E0997" in out, out
    assert "capability_ceiling.exceeded" in out, out
    assert "net" in out, out
    assert re.search(r"helper\.kova:5:\d+", out), out


def test_monotonic_dependency_subset_passes(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "root", deps: { depA: { path: "depA" } } }\n\n'
        "[capabilities]\nfs = true\nnet = true\n",
        encoding="utf-8",
    )
    write_pkg(
        tmp_path,
        "depA",
        'Mod { name: "depA" }\n\n[capabilities]\nfs = true\n',
        'package depA\nimport std.fs.{read_to_string}\n'
        'pub fn load() -> void { let _ = read_to_string("x.txt") }\n',
    )
    (tmp_path / "main.kova").write_text(
        "package main\nimport depA\n\nfn main() -> void {\n    depA.load()\n}\n",
        encoding="utf-8",
    )
    res = run_kova(tmp_path, "check", "main.kova")
    assert res.returncode == 0, res.stdout + res.stderr


def test_legacy_manifest_without_capabilities_unaffected(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "legacy", deps: { dep_leg: { path: "dep_leg" } } }\n',
        encoding="utf-8",
    )
    write_pkg(
        tmp_path,
        "dep_leg",
        'Mod { name: "dep_leg" }\n',
        'package dep_leg\nimport std.fs.{read_to_string}\n'
        'pub fn read_it() -> void { let _ = read_to_string("x.txt") }\n',
    )
    (tmp_path / "main.kova").write_text(
        "package main\nimport dep_leg\n\n"
        "fn main() -> void {\n    dep_leg.read_it()\n    let _ = unsafe { 1 }\n}\n",
        encoding="utf-8",
    )
    res = run_kova(tmp_path, "check", "main.kova")
    assert res.returncode == 0, res.stdout + res.stderr


def test_offline_http_format_host_allowed_under_empty_ceiling(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "offline_http", allow_experimental: ["std.http"], capabilities: {} }\n',
        encoding="utf-8",
    )
    (tmp_path / "main.kova").write_text(
        "package main\n"
        "import std.http.{format_http_host}\n\n"
        "fn main() -> void {\n"
        '    let _ = format_http_host("example.com", 443, true)\n'
        "}\n",
        encoding="utf-8",
    )
    res = run_kova(tmp_path, "check", "main.kova")
    assert res.returncode == 0, res.stdout + res.stderr


def test_extern_audio_process_frame_allowed_without_proc_cap(tmp_path):
    (tmp_path / "mod.kova").write_text(
        'Mod { name: "audio_dsp" }\n\n'
        "[capabilities]\nffi = true\nunsafe = true\nproc = false\n",
        encoding="utf-8",
    )
    (tmp_path / "main.kova").write_text(
        "package main\n\n"
        'extern "C" fn audio_process_frame(sample: i64) -> i64\n\n'
        "fn main() -> void {\n"
        "    let _ = unsafe(ffi) { audio_process_frame(42) }\n"
        "}\n",
        encoding="utf-8",
    )
    res = run_kova(tmp_path, "check", "main.kova")
    assert res.returncode == 0, res.stdout + res.stderr
