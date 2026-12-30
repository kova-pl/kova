"""End-to-end CLI regression tests for:
- FINDING-1: host_fetch_project solver application, kova.lock population, Git staging publication,
  and multi-member workspace links_native singleton conflict detection.
- FINDING-2: unified global cache path p/<xx>/<hex> and KOVA_GLOBAL_CACHE opt-in.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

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
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"git {args} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout.strip()


def _run_kova(cwd: Path, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if "CACHE" not in k.upper()}
    env["KOVA_NO_CACHE"] = "1"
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


def _create_git_pkg(repo: Path, pkg_name: str, ret_val: int, links_native: str = "") -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    extra = f', links_native: "{links_native}"' if links_native else ""
    (repo / "mod.kova").write_text(
        f'Mod {{ name: "{pkg_name}", version: "0.1.0"{extra} }}\n',
        encoding="utf-8",
    )
    (repo / f"{pkg_name}.kova").write_text(
        f"package {pkg_name}\npub fn val() -> i64 {{ return {ret_val} }}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


def test_single_package_fetch_populates_lock_and_builds_offline(tmp_path: Path):
    repo = tmp_path / "dep_repo"
    rev = _create_git_pkg(repo, "helper", 42)

    app = tmp_path / "app"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    helper: {{ git: "{repo.as_posix()}", rev: "{rev}" }}\n  }}\n}}\n',
        encoding="utf-8",
    )
    (app / "main.kova").write_text(
        "package main\nimport helper\npub fn main() -> i64 { return helper.val() - 42 }\n",
        encoding="utf-8",
    )

    fetched = _run_kova(app, "fetch")
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert len(lock_data["packages"]) == 1
    pkg = lock_data["packages"][0]
    assert pkg["name"] == "helper"
    assert pkg["rev"] == rev
    assert pkg["hash"].startswith("blake3-")

    # Remove the upstream Git repo to prove cache publication + offline build
    shutil.rmtree(repo)

    offline = _run_kova(app, "fetch", "--offline")
    assert offline.returncode == 0, offline.stdout + offline.stderr

    built = _run_kova(app, "build", "main.kova", "-o", str(app / "app_bin"))
    assert built.returncode == 0, built.stdout + built.stderr
    run = subprocess.run([str(app / "app_bin")], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0


def test_dual_member_workspace_fetch_populates_lock_and_builds_offline(tmp_path: Path):
    repo_a = tmp_path / "dep_a"
    rev_a = _create_git_pkg(repo_a, "dep_a", 19)
    repo_b = tmp_path / "dep_b"
    rev_b = _create_git_pkg(repo_b, "dep_b", 23)

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "kova.work").write_text(
        'Workspace {\n  members: ["member_a", "member_b"]\n}\n',
        encoding="utf-8",
    )

    mem_a = ws / "member_a"
    mem_a.mkdir()
    (mem_a / "mod.kova").write_text(
        f'Mod {{\n  name: "member_a",\n  version: "0.1.0",\n  deps: {{\n'
        f'    dep_a: {{ git: "{repo_a.as_posix()}", rev: "{rev_a}" }}\n  }}\n}}\n',
        encoding="utf-8",
    )
    (mem_a / "main.kova").write_text(
        "package main\nimport dep_a\npub fn main() -> i64 { return dep_a.val() - 19 }\n",
        encoding="utf-8",
    )

    mem_b = ws / "member_b"
    mem_b.mkdir()
    (mem_b / "mod.kova").write_text(
        f'Mod {{\n  name: "member_b",\n  version: "0.1.0",\n  deps: {{\n'
        f'    dep_b: {{ git: "{repo_b.as_posix()}", rev: "{rev_b}" }}\n  }}\n}}\n',
        encoding="utf-8",
    )
    (mem_b / "main.kova").write_text(
        "package main\nimport dep_b\npub fn main() -> i64 { return dep_b.val() - 23 }\n",
        encoding="utf-8",
    )

    fetched = _run_kova(mem_a, "fetch")
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((ws / "kova.lock").read_text(encoding="utf-8"))
    names = {p["name"] for p in lock_data["packages"]}
    assert names == {"dep_a", "dep_b"}

    shutil.rmtree(repo_a)
    shutil.rmtree(repo_b)

    # Verify both Git packages were published to the workspace cache (not discarded)
    assert (ws / ".kova-cache" / f"dep_a@{rev_a}" / "dep_a.kova").is_file()
    assert (ws / ".kova-cache" / f"dep_b@{rev_b}" / "dep_b.kova").is_file()

    offline_a = _run_kova(mem_a, "fetch", "--offline")
    assert offline_a.returncode == 0, offline_a.stdout + offline_a.stderr
    offline_b = _run_kova(mem_b, "fetch", "--offline")
    assert offline_b.returncode == 0, offline_b.stdout + offline_b.stderr


def test_workspace_members_conflicting_links_native_rejected(tmp_path: Path):
    ws = tmp_path / "ws_conflict"
    ws.mkdir()
    (ws / "kova.work").write_text(
        'Workspace {\n  members: ["member_a", "member_b"]\n}\n',
        encoding="utf-8",
    )
    (ws / "member_a").mkdir()
    (ws / "member_a" / "mod.kova").write_text(
        'Mod { name: "member_a", version: "0.1.0", links_native: "sqlite3" }\n',
        encoding="utf-8",
    )
    (ws / "member_b").mkdir()
    (ws / "member_b" / "mod.kova").write_text(
        'Mod { name: "member_b", version: "0.1.0", links_native: "sqlite3" }\n',
        encoding="utf-8",
    )

    res = _run_kova(ws / "member_a", "fetch")
    assert res.returncode != 0
    assert "native pre-link conflict" in (res.stdout + res.stderr)


def test_workspace_earlier_member_vs_transitive_dep_links_native_rejected(tmp_path: Path):
    ws = tmp_path / "ws_trans_conflict"
    ws.mkdir()
    (ws / "kova.work").write_text(
        'Workspace {\n  members: ["member_a", "member_b"]\n}\n',
        encoding="utf-8",
    )
    (ws / "member_a").mkdir()
    (ws / "member_a" / "mod.kova").write_text(
        'Mod { name: "member_a", version: "0.1.0", links_native: "zstd" }\n',
        encoding="utf-8",
    )
    native_dep = ws / "native_dep"
    native_dep.mkdir()
    (native_dep / "mod.kova").write_text(
        'Mod { name: "native_dep", version: "0.1.0", links_native: "zstd" }\n',
        encoding="utf-8",
    )
    (ws / "member_b").mkdir()
    (ws / "member_b" / "mod.kova").write_text(
        'Mod {\n  name: "member_b",\n  version: "0.1.0",\n  deps: {\n'
        '    native_dep: { path: "../native_dep" }\n  }\n}\n',
        encoding="utf-8",
    )

    res = _run_kova(ws / "member_a", "fetch")
    assert res.returncode != 0
    assert "native pre-link conflict" in (res.stdout + res.stderr)


def test_explicit_cas_root_dir_and_cas_layout_hit_without_reclone(tmp_path: Path):
    root_var = "KOVA_GLOBAL_CACHE_DIR"
    repo = tmp_path / f"repo_{root_var}"
    rev = _create_git_pkg(repo, "cached_lib", 77)

    app = tmp_path / f"app_{root_var}"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    cached_lib: {{ git: "{repo.as_posix()}", rev: "{rev}" }}\n  }}\n}}\n',
        encoding="utf-8",
    )
    (app / "main.kova").write_text(
        "package main\nimport cached_lib\npub fn main() -> i64 { return cached_lib.val() - 77 }\n",
        encoding="utf-8",
    )

    cas_dir = tmp_path / f"cas_{root_var}"
    env_cas = {root_var: str(cas_dir)}

    fetched = _run_kova(app, "fetch", env_extra=env_cas)
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert len(lock_data["packages"]) == 1
    h = lock_data["packages"][0]["hash"]
    assert h.startswith("blake3-")
    hex_digest = h.removeprefix("blake3-")

    # Contract: global cache path MUST be p/<xx>/<hex> (never p/<xx>/blake3-<hex>)
    pkg_dir = cas_dir / "p" / hex_digest[:2] / hex_digest
    assert (pkg_dir / "mod.kova").is_file(), f"missing CAS package at {pkg_dir}"
    assert not (cas_dir / "p" / hex_digest[:2] / h).exists()
    assert not (app / ".kova-cache").exists()

    # Delete remote source completely to guarantee 100% cache hit and zero re-clone
    shutil.rmtree(repo)

    offline = _run_kova(app, "fetch", "--offline", env_extra=env_cas)
    assert offline.returncode == 0, offline.stdout + offline.stderr

    built = _run_kova(app, "build", "main.kova", "-o", str(app / "bin_out"), env_extra=env_cas)
    assert built.returncode == 0, built.stdout + built.stderr
    run = subprocess.run([str(app / "bin_out")], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0


def test_global_cache_env_fallback_without_explicit_root(tmp_path: Path):
    """Verify KOVA_GLOBAL_CACHE=1 enables the default global CAS
    without any BUILD_CAS_ROOT_VARIABLES set (no short-circuit from explicit root vars)."""
    env_var = "KOVA_GLOBAL_CACHE"
    repo = tmp_path / f"repo_default_{env_var}"
    rev = _create_git_pkg(repo, "cached_lib", 77)

    app = tmp_path / f"app_default_{env_var}"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    cached_lib: {{ git: "{repo.as_posix()}", rev: "{rev}" }}\n  }}\n}}\n',
        encoding="utf-8",
    )
    (app / "main.kova").write_text(
        "package main\nimport cached_lib\npub fn main() -> i64 { return cached_lib.val() - 77 }\n",
        encoding="utf-8",
    )

    isolated_home = tmp_path / f"home_{env_var}"
    isolated_home.mkdir()
    default_cas_dir = isolated_home / ".cache" / "kova"
    env_global = {
        env_var: "1",
        "HOME": str(isolated_home),
        "USERPROFILE": str(isolated_home),
        "XDG_CACHE_HOME": str(isolated_home / ".cache"),
        "LOCALAPPDATA": str(isolated_home / "AppData" / "Local"),
    }

    fetched = _run_kova(app, "fetch", env_extra=env_global)
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert len(lock_data["packages"]) == 1
    h = lock_data["packages"][0]["hash"]
    assert h.startswith("blake3-")
    hex_digest = h.removeprefix("blake3-")

    # Must write to default global cache p/<xx>/<hex> and NOT create project-local .kova-cache
    pkg_dir = default_cas_dir / "p" / hex_digest[:2] / hex_digest
    assert (pkg_dir / "mod.kova").is_file(), f"missing default global CAS package at {pkg_dir}"
    assert not (default_cas_dir / "p" / hex_digest[:2] / h).exists()
    assert not (app / ".kova-cache").exists()

    # Delete remote source completely to guarantee 100% offline cache hit
    shutil.rmtree(repo)

    offline = _run_kova(app, "fetch", "--offline", env_extra=env_global)
    assert offline.returncode == 0, offline.stdout + offline.stderr

    built = _run_kova(app, "build", "main.kova", "-o", str(app / "bin_out"), env_extra=env_global)
    assert built.returncode == 0, built.stdout + built.stderr
    run = subprocess.run([str(app / "bin_out")], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0


def _create_git_subdir_pkg(repo: Path, subdir: str, pkg_name: str, ret_val: int) -> str:
    pkg_dir = repo / subdir
    pkg_dir.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (pkg_dir / "mod.kova").write_text(
        f'Mod {{ name: "{pkg_name}", version: "0.1.0" }}\n',
        encoding="utf-8",
    )
    (pkg_dir / f"{pkg_name}.kova").write_text(
        f"package {pkg_name}\npub fn val() -> i64 {{ return {ret_val} }}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init subdir pkg")
    return _git(repo, "rev-parse", "HEAD")


def _symlink_dir_or_skip(target: Path, link_path: Path) -> None:
    try:
        os.symlink(str(target), str(link_path), target_is_directory=True)
    except OSError as exc:
        if os.name == "nt":
            pytest.skip(f"directory symlink unavailable on Windows host: {exc}")
        raise


def test_global_cache_subdir_symlink_to_valid_package_rejected(tmp_path: Path):
    repo = tmp_path / "subdir_repo"
    rev = _create_git_subdir_pkg(repo, "pkgs/sub", "sublib", 11)

    app = tmp_path / "app_symlink"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    sublib: {{ git: "{repo.as_posix()}", rev: "{rev}", subdir: "pkgs/sub" }}\n  }}\n}}\n',
        encoding="utf-8",
    )

    cas_dir = tmp_path / "cas_symlink"
    env_cas = {"KOVA_GLOBAL_CACHE": "1", "KOVA_GLOBAL_CACHE_DIR": str(cas_dir)}
    fetched = _run_kova(app, "fetch", env_extra=env_cas)
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    hex_digest = lock_data["packages"][0]["hash"].removeprefix("blake3-")
    pkg_dir = cas_dir / "p" / hex_digest[:2] / hex_digest
    assert (pkg_dir / "mod.kova").is_file()

    # Replace cached subdir package with a symlink to a valid external copy
    escaped_dir = tmp_path / "external_valid_pkg"
    shutil.move(str(pkg_dir), str(escaped_dir))
    _symlink_dir_or_skip(escaped_dir, pkg_dir)

    offline = _run_kova(app, "fetch", "--offline", env_extra=env_cas)
    assert offline.returncode != 0, "symlink in global CAS must be rejected"
    combined = offline.stdout + offline.stderr
    assert "symbolic link or missing dependency directory" in combined, combined


def test_global_cache_subdir_dangling_symlink_rejected(tmp_path: Path):
    repo = tmp_path / "subdir_repo_dangling"
    rev = _create_git_subdir_pkg(repo, "pkgs/sub", "sublib", 12)

    app = tmp_path / "app_dangling"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    sublib: {{ git: "{repo.as_posix()}", rev: "{rev}", subdir: "pkgs/sub" }}\n  }}\n}}\n',
        encoding="utf-8",
    )

    cas_dir = tmp_path / "cas_dangling"
    env_cas = {"KOVA_GLOBAL_CACHE": "1", "KOVA_GLOBAL_CACHE_DIR": str(cas_dir)}
    fetched = _run_kova(app, "fetch", env_extra=env_cas)
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    hex_digest = lock_data["packages"][0]["hash"].removeprefix("blake3-")
    pkg_dir = cas_dir / "p" / hex_digest[:2] / hex_digest
    assert (pkg_dir / "mod.kova").is_file()

    # Replace cached subdir package with a dangling symlink
    for p in pkg_dir.rglob("*"):
        if p.is_file():
            os.chmod(p, 0o600)
    shutil.rmtree(pkg_dir)
    _symlink_dir_or_skip(tmp_path / "nonexistent_target", pkg_dir)

    offline = _run_kova(app, "fetch", "--offline", env_extra=env_cas)
    assert offline.returncode != 0, "dangling symlink in global CAS must be rejected"
    combined = offline.stdout + offline.stderr
    assert "symbolic link or missing dependency directory" in combined, combined
