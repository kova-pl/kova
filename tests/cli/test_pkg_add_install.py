"""End-to-end CLI tests for RFC 0044 `kova add` and `kova install` (KOV-1723).

Uses only local directories and local bare Git repositories (zero network access).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


def _kova_bin() -> Path:
    return Path(os.environ["KOVA_BIN"]).resolve(strict=True)


def _git(cwd: Path, *args: str) -> str:
    env = os.environ.copy()
    env.setdefault("GIT_AUTHOR_NAME", "Kova Test")
    env.setdefault("GIT_AUTHOR_EMAIL", "test@kova.invalid")
    env.setdefault("GIT_COMMITTER_NAME", "Kova Test")
    env.setdefault("GIT_COMMITTER_EMAIL", "test@kova.invalid")
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, (
        f"git {args} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    return proc.stdout.strip()


def _run_kova(
    cwd: Path, *args: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["KOVA_NO_CACHE"] = "1"
    env["KEEL_GLOBAL_CACHE"] = "0"
    for var in (
        "KOVA_GLOBAL_CACHE",
        "KOVA_CACHE_DIR",
        "KOVA_GLOBAL_CACHE_DIR",
        "KEEL_CACHE_DIR",
        "KEEL_GLOBAL_CACHE_DIR",
    ):
        env.pop(var, None)
    if env_extra:
        env.update(env_extra)
    return subprocess.run(
        [str(_kova_bin()), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _pkg_fingerprint(name: str, high: int) -> str:
    checksum = 2166136261
    for b in name.encode("utf-8"):
        checksum = ((checksum ^ b) * 16777619) & 0xFFFFFFFF
    return f"0x{((high << 32) | checksum):016x}"


def _make_bare_monorepo(
    tmp_path: Path, name: str, object_format: str
) -> tuple[Path, str, str]:
    work = tmp_path / f"{name}-work"
    work.mkdir(parents=True)
    _git(work, "init", f"--object-format={object_format}", "-b", "main")

    (work / "README.md").write_text("root outside packages\n", encoding="utf-8")

    alpha = work / "pkgs" / "alpha"
    alpha.mkdir(parents=True)
    (alpha / "mod.kova").write_text(
        'Mod { name: "alpha", version: "0.1.0" }\n', encoding="utf-8"
    )
    (alpha / "alpha.kova").write_text(
        "package alpha\npub fn value() -> i64 { return 19 }\n", encoding="utf-8"
    )

    _git(work, "add", ".")
    _git(work, "commit", "-m", "v0.1.0")
    rev1 = _git(work, "rev-parse", "HEAD")
    _git(work, "tag", "v0.1.0")

    (alpha / "mod.kova").write_text(
        'Mod { name: "alpha", version: "0.2.0" }\n', encoding="utf-8"
    )
    (alpha / "alpha.kova").write_text(
        "package alpha\npub fn value() -> i64 { return 42 }\n", encoding="utf-8"
    )
    _git(work, "add", ".")
    _git(work, "commit", "-m", "v0.2.0")
    rev2 = _git(work, "rev-parse", "HEAD")

    bare = tmp_path / f"{name}.git"
    _git(tmp_path, "clone", "--bare", str(work), str(bare))
    return bare, rev1, rev2


def test_add_path_and_dev_updates_manifest_lock_and_json(tmp_path: Path):
    lib = tmp_path / "mylib"
    lib.mkdir()
    (lib / "mod.kova").write_text(
        'Mod { name: "mylib", version: "0.3.0" }\n', encoding="utf-8"
    )
    (lib / "mylib.kova").write_text(
        "package mylib\npub fn num() -> i64 { return 7 }\n", encoding="utf-8"
    )

    devlib = tmp_path / "devlib"
    devlib.mkdir()
    (devlib / "mod.kova").write_text(
        'Mod { name: "devlib", version: "0.1.0" }\n', encoding="utf-8"
    )
    (devlib / "devlib.kova").write_text(
        "package devlib\npub fn helper() -> i64 { return 3 }\n", encoding="utf-8"
    )

    app = tmp_path / "app"
    app.mkdir()
    (app / "mod.kova").write_text(
        'Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8"
    )
    (app / "main.kova").write_text(
        "package main\nimport mylib\npub fn main() -> i64 { return mylib.num() - 7 }\n",
        encoding="utf-8",
    )

    res = _run_kova(app, "add", "--path", "../mylib", "--json")
    assert res.returncode == 0, res.stdout + res.stderr
    data = json.loads(res.stdout)
    assert data["command"] == "add"
    assert data["status"] == "ok"
    assert data["package"] == "mylib"
    assert data["version"] == "0.3.0"
    assert data["source"] == "path"
    assert data["path"] == "../mylib"
    assert data["hash"].startswith("blake3-")
    assert data["dev"] is False
    assert data["manifest_changed"] is True
    assert data["lock_changed"] is True

    # Adding the same dependency again is idempotent.
    res_again = _run_kova(app, "add", "--path", "../mylib", "--json")
    assert res_again.returncode == 0, res_again.stdout + res_again.stderr
    data_again = json.loads(res_again.stdout)
    assert data_again["manifest_changed"] is False
    assert data_again["lock_changed"] is False

    # Add a dev dependency under dev_deps.
    res_dev = _run_kova(app, "add", "--path", "../devlib", "--dev", "--json")
    assert res_dev.returncode == 0, res_dev.stdout + res_dev.stderr
    data_dev = json.loads(res_dev.stdout)
    assert data_dev["dev"] is True
    assert data_dev["package"] == "devlib"
    assert "dev_deps" in (app / "mod.kova").read_text(encoding="utf-8")

    # Verify kova install --frozen --json succeeds without mutating kova.lock.
    lock_before = (app / "kova.lock").read_text(encoding="utf-8")
    inst = _run_kova(app, "install", "--frozen", "--json")
    assert inst.returncode == 0, inst.stdout + inst.stderr
    inst_data = json.loads(inst.stdout)
    assert inst_data["command"] == "install"
    assert inst_data["status"] == "ok"
    assert inst_data["frozen"] is True
    assert inst_data["lockfile_changed"] is False
    assert inst_data["packages"] == 2
    assert (app / "kova.lock").read_text(encoding="utf-8") == lock_before

    ran = _run_kova(app, "run", "main.kova")
    assert ran.returncode == 0, ran.stdout + ran.stderr


@pytest.mark.parametrize("object_format,expected_len", [("sha1", 40), ("sha256", 64)])
def test_add_local_bare_git_rev_subdir_dual_hash_and_install(
    tmp_path: Path, object_format: str, expected_len: int
):
    bare, rev1, rev2 = _make_bare_monorepo(tmp_path, f"mono-{object_format}", object_format)
    assert len(rev1) == expected_len
    assert len(rev2) == expected_len

    app = tmp_path / f"app-{object_format}"
    app.mkdir()
    (app / "mod.kova").write_text(
        'Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8"
    )
    (app / "main.kova").write_text(
        "package main\nimport alpha\npub fn main() -> i64 { return alpha.value() - 19 }\n",
        encoding="utf-8",
    )

    # Pin rev1 using a short prefix; mod.kova and kova.lock must record the canonical full OID.
    added = _run_kova(
        app,
        "add",
        str(bare),
        "--rev",
        rev1[:12],
        "--subdir",
        "pkgs/alpha",
        "--json",
    )
    assert added.returncode == 0, added.stdout + added.stderr
    data = json.loads(added.stdout)
    assert data["command"] == "add"
    assert data["status"] == "ok"
    assert data["package"] == "alpha"
    assert data["version"] == "0.1.0"
    assert data["source"] == "git"
    assert data["subdir"] == "pkgs/alpha"
    assert data["rev"] == rev1
    assert len(data["rev"]) == expected_len
    assert data["object_format"] == object_format
    assert data["hash"].startswith("blake3-")

    manifest_text = (app / "mod.kova").read_text(encoding="utf-8")
    assert rev1 in manifest_text
    assert 'subdir: "pkgs/alpha"' in manifest_text

    lock_obj = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert len(lock_obj["packages"]) == 1
    pkg = lock_obj["packages"][0]
    assert pkg["rev"] == rev1
    assert pkg["object_format"] == object_format
    assert pkg["subdir"] == "pkgs/alpha"
    assert pkg["hash"] == data["hash"]

    # kova install --frozen --offline succeeds using the local cache.
    inst = _run_kova(app, "install", "--frozen", "--offline", "--json")
    assert inst.returncode == 0, inst.stdout + inst.stderr
    inst_data = json.loads(inst.stdout)
    assert inst_data["frozen"] is True
    assert inst_data["offline"] is True
    assert inst_data["lockfile_changed"] is False
    assert inst_data["packages"] == 1

    # Upgrade to rev2 with `kova add <repo> --rev <rev2> --subdir pkgs/alpha`.
    upgraded = _run_kova(
        app,
        "add",
        str(bare),
        "--rev",
        rev2,
        "--subdir",
        "pkgs/alpha",
        "--json",
    )
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    up_data = json.loads(upgraded.stdout)
    assert up_data["rev"] == rev2
    assert up_data["version"] == "0.2.0"
    assert up_data["object_format"] == object_format

    (app / "main.kova").write_text(
        "package main\nimport alpha\npub fn main() -> i64 { return alpha.value() - 42 }\n",
        encoding="utf-8",
    )
    ran = _run_kova(app, "run", "main.kova")
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_install_rejects_tampered_lock_hash_fingerprint_and_truncated_sha256_oid(
    tmp_path: Path,
):
    bare, rev1, _ = _make_bare_monorepo(tmp_path, "tamper-sha256", "sha256")
    app = tmp_path / "app-tamper"
    app.mkdir()
    (app / "mod.kova").write_text(
        'Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8"
    )

    added = _run_kova(app, "add", str(bare), "--rev", rev1, "--subdir", "pkgs/alpha")
    assert added.returncode == 0, added.stdout + added.stderr

    lock_path = app / "kova.lock"
    orig_text = lock_path.read_text(encoding="utf-8")
    orig_obj = json.loads(orig_text)

    # 1. Tampered BLAKE3 hash must fail closed.
    tampered_hash = json.loads(orig_text)
    tampered_hash["packages"][0]["hash"] = "blake3-" + ("0" * 64)
    lock_path.write_text(json.dumps(tampered_hash, indent=2) + "\n", encoding="utf-8")
    res_hash = _run_kova(app, "install", "--frozen")
    assert res_hash.returncode != 0
    assert "mismatch" in (res_hash.stdout + res_hash.stderr).lower()

    # 2a. Invalid fingerprint format must fail closed.
    tampered_fp = json.loads(orig_text)
    tampered_fp["packages"][0]["fingerprint"] = "0x000000000000dead"
    lock_path.write_text(json.dumps(tampered_fp, indent=2) + "\n", encoding="utf-8")
    res_fp = _run_kova(app, "install", "--frozen")
    assert res_fp.returncode != 0
    assert "fingerprint" in (res_fp.stdout + res_fp.stderr).lower()

    # 2b. Valid-checksum but wrong fingerprint must fail closed (zero silent mismatch).
    wrong_fp = json.loads(orig_text)
    wrong_fp["packages"][0]["fingerprint"] = _pkg_fingerprint("alpha", 0x12345678)
    lock_path.write_text(json.dumps(wrong_fp, indent=2) + "\n", encoding="utf-8")
    res_wrong_fp = _run_kova(app, "install", "--frozen")
    assert res_wrong_fp.returncode != 0
    assert "mismatch" in (res_wrong_fp.stdout + res_wrong_fp.stderr).lower() or "identity" in (
        res_wrong_fp.stdout + res_wrong_fp.stderr
    ).lower()

    # 3. Truncated 40-char SHA-256 commit OID must fail with lock.git_oid_format_mismatch.
    truncated = json.loads(orig_text)
    truncated["packages"][0]["rev"] = orig_obj["packages"][0]["rev"][:40]
    lock_path.write_text(json.dumps(truncated, indent=2) + "\n", encoding="utf-8")
    res_oid = _run_kova(app, "install", "--frozen")
    assert res_oid.returncode != 0
    assert "lock.git_oid_format_mismatch" in (res_oid.stdout + res_oid.stderr)

    # Restore original lock and verify clean install passes again.
    lock_path.write_text(orig_text, encoding="utf-8")
    res_ok = _run_kova(app, "install", "--frozen")
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr


def test_install_frozen_missing_lock_and_offline_cache_miss_fail_closed(tmp_path: Path):
    bare, rev1, _ = _make_bare_monorepo(tmp_path, "offline-sha1", "sha1")
    app = tmp_path / "app-missing-lock"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    alpha: {{ git: "{bare.as_posix()}", rev: "{rev1}", subdir: "pkgs/alpha" }}\n'
        f'  }}\n}}\n',
        encoding="utf-8",
    )

    res_frozen = _run_kova(app, "install", "--frozen")
    assert res_frozen.returncode != 0
    assert "kova.lock" in (res_frozen.stdout + res_frozen.stderr)

    res_offline_add = _run_kova(
        app, "add", str(bare), "--rev", rev1, "--subdir", "pkgs/alpha", "--offline"
    )
    assert res_offline_add.returncode != 0
    assert "offline" in (res_offline_add.stdout + res_offline_add.stderr).lower()

    # Plain install fetches and creates kova.lock; removing .kova-cache breaks --offline.
    res_install = _run_kova(app, "install")
    assert res_install.returncode == 0, res_install.stdout + res_install.stderr
    assert (app / "kova.lock").is_file()

    shutil.rmtree(app / ".kova-cache", ignore_errors=True)
    res_offline_miss = _run_kova(app, "install", "--offline")
    assert res_offline_miss.returncode != 0
    assert "offline" in (res_offline_miss.stdout + res_offline_miss.stderr).lower()


def test_add_guards_bare_registry_name_frozen_and_rollback(tmp_path: Path):
    app = tmp_path / "app-guards"
    app.mkdir()
    orig_manifest = 'Mod { name: "app", version: "0.1.0" }\n'
    (app / "mod.kova").write_text(orig_manifest, encoding="utf-8")

    res_bare = _run_kova(app, "add", "some_pkg")
    assert res_bare.returncode != 0
    assert "kova-pl/registry" in (res_bare.stdout + res_bare.stderr)
    assert (app / "mod.kova").read_text(encoding="utf-8") == orig_manifest

    res_bare_off = _run_kova(app, "add", "some_pkg", "--offline")
    assert res_bare_off.returncode != 0
    assert "kova-pl/registry" in (res_bare_off.stdout + res_bare_off.stderr)
    assert "--offline" in (res_bare_off.stdout + res_bare_off.stderr)

    res_frozen = _run_kova(app, "add", "--path", "../missing", "--frozen")
    assert res_frozen.returncode != 0
    assert "--frozen" in (res_frozen.stdout + res_frozen.stderr)
    assert (app / "mod.kova").read_text(encoding="utf-8") == orig_manifest


def test_add_path_offline_allows_local_and_rejects_git_transitive_dep(tmp_path: Path):
    bare, rev1, _ = _make_bare_monorepo(tmp_path, "trans-git", "sha1")

    local = tmp_path / "local_only"
    local.mkdir()
    (local / "mod.kova").write_text(
        'Mod { name: "local_only", version: "0.1.0" }\n', encoding="utf-8"
    )
    (local / "local_only.kova").write_text(
        "package local_only\npub fn ok() -> i64 { return 0 }\n", encoding="utf-8"
    )

    with_git = tmp_path / "with_git"
    with_git.mkdir()
    (with_git / "mod.kova").write_text(
        f'Mod {{\n  name: "with_git",\n  version: "0.1.0",\n  deps: {{\n'
        f'    alpha: {{ git: "{bare.as_posix()}", rev: "{rev1}", subdir: "pkgs/alpha" }}\n'
        f'  }}\n}}\n',
        encoding="utf-8",
    )

    app = tmp_path / "app-path-off"
    app.mkdir()
    (app / "mod.kova").write_text(
        'Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8"
    )

    ok_res = _run_kova(app, "add", "--path", "../local_only", "--offline", "--json")
    assert ok_res.returncode == 0, ok_res.stdout + ok_res.stderr
    assert json.loads(ok_res.stdout)["package"] == "local_only"
    manifest_after_ok = (app / "mod.kova").read_text(encoding="utf-8")

    bad_res = _run_kova(app, "add", "--path", "../with_git", "--offline")
    assert bad_res.returncode != 0
    assert "offline" in (bad_res.stdout + bad_res.stderr).lower()
    # Atomic guard must leave mod.kova untouched on failure.
    assert (app / "mod.kova").read_text(encoding="utf-8") == manifest_after_ok


def test_tampered_path_fingerprint_rejected_by_install_and_add(tmp_path: Path):
    lib_a = tmp_path / "lib_a"
    lib_a.mkdir()
    (lib_a / "mod.kova").write_text(
        'Mod { name: "lib_a", version: "0.1.0" }\n', encoding="utf-8"
    )
    (lib_a / "lib_a.kova").write_text(
        "package lib_a\npub fn a() -> i64 { return 1 }\n", encoding="utf-8"
    )

    lib_b = tmp_path / "lib_b"
    lib_b.mkdir()
    (lib_b / "mod.kova").write_text(
        'Mod { name: "lib_b", version: "0.1.0" }\n', encoding="utf-8"
    )
    (lib_b / "lib_b.kova").write_text(
        "package lib_b\npub fn b() -> i64 { return 2 }\n", encoding="utf-8"
    )

    app = tmp_path / "app-fp"
    app.mkdir()
    (app / "mod.kova").write_text(
        'Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8"
    )

    added_a = _run_kova(app, "add", "--path", "../lib_a")
    assert added_a.returncode == 0, added_a.stdout + added_a.stderr
    manifest_before_b = (app / "mod.kova").read_text(encoding="utf-8")

    lock_path = app / "kova.lock"
    orig_lock = lock_path.read_text(encoding="utf-8")
    tampered = json.loads(orig_lock)
    tampered["packages"][0]["fingerprint"] = _pkg_fingerprint("lib_a", 0x22222222)
    lock_path.write_text(json.dumps(tampered, indent=2) + "\n", encoding="utf-8")

    # kova install --frozen must reject the tampered path fingerprint (even with valid checksum).
    res_inst = _run_kova(app, "install", "--frozen")
    assert res_inst.returncode != 0
    assert "mismatch" in (res_inst.stdout + res_inst.stderr).lower()

    # kova add of another dep must reject tampered lockfile and roll back mod.kova.
    res_add = _run_kova(app, "add", "--path", "../lib_b")
    assert res_add.returncode != 0
    assert "mismatch" in (res_add.stdout + res_add.stderr).lower()
    assert (app / "mod.kova").read_text(encoding="utf-8") == manifest_before_b


def test_r1_preserve_dep_config_comments_and_reject_incompatible_constraints(tmp_path: Path):
    bare, rev1, rev2 = _make_bare_monorepo(tmp_path, "preserve-sha1", "sha1")
    app = tmp_path / "app-preserve"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n'
        f'  name: "app",\n'
        f'  version: "0.1.0",\n'
        f'  deps: {{\n'
        f'    // keep outer comment\n'
        f'    alpha: {{ git: "{bare.as_posix()}", tag: "v0.1.0", subdir: "pkgs/alpha", lazy: true, version: "0.1.0", options: {{ debug: true }} /* keep inner */ }},\n'
        f'  }}\n'
        f'}}\n',
        encoding="utf-8",
    )

    # Re-add with rev1 (v0.1.0): must preserve lazy, options, version, and comments.
    upgraded = _run_kova(
        app, "add", str(bare), "--rev", rev1, "--subdir", "pkgs/alpha", "--json"
    )
    assert upgraded.returncode == 0, upgraded.stdout + upgraded.stderr
    text = (app / "mod.kova").read_text(encoding="utf-8")
    assert rev1 in text
    assert 'tag: "v0.1.0"' not in text
    assert "lazy: true" in text
    assert 'version: "0.1.0"' in text
    assert "options: { debug: true }" in text
    assert "// keep outer comment" in text
    assert "/* keep inner */" in text

    # Incompatible retained version constraint (0.1.0 vs rev2 0.2.0) must fail closed.
    bad = _run_kova(app, "add", str(bare), "--rev", rev2, "--subdir", "pkgs/alpha")
    assert bad.returncode != 0
    assert "version" in (bad.stdout + bad.stderr).lower()
    assert (app / "mod.kova").read_text(encoding="utf-8") == text


def test_r1_offline_path_keeps_offline_strict_and_offline_git_rejects_selectors(tmp_path: Path):
    bare, rev1, _ = _make_bare_monorepo(tmp_path, "offline-sel", "sha1")
    local = tmp_path / "local_extra"
    local.mkdir()
    (local / "mod.kova").write_text(
        'Mod { name: "local_extra", version: "0.1.0" }\n', encoding="utf-8"
    )
    (local / "local_extra.kova").write_text(
        "package local_extra\npub fn x() -> i64 { return 0 }\n", encoding="utf-8"
    )

    app = tmp_path / "app-off-strict"
    app.mkdir()
    (app / "mod.kova").write_text(
        'Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8"
    )

    added = _run_kova(app, "add", str(bare), "--rev", rev1, "--subdir", "pkgs/alpha")
    assert added.returncode == 0, added.stdout + added.stderr
    manifest_locked = (app / "mod.kova").read_text(encoding="utf-8")

    # Offline Git re-add with tag or branch selector must fail closed.
    bad_tag = _run_kova(
        app, "add", str(bare), "--tag", "v0.1.0", "--subdir", "pkgs/alpha", "--offline"
    )
    assert bad_tag.returncode != 0
    assert "offline" in (bad_tag.stdout + bad_tag.stderr).lower()
    assert "tag" in (bad_tag.stdout + bad_tag.stderr).lower()

    bad_branch = _run_kova(
        app, "add", str(bare), "--branch", "main", "--subdir", "pkgs/alpha", "--offline"
    )
    assert bad_branch.returncode != 0
    assert "offline" in (bad_branch.stdout + bad_branch.stderr).lower()
    assert "branch" in (bad_branch.stdout + bad_branch.stderr).lower()

    # Exact matching --rev --offline succeeds while cache is warm.
    ok_rev = _run_kova(
        app, "add", str(bare), "--rev", rev1, "--subdir", "pkgs/alpha", "--offline"
    )
    assert ok_rev.returncode == 0, ok_rev.stdout + ok_rev.stderr

    # Remove .kova-cache: offline --path add must NOT re-clone the Git dep.
    shutil.rmtree(app / ".kova-cache", ignore_errors=True)
    bad_path = _run_kova(app, "add", "--path", "../local_extra", "--offline")
    assert bad_path.returncode != 0
    assert "offline" in (bad_path.stdout + bad_path.stderr).lower()
    assert (app / "mod.kova").read_text(encoding="utf-8") == manifest_locked


def test_r1_const_manifests_workspace_shorthand_and_workspace_only_install(tmp_path: Path):
    # 1. Constant-bound manifests (`const mod: Mod = ...` and `pub const mod_info = ...`).
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "mod.kova").write_text('Mod { name: "lib", version: "0.1.0" }\n', encoding="utf-8")
    (lib / "lib.kova").write_text("package lib\npub fn v() -> i64 { return 1 }\n", encoding="utf-8")

    for idx, header in enumerate([
        'const mod: Mod = { name: "capp1", version: "0.1.0" }\n',
        'pub const mod_info = { name: "capp2", version: "0.1.0" }\n',
    ]):
        capp = tmp_path / f"capp{idx}"
        capp.mkdir()
        (capp / "mod.kova").write_text(header, encoding="utf-8")
        res = _run_kova(capp, "add", "--path", "../lib", "--json")
        assert res.returncode == 0, f"{header}: {res.stdout + res.stderr}"
        assert json.loads(res.stdout)["package"] == "lib"

    # 2. Workspace-only root `kova install` + member with `.workspace` / `.workspace("...")` shorthand.
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "mod.kova").write_text(
        'Workspace {\n'
        '  members: ["member_a"],\n'
        '  deps: { lib: { path: "../lib" } }\n'
        '}\n',
        encoding="utf-8",
    )
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "mod.kova").write_text('Mod { name: "extra", version: "0.1.0" }\n', encoding="utf-8")
    (extra / "extra.kova").write_text("package extra\npub fn e() -> i64 { return 2 }\n", encoding="utf-8")

    ma = ws / "member_a"
    ma.mkdir()
    (ma / "mod.kova").write_text(
        'Mod {\n'
        '  name: "member_a",\n'
        '  version: "0.1.0",\n'
        '  deps: { lib: .workspace, aliased: .workspace("lib") }\n'
        '}\n',
        encoding="utf-8",
    )
    (ma / "member_a.kova").write_text("package member_a\npub fn m() -> i64 { return 0 }\n", encoding="utf-8")

    # kova install at Workspace-only root (no root Mod) succeeds.
    inst = _run_kova(ws, "install", "--json")
    assert inst.returncode == 0, inst.stdout + inst.stderr
    inst_data = json.loads(inst.stdout)
    assert inst_data["status"] == "ok"
    assert inst_data["packages"] >= 1

    # Adding a dependency to member_a ending in `.workspace("lib")` preserves shorthand entries.
    add_sh = _run_kova(ma, "add", "--path", "../../extra", "--json")
    assert add_sh.returncode == 0, add_sh.stdout + add_sh.stderr
    ma_text = (ma / "mod.kova").read_text(encoding="utf-8")
    assert "lib: .workspace" in ma_text
    assert 'aliased: .workspace("lib")' in ma_text
    assert "extra:" in ma_text


def test_r1_upgrade_drops_obsolete_transitive_dep_and_protects_unaffected(tmp_path: Path):
    beta = tmp_path / "beta"
    beta.mkdir()
    (beta / "mod.kova").write_text('Mod { name: "beta", version: "0.1.0" }\n', encoding="utf-8")
    (beta / "beta.kova").write_text("package beta\npub fn b() -> i64 { return 5 }\n", encoding="utf-8")

    alpha_v1 = tmp_path / "alpha_v1"
    alpha_v1.mkdir()
    (alpha_v1 / "mod.kova").write_text(
        'Mod { name: "alpha", version: "0.1.0", deps: { beta: { path: "../beta" } } }\n',
        encoding="utf-8",
    )
    (alpha_v1 / "alpha.kova").write_text(
        "package alpha\nimport beta\npub fn a() -> i64 { return beta.b() }\n", encoding="utf-8"
    )

    # v0.2.0 drops transitive dependency `beta`.
    alpha_v2 = tmp_path / "alpha_v2"
    alpha_v2.mkdir()
    (alpha_v2 / "mod.kova").write_text('Mod { name: "alpha", version: "0.2.0" }\n', encoding="utf-8")
    (alpha_v2 / "alpha.kova").write_text("package alpha\npub fn a() -> i64 { return 99 }\n", encoding="utf-8")

    gamma = tmp_path / "gamma"
    gamma.mkdir()
    (gamma / "mod.kova").write_text('Mod { name: "gamma", version: "0.1.0" }\n', encoding="utf-8")
    (gamma / "gamma.kova").write_text("package gamma\npub fn g() -> i64 { return 3 }\n", encoding="utf-8")

    app = tmp_path / "app-trans"
    app.mkdir()
    (app / "mod.kova").write_text('Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8")

    assert _run_kova(app, "add", "--path", "../alpha_v1").returncode == 0
    assert _run_kova(app, "add", "--path", "../gamma").returncode == 0
    lock1 = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert {p["name"] for p in lock1["packages"]} == {"alpha", "beta", "gamma"}

    # Upgrading alpha to alpha_v2 must succeed and prune obsolete `beta`, preserving `gamma`.
    up = _run_kova(app, "add", "--path", "../alpha_v2", "--json")
    assert up.returncode == 0, up.stdout + up.stderr
    lock2 = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert {p["name"] for p in lock2["packages"]} == {"alpha", "gamma"}

    # Tampering unaffected `gamma` fingerprint must still fail closed on `alpha` upgrade.
    manifest_before_fail = (app / "mod.kova").read_text(encoding="utf-8")
    for p in lock2["packages"]:
        if p["name"] == "gamma":
            p["fingerprint"] = _pkg_fingerprint("gamma", 0x33333333)
    (app / "kova.lock").write_text(json.dumps(lock2, indent=2) + "\n", encoding="utf-8")
    bad_up = _run_kova(app, "add", "--path", "../alpha_v1")
    assert bad_up.returncode != 0
    assert "mismatch" in (bad_up.stdout + bad_up.stderr).lower()
    assert (app / "mod.kova").read_text(encoding="utf-8") == manifest_before_fail


def test_r1_unreadable_nested_manifest_stops_discovery(tmp_path: Path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return
    parent = tmp_path / "parent"
    parent.mkdir()
    parent_manifest = 'Mod { name: "parent", version: "0.1.0" }\n'
    (parent / "mod.kova").write_text(parent_manifest, encoding="utf-8")

    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "mod.kova").write_text('Mod { name: "lib", version: "0.1.0" }\n', encoding="utf-8")
    (lib / "lib.kova").write_text("package lib\npub fn x() -> i64 { return 0 }\n", encoding="utf-8")

    nested = parent / "nested"
    nested.mkdir()
    nested_mod = nested / "mod.kova"
    nested_mod.write_text('Mod { name: "nested", version: "0.1.0" }\n', encoding="utf-8")
    os.chmod(nested_mod, 0o000)
    try:
        res = _run_kova(nested, "add", "--path", "../../lib")
        assert res.returncode != 0
        assert "cannot read" in (res.stdout + res.stderr).lower()
        assert (parent / "mod.kova").read_text(encoding="utf-8") == parent_manifest
    finally:
        os.chmod(nested_mod, 0o644)


def test_r2_symlinked_manifest_stops_discovery(tmp_path: Path):
    parent = tmp_path / "parent"
    parent.mkdir()
    parent_manifest = 'Mod { name: "parent", version: "0.1.0" }\n'
    (parent / "mod.kova").write_text(parent_manifest, encoding="utf-8")

    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "mod.kova").write_text('Mod { name: "lib", version: "0.1.0" }\n', encoding="utf-8")
    (lib / "lib.kova").write_text("package lib\npub fn x() -> i64 { return 0 }\n", encoding="utf-8")

    nested = parent / "nested"
    nested.mkdir()
    os.symlink(str(parent / "mod.kova"), str(nested / "mod.kova"))

    res = _run_kova(nested, "add", "--path", "../../lib")
    assert res.returncode != 0
    assert "cannot inspect" in (res.stdout + res.stderr).lower()
    assert (parent / "mod.kova").read_text(encoding="utf-8") == parent_manifest


def _file_identity(path: Path) -> str:
    st = os.stat(path)
    mtime_ns = st.st_mtime_ns
    return f"{st.st_dev}:{st.st_ino}:{st.st_size}:{mtime_ns}:{st.st_mode}"


def test_r2_tx_journal_recovery_and_frozen_guard(tmp_path: Path):
    import fcntl

    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "mod.kova").write_text('Mod { name: "lib", version: "0.1.0" }\n', encoding="utf-8")
    (lib / "lib.kova").write_text("package lib\npub fn x() -> i64 { return 0 }\n", encoding="utf-8")

    app = tmp_path / "app"
    app.mkdir()
    orig_mod = 'Mod { name: "app", version: "0.1.0" }\n'
    staged_mod = 'Mod { name: "app", version: "0.1.0", deps: { lib: { path: "../lib" } } }\n'
    mod_path = app / "mod.kova"
    lock_path = app / "kova.lock"
    mod_path.write_text(orig_mod, encoding="utf-8")
    staged_lock = '{\n  "lock_version": 1,\n  "packages": []\n}\n'
    lock_path.write_text(staged_lock, encoding="utf-8")

    def _q(s: str) -> str:
        return json.dumps(s)

    def _make_journal(
        owner: Path,
        m_id: str,
        l_after_id: str,
        phase: str = "lock_published",
        manifest_rel: str = "mod.kova",
        lock_rel: str = "kova.lock",
        lock_existed: bool = False,
        l_before_id: str = "",
        rb_lock_id: str = "",
        staged_lock_rel: str = "",
        orig_lock: str = "",
    ) -> str:
        existed_lit = "true" if lock_existed else "false"
        return (
            f"{{ owner_root: {_q(str(owner))}"
            f", manifest_rel: {_q(manifest_rel)}"
            f", lock_rel: {_q(lock_rel)}"
            f", phase: {_q(phase)}"
            f", manifest_before_id: {_q(m_id)}"
            f", original_manifest: {_q(orig_mod)}"
            f", staged_manifest: {_q(staged_mod)}"
            f", lock_existed: {existed_lit}"
            f", lock_before_id: {_q(l_before_id)}"
            f", lock_after_id: {_q(l_after_id)}"
            f", rollback_lock_id: {_q(rb_lock_id)}"
            f", staged_lock_rel: {_q(staged_lock_rel)}"
            f", original_lock: {_q(orig_lock)}"
            f", staged_lock: {_q(staged_lock)} }}\n"
        )

    m_id = _file_identity(mod_path)
    l_id = _file_identity(lock_path)
    tx_path = app / ".kova-pkg-tx"
    tx_body = _make_journal(app, m_id, l_id)
    tx_path.write_text(tx_body, encoding="utf-8")

    # R3 #1: When another process holds .kova-pkg.lock, install MUST NOT recover or delete lock/journal.
    flock_path = app / ".kova-pkg.lock"
    with open(flock_path, "w+") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            res_busy = _run_kova(app, "install")
            assert res_busy.returncode != 0
            assert ".kova-pkg.lock" in (res_busy.stdout + res_busy.stderr)
            assert lock_path.is_file()
            assert tx_path.is_file()
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    # --frozen must refuse without touching files while a transaction journal is present.
    res_frozen = _run_kova(app, "install", "--frozen")
    assert res_frozen.returncode != 0
    assert ".kova-pkg-tx" in (res_frozen.stdout + res_frozen.stderr)
    assert lock_path.is_file()
    assert tx_path.is_file()

    # R3 #4: Copied project directory with original's journal must refuse and leave original untouched.
    copied = tmp_path / "app_copy"
    shutil.copytree(app, copied)
    res_copy = _run_kova(copied, "install")
    assert res_copy.returncode != 0
    assert "another project root" in (res_copy.stdout + res_copy.stderr).lower()
    assert lock_path.is_file()
    assert tx_path.is_file()

    # Plain install in the owning directory recovers (removes orphan kova.lock + journal).
    res_rec = _run_kova(app, "install")
    assert res_rec.returncode == 0, res_rec.stdout + res_rec.stderr
    assert not tx_path.exists()
    assert mod_path.read_text(encoding="utf-8") == orig_mod

    # Diverged files must refuse automatic recovery and keep the journal intact.
    mod_path.write_text('Mod { name: "app", version: "9.9.9" }\n', encoding="utf-8")
    tx_path.write_text(tx_body, encoding="utf-8")
    res_div = _run_kova(app, "install")
    assert res_div.returncode != 0
    assert "diverged" in (res_div.stdout + res_div.stderr).lower()
    assert tx_path.is_file()

    # R4 #1: Recovery must reject non-kova.lock lock_rel and unrecognized manifest_rel.
    mod_path.write_text(orig_mod, encoding="utf-8")
    m_id2 = _file_identity(mod_path)
    secret = app / "secret.txt"
    secret.write_text(staged_lock, encoding="utf-8")
    s_id = _file_identity(secret)
    tx_path.write_text(_make_journal(app, m_id2, s_id, lock_rel="secret.txt"), encoding="utf-8")
    res_bad_lrel = _run_kova(app, "install")
    assert res_bad_lrel.returncode != 0
    assert "kova.lock" in (res_bad_lrel.stdout + res_bad_lrel.stderr).lower()
    assert secret.is_file()
    tx_path.write_text(_make_journal(app, m_id2, s_id, manifest_rel="rogue/mod.kova"), encoding="utf-8")
    res_bad_mrel = _run_kova(app, "install")
    assert res_bad_mrel.returncode != 0
    assert "unrecognized" in (res_bad_mrel.stdout + res_bad_mrel.stderr).lower()

    # R5 #1: Unknown inode with empty lock_after_id MUST be rejected (never delete another writer's file).
    lock_path.write_text(staged_lock, encoding="utf-8")
    unknown_ino = lock_path.stat().st_ino
    tx_path.write_text(_make_journal(app, m_id2, "", phase="prepared"), encoding="utf-8")
    res_unknown = _run_kova(app, "install")
    assert res_unknown.returncode != 0
    assert lock_path.is_file()
    assert lock_path.stat().st_ino == unknown_ino
    assert tx_path.is_file()

    # R5 #1b: Pre-staged journal carrying the exact published inode recovers cleanly.
    staged_id = _file_identity(lock_path)
    tx_path.write_text(_make_journal(app, m_id2, staged_id, phase="lock_staged"), encoding="utf-8")
    res_mid = _run_kova(app, "install", "--json")
    assert res_mid.returncode == 0, res_mid.stdout + res_mid.stderr
    assert not tx_path.exists()
    assert json.loads(res_mid.stdout)["lockfile_changed"] is True
    assert lock_path.stat().st_ino != unknown_ino

    # R4 #3: Crash after rollback replace before journal unlink clears journal cleanly.
    orig_lock_text = '{\n  "lock_version": 1,\n  "packages": [\n  ]\n}\n'
    lock_path.write_text(orig_lock_text, encoding="utf-8")
    rb_id = _file_identity(lock_path)
    tx_path.write_text(
        _make_journal(
            app, m_id2, "1:2:3:4:5", phase="rolling_back",
            lock_existed=True, l_before_id="9:9:9:9:9", rb_lock_id=rb_id, orig_lock=orig_lock_text,
        ),
        encoding="utf-8",
    )
    res_rb = _run_kova(app, "install")
    assert res_rb.returncode == 0, res_rb.stdout + res_rb.stderr
    assert not tx_path.exists()
    assert lock_path.read_text(encoding="utf-8") == orig_lock_text

    # R5 #3: Manifest-only publication (lock unchanged: lock_after_id == lock_before_id) clears journal cleanly.
    mod_path.write_text(staged_mod, encoding="utf-8")
    assert _run_kova(app, "install").returncode == 0
    resolved_lock_text = lock_path.read_text(encoding="utf-8")
    l_same_id = _file_identity(lock_path)
    l_same_ino = lock_path.stat().st_ino
    staged_mod_comment = staged_mod + "// manifest-only edit\n"
    mod_path.write_text(staged_mod_comment, encoding="utf-8")
    tx_path.write_text(
        _make_journal(
            app, m_id2, l_same_id, phase="prepared",
            lock_existed=True, l_before_id=l_same_id, orig_lock=resolved_lock_text,
        )
        .replace(f"staged_manifest: {_q(staged_mod)}", f"staged_manifest: {_q(staged_mod_comment)}")
        .replace(f"staged_lock: {_q(staged_lock)}", f"staged_lock: {_q(resolved_lock_text)}"),
        encoding="utf-8",
    )
    res_mo = _run_kova(app, "install", "--json")
    assert res_mo.returncode == 0, res_mo.stdout + res_mo.stderr
    assert not tx_path.exists()
    assert json.loads(res_mo.stdout)["lockfile_changed"] is False
    assert lock_path.read_text(encoding="utf-8") == resolved_lock_text
    assert lock_path.stat().st_ino == l_same_ino
    assert mod_path.read_text(encoding="utf-8") == staged_mod_comment

    # R6 #2: An orphan .kova-lock.staged file from a prior crash must NOT block subsequent `kova add`.
    orphan_staged = app / ".kova-lock.staged"
    orphan_staged.write_text("orphan staged contents\n", encoding="utf-8")
    extra_r6 = tmp_path / "extra_r6"
    extra_r6.mkdir()
    (extra_r6 / "mod.kova").write_text('Mod { name: "extra_r6", version: "0.1.0" }\n', encoding="utf-8")
    (extra_r6 / "extra_r6.kova").write_text("package extra_r6\npub fn r() -> i64 { return 6 }\n", encoding="utf-8")
    res_orphan = _run_kova(app, "add", "--path", "../extra_r6", "--json")
    assert res_orphan.returncode == 0, res_orphan.stdout + res_orphan.stderr
    assert orphan_staged.read_text(encoding="utf-8") == "orphan staged contents\n"
    assert not tx_path.exists()
    orphan_staged.unlink()

    # R6 #2b: Reject invalid staged_lock_rel path traversal in transaction journal.
    m_id3 = _file_identity(mod_path)
    tx_path.write_text(_make_journal(app, m_id3, "", staged_lock_rel="../escape"), encoding="utf-8")
    res_bad_srel = _run_kova(app, "install")
    assert res_bad_srel.returncode != 0
    assert "staged_lock_rel" in (res_bad_srel.stdout + res_bad_srel.stderr).lower()
    tx_path.unlink()

    # R6 #4: Staged lockfile cleanup in recovery removes matching per-tx staged file and keeps unmatched file.
    r6_mod = mod_path.read_text(encoding="utf-8")
    r6_lock = lock_path.read_text(encoding="utf-8")
    m_id4 = _file_identity(mod_path)
    l_id4 = _file_identity(lock_path)
    tx_staged_name = ".kova-lock.staged.test-cleanup-0"
    tx_staged_path = app / tx_staged_name
    tx_staged_path.write_text(r6_lock, encoding="utf-8")
    s_id4 = _file_identity(tx_staged_path)
    tx_path.write_text(
        _make_journal(
            app, m_id4, s_id4, phase="prepared",
            lock_existed=True, l_before_id=l_id4, staged_lock_rel=tx_staged_name, orig_lock=r6_lock,
        )
        .replace(f"original_manifest: {_q(orig_mod)}", f"original_manifest: {_q(r6_mod)}")
        .replace(f"staged_manifest: {_q(staged_mod)}", f"staged_manifest: {_q(r6_mod)}")
        .replace(f"staged_lock: {_q(staged_lock)}", f"staged_lock: {_q(r6_lock)}"),
        encoding="utf-8",
    )
    res_cl = _run_kova(app, "install")
    assert res_cl.returncode == 0, res_cl.stdout + res_cl.stderr
    assert not tx_staged_path.exists()
    assert not tx_path.exists()


def test_r3_existing_ws_lock_member_edit_and_nested_manifest_staged_hash(tmp_path: Path):
    # 1. Existing workspace lockfile where member_b depends on member_a; `add` in member_a succeeds.
    ws = tmp_path / "ws_existing"
    ws.mkdir()
    (ws / "mod.kova").write_text(
        'Workspace { members: ["member_a", "member_b"] }\n', encoding="utf-8"
    )
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "mod.kova").write_text('Mod { name: "extra", version: "0.1.0" }\n', encoding="utf-8")
    (extra / "extra.kova").write_text("package extra\npub fn e() -> i64 { return 1 }\n", encoding="utf-8")

    ma = ws / "member_a"
    ma.mkdir()
    (ma / "mod.kova").write_text('Mod { name: "member_a", version: "0.1.0" }\n', encoding="utf-8")
    (ma / "member_a.kova").write_text("package member_a\npub fn a() -> i64 { return 2 }\n", encoding="utf-8")

    mb = ws / "member_b"
    mb.mkdir()
    (mb / "mod.kova").write_text(
        'Mod { name: "member_b", version: "0.1.0", deps: { member_a: { path: "../member_a" } } }\n',
        encoding="utf-8",
    )
    (mb / "member_b.kova").write_text("package member_b\npub fn b() -> i64 { return 3 }\n", encoding="utf-8")

    assert _run_kova(ws, "install").returncode == 0
    assert (ws / "kova.lock").is_file()

    added_existing = _run_kova(ma, "add", "--path", "../../extra", "--json")
    assert added_existing.returncode == 0, added_existing.stdout + added_existing.stderr
    assert _run_kova(ws, "install", "--frozen").returncode == 0

    # 2. Nested member manifest inside parent package pkg_p directory gets staged hash overlay.
    ws2 = tmp_path / "ws_nested"
    ws2.mkdir()
    (ws2 / "mod.kova").write_text(
        'Workspace { members: ["pkg_p", "pkg_p/child_a", "pkg_b"] }\n', encoding="utf-8"
    )
    pkg_p = ws2 / "pkg_p"
    pkg_p.mkdir()
    (pkg_p / "mod.kova").write_text('Mod { name: "pkg_p", version: "0.1.0" }\n', encoding="utf-8")
    (pkg_p / "pkg_p.kova").write_text("package pkg_p\npub fn p() -> i64 { return 5 }\n", encoding="utf-8")

    child_a = pkg_p / "child_a"
    child_a.mkdir()
    (child_a / "mod.kova").write_text('Mod { name: "child_a", version: "0.1.0" }\n', encoding="utf-8")
    (child_a / "child_a.kova").write_text("package child_a\npub fn c() -> i64 { return 6 }\n", encoding="utf-8")

    pkg_b = ws2 / "pkg_b"
    pkg_b.mkdir()
    (pkg_b / "mod.kova").write_text(
        'Mod { name: "pkg_b", version: "0.1.0", deps: { pkg_p: { path: "../pkg_p" } } }\n',
        encoding="utf-8",
    )
    (pkg_b / "pkg_b.kova").write_text("package pkg_b\npub fn b() -> i64 { return 7 }\n", encoding="utf-8")

    add_nested = _run_kova(child_a, "add", "--path", "../../../extra", "--json")
    assert add_nested.returncode == 0, add_nested.stdout + add_nested.stderr
    frozen_nested = _run_kova(ws2, "install", "--frozen", "--json")
    assert frozen_nested.returncode == 0, frozen_nested.stdout + frozen_nested.stderr

    # R4 #7: Nested member edit WITH an existing workspace lockfile succeeds.
    extra2 = tmp_path / "extra2"
    extra2.mkdir()
    (extra2 / "mod.kova").write_text('Mod { name: "extra2", version: "0.1.0" }\n', encoding="utf-8")
    (extra2 / "extra2.kova").write_text("package extra2\npub fn e2() -> i64 { return 8 }\n", encoding="utf-8")
    add_nested2 = _run_kova(child_a, "add", "--path", "../../../extra2", "--json")
    assert add_nested2.returncode == 0, add_nested2.stdout + add_nested2.stderr
    assert _run_kova(ws2, "install", "--frozen").returncode == 0


def test_r4_workspace_inherited_dep_closure_on_unrelated_add(tmp_path: Path):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "mod.kova").write_text('Mod { name: "shared", version: "0.1.0" }\n', encoding="utf-8")
    (shared / "shared.kova").write_text("package shared\npub fn s() -> i64 { return 1 }\n", encoding="utf-8")

    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "mod.kova").write_text('Mod { name: "extra", version: "0.1.0" }\n', encoding="utf-8")
    (extra / "extra.kova").write_text("package extra\npub fn e() -> i64 { return 2 }\n", encoding="utf-8")

    ws = tmp_path / "ws_inh"
    ws.mkdir()
    (ws / "mod.kova").write_text(
        'Workspace {\n  members: ["member_a", "member_b"],\n  deps: { shared: { path: "../shared" } }\n}\n',
        encoding="utf-8",
    )
    ma = ws / "member_a"
    ma.mkdir()
    (ma / "mod.kova").write_text(
        'Mod { name: "member_a", version: "0.1.0", deps: { shared: .workspace } }\n',
        encoding="utf-8",
    )
    (ma / "member_a.kova").write_text("package member_a\npub fn a() -> i64 { return 0 }\n", encoding="utf-8")

    mb = ws / "member_b"
    mb.mkdir()
    (mb / "mod.kova").write_text(
        'Mod { name: "member_b", version: "0.1.0", deps: { member_a: { path: "../member_a" } } }\n',
        encoding="utf-8",
    )
    (mb / "member_b.kova").write_text("package member_b\npub fn b() -> i64 { return 0 }\n", encoding="utf-8")

    assert _run_kova(ws, "install").returncode == 0
    res = _run_kova(mb, "add", "--path", "../../extra", "--json")
    assert res.returncode == 0, res.stdout + res.stderr
    assert _run_kova(ws, "install", "--frozen").returncode == 0


def test_r3_missing_git_cache_fails_closed_for_aliased_closure(tmp_path: Path):
    work = tmp_path / "git-parent-work"
    work.mkdir()
    _git(work, "init", "--object-format=sha1", "-b", "main")
    alpha = work / "pkgs" / "alpha"
    sub_b = alpha / "sub_b"
    sub_b.mkdir(parents=True)
    (sub_b / "mod.kova").write_text('Mod { name: "sub_b", version: "0.1.0" }\n', encoding="utf-8")
    (sub_b / "sub_b.kova").write_text("package sub_b\npub fn b() -> i64 { return 1 }\n", encoding="utf-8")
    (alpha / "mod.kova").write_text(
        'Mod { name: "alpha", version: "0.1.0", deps: { alias_b: { package: "sub_b", path: "sub_b" } } }\n',
        encoding="utf-8",
    )
    (alpha / "alpha.kova").write_text("package alpha\nimport alias_b\npub fn a() -> i64 { return alias_b.b() }\n", encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "v0.1.0")
    rev1 = _git(work, "rev-parse", "HEAD")
    bare = tmp_path / "git-parent.git"
    _git(tmp_path, "clone", "--bare", str(work), str(bare))

    other = tmp_path / "other"
    other.mkdir()
    (other / "mod.kova").write_text('Mod { name: "other", version: "0.1.0" }\n', encoding="utf-8")
    (other / "other.kova").write_text("package other\npub fn o() -> i64 { return 2 }\n", encoding="utf-8")

    app = tmp_path / "app-missing-cache"
    app.mkdir()
    (app / "mod.kova").write_text('Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8")

    assert _run_kova(app, "add", str(bare), "--rev", rev1, "--subdir", "pkgs/alpha").returncode == 0
    assert (app / "kova.lock").is_file()

    # Delete .kova-cache so unaffected Git package `alpha`'s manifest is unavailable.
    shutil.rmtree(app / ".kova-cache", ignore_errors=True)
    res = _run_kova(app, "add", "--path", "../other")
    assert res.returncode != 0
    assert "closure" in (res.stdout + res.stderr).lower() or "unavailable" in (res.stdout + res.stderr).lower()


def test_r2_staged_workspace_member_digest_matches_frozen_install(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "mod.kova").write_text(
        'Workspace { members: ["member_a", "member_b"] }\n', encoding="utf-8"
    )
    extra = tmp_path / "extra"
    extra.mkdir()
    (extra / "mod.kova").write_text('Mod { name: "extra", version: "0.1.0" }\n', encoding="utf-8")
    (extra / "extra.kova").write_text("package extra\npub fn e() -> i64 { return 1 }\n", encoding="utf-8")

    ma = ws / "member_a"
    ma.mkdir()
    (ma / "mod.kova").write_text('Mod { name: "member_a", version: "0.1.0" }\n', encoding="utf-8")
    (ma / "member_a.kova").write_text("package member_a\npub fn a() -> i64 { return 2 }\n", encoding="utf-8")

    mb = ws / "member_b"
    mb.mkdir()
    (mb / "mod.kova").write_text(
        'Mod { name: "member_b", version: "0.1.0", deps: { member_a: { path: "../member_a" } } }\n',
        encoding="utf-8",
    )
    (mb / "member_b.kova").write_text("package member_b\npub fn b() -> i64 { return 3 }\n", encoding="utf-8")

    # Add extra to member_a with NO pre-existing kova.lock; member_a's staged mod.kova must be hashed.
    added = _run_kova(ma, "add", "--path", "../../extra", "--json")
    assert added.returncode == 0, added.stdout + added.stderr
    assert (ws / "kova.lock").is_file()

    # Immediate frozen install at workspace root must agree with the published digest.
    frozen = _run_kova(ws, "install", "--frozen", "--json")
    assert frozen.returncode == 0, frozen.stdout + frozen.stderr
    assert json.loads(frozen.stdout)["status"] == "ok"


def test_r2_aliased_closure_protection_and_exclusive_git_transitive_upgrade(tmp_path: Path):
    bare, rev1, rev2 = _make_bare_monorepo(tmp_path, "exc-git", "sha1")

    real_b = tmp_path / "real_b"
    real_b.mkdir()
    (real_b / "mod.kova").write_text('Mod { name: "real_b", version: "0.1.0" }\n', encoding="utf-8")
    (real_b / "real_b.kova").write_text("package real_b\npub fn b() -> i64 { return 7 }\n", encoding="utf-8")

    parent_p = tmp_path / "parent_p"
    parent_p.mkdir()
    (parent_p / "mod.kova").write_text(
        'Mod { name: "parent_p", version: "0.1.0", deps: { alias_x: { package: "real_b", path: "../real_b" } } }\n',
        encoding="utf-8",
    )
    (parent_p / "parent_p.kova").write_text("package parent_p\nimport alias_x\npub fn p() -> i64 { return alias_x.b() }\n", encoding="utf-8")

    wrap_v1 = tmp_path / "wrap_v1"
    wrap_v1.mkdir()
    (wrap_v1 / "mod.kova").write_text(
        f'Mod {{ name: "wrap", version: "0.1.0", deps: {{ alpha: {{ git: "{bare.as_posix()}", rev: "{rev1}", subdir: "pkgs/alpha" }} }} }}\n',
        encoding="utf-8",
    )
    (wrap_v1 / "wrap.kova").write_text("package wrap\nimport alpha\npub fn w() -> i64 { return alpha.value() }\n", encoding="utf-8")

    wrap_v2 = tmp_path / "wrap_v2"
    wrap_v2.mkdir()
    (wrap_v2 / "mod.kova").write_text(
        f'Mod {{ name: "wrap", version: "0.2.0", deps: {{ alpha: {{ git: "{bare.as_posix()}", rev: "{rev2}", subdir: "pkgs/alpha" }} }} }}\n',
        encoding="utf-8",
    )
    (wrap_v2 / "wrap.kova").write_text("package wrap\nimport alpha\npub fn w() -> i64 { return alpha.value() }\n", encoding="utf-8")

    app = tmp_path / "app-r2-closure"
    app.mkdir()
    (app / "mod.kova").write_text('Mod { name: "app", version: "0.1.0" }\n', encoding="utf-8")

    assert _run_kova(app, "add", "--path", "../parent_p").returncode == 0
    assert _run_kova(app, "add", "--path", "../wrap_v1").returncode == 0

    lock1 = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    by_name1 = {p["name"]: p for p in lock1["packages"]}
    assert by_name1["alpha"]["rev"] == rev1
    assert "real_b" in by_name1

    # Upgrade wrap_v1 -> wrap_v2: exclusive Git transitive `alpha` must advance rev1 -> rev2.
    up = _run_kova(app, "add", "--path", "../wrap_v2", "--json")
    assert up.returncode == 0, up.stdout + up.stderr
    lock2 = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    by_name2 = {p["name"]: p for p in lock2["packages"]}
    assert by_name2["alpha"]["rev"] == rev2
    assert by_name2["real_b"] == by_name1["real_b"]

    # Tamper aliased transitive `real_b` fingerprint: upgrading wrap MUST still fail closed!
    manifest_before = (app / "mod.kova").read_text(encoding="utf-8")
    for p in lock2["packages"]:
        if p["name"] == "real_b":
            p["fingerprint"] = _pkg_fingerprint("real_b", 0x44444444)
    (app / "kova.lock").write_text(json.dumps(lock2, indent=2) + "\n", encoding="utf-8")
    bad = _run_kova(app, "add", "--path", "../wrap_v1")
    assert bad.returncode != 0
    assert "mismatch" in (bad.stdout + bad.stderr).lower()
    assert (app / "mod.kova").read_text(encoding="utf-8") == manifest_before


def test_r2_version_shorthand_and_dotted_dep_record(tmp_path: Path):
    bare, rev1, _ = _make_bare_monorepo(tmp_path, "dotted-git", "sha1")

    mylib_010 = tmp_path / "mylib_010"
    mylib_010.mkdir()
    (mylib_010 / "mod.kova").write_text('Mod { name: "mylib", version: "0.1.0" }\n', encoding="utf-8")
    (mylib_010 / "mylib.kova").write_text("package mylib\npub fn v() -> i64 { return 1 }\n", encoding="utf-8")

    mylib_020 = tmp_path / "mylib_020"
    mylib_020.mkdir()
    (mylib_020 / "mod.kova").write_text('Mod { name: "mylib", version: "0.2.0" }\n', encoding="utf-8")
    (mylib_020 / "mylib.kova").write_text("package mylib\npub fn v() -> i64 { return 2 }\n", encoding="utf-8")

    # 1. Version shorthand rejects incompatible version and retains constraint on compatible update.
    app_vs = tmp_path / "app-vs"
    app_vs.mkdir()
    orig_vs = 'Mod { name: "app_vs", version: "0.1.0", deps: { mylib: "0.1.0" } }\n'
    (app_vs / "mod.kova").write_text(orig_vs, encoding="utf-8")

    bad_vs = _run_kova(app_vs, "add", "--path", "../mylib_020")
    assert bad_vs.returncode != 0
    assert "version" in (bad_vs.stdout + bad_vs.stderr).lower()
    assert (app_vs / "mod.kova").read_text(encoding="utf-8") == orig_vs

    ok_vs = _run_kova(app_vs, "add", "--path", "../mylib_010", "--json")
    assert ok_vs.returncode == 0, ok_vs.stdout + ok_vs.stderr
    vs_text = (app_vs / "mod.kova").read_text(encoding="utf-8")
    assert 'version: "0.1.0"' in vs_text
    assert 'path: "../mylib_010"' in vs_text

    # 2. Dotted anonymous dependency record `.{ path: ... }` switches to Git without dropping `{`.
    alpha_p = tmp_path / "alpha_path"
    alpha_p.mkdir()
    (alpha_p / "mod.kova").write_text('Mod { name: "alpha", version: "0.1.0" }\n', encoding="utf-8")
    (alpha_p / "alpha.kova").write_text("package alpha\npub fn value() -> i64 { return 1 }\n", encoding="utf-8")

    app_dot = tmp_path / "app-dot"
    app_dot.mkdir()
    (app_dot / "mod.kova").write_text(
        'Mod { name: "app_dot", version: "0.1.0", deps: { alpha: .{ path: "../alpha_path" } } }\n',
        encoding="utf-8",
    )
    ok_dot = _run_kova(app_dot, "add", str(bare), "--rev", rev1, "--subdir", "pkgs/alpha", "--json")
    assert ok_dot.returncode == 0, ok_dot.stdout + ok_dot.stderr
    dot_text = (app_dot / "mod.kova").read_text(encoding="utf-8")
    assert rev1 in dot_text
    assert "path:" not in dot_text

