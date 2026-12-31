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

