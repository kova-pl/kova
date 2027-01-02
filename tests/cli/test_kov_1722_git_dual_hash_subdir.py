"""End-to-end regression tests for KOV-1722:
- Git SHA-1 (40-hex) and SHA-256 (64-hex) dual object format resolution & locking
- 40-char truncated SHA-256 prefix rejection with `lock.git_oid_format_mismatch`
- Multi-package Git repository `subdir` resolution, CAS isolation, and path traversal security
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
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
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"git {args} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout.strip()


def _run_kova(cwd: Path, *args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["KEEL_GLOBAL_CACHE"] = "0"
    env.pop("KOVA_CACHE_DIR", None)
    env.pop("KEEL_CACHE_DIR", None)
    env.pop("KEEL_GLOBAL_CACHE_DIR", None)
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


def _create_single_pkg_repo(repo: Path, object_format: str, pkg_name: str = "greeter") -> dict[str, str]:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", f"--object-format={object_format}", "-b", "main")
    (repo / "mod.kova").write_text(f'Mod {{ name: "{pkg_name}", version: "0.1.0" }}\n', encoding="utf-8")
    (repo / f"{pkg_name}.kova").write_text(
        f"package {pkg_name}\npub fn answer() -> i64 {{ return 41 }}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "v0.1.0")
    rev1 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "tag", "v0.1.0")

    _git(repo, "checkout", "-b", "feature")
    (repo / f"{pkg_name}.kova").write_text(
        f"package {pkg_name}\npub fn answer() -> i64 {{ return 42 }}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "feature")
    rev2 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "main")
    return {"rev1": rev1, "rev2": rev2}


@pytest.mark.parametrize("object_format,expected_len", [("sha1", 40), ("sha256", 64)])
@pytest.mark.parametrize("selector", ["tag", "branch", "short_rev", "full_rev"])
def test_git_dual_object_format_selectors(tmp_path: Path, object_format: str, expected_len: int, selector: str):
    repo = tmp_path / f"repo-{object_format}"
    revs = _create_single_pkg_repo(repo, object_format)
    assert len(revs["rev1"]) == expected_len
    assert len(revs["rev2"]) == expected_len

    if selector == "tag":
        sel_field = 'tag: "v0.1.0"'
        expected_rev = revs["rev1"]
        expected_val = 41
    elif selector == "branch":
        sel_field = 'branch: "feature"'
        expected_rev = revs["rev2"]
        expected_val = 42
    elif selector == "short_rev":
        sel_field = f'rev: "{revs["rev2"][:10]}"'
        expected_rev = revs["rev2"]
        expected_val = 42
    else:
        sel_field = f'rev: "{revs["rev2"]}"'
        expected_rev = revs["rev2"]
        expected_val = 42

    app = tmp_path / f"app-{object_format}-{selector}"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    greeter: {{ git: "{repo.as_posix()}", {sel_field} }}\n  }}\n}}\n',
        encoding="utf-8",
    )
    (app / "main.kova").write_text(
        "package main\nimport greeter\npub fn main() -> i64 {\n"
        f"    if greeter.answer() == {expected_val} {{ return 0 }}\n"
        "    return 1\n}\n",
        encoding="utf-8",
    )

    fetched = _run_kova(app, "fetch")
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert len(lock_data["packages"]) == 1
    pkg = lock_data["packages"][0]
    assert pkg["name"] == "greeter"
    assert pkg["url"] == f"git+file://{repo.as_posix()}"
    assert pkg["rev"] == expected_rev
    assert len(pkg["rev"]) == expected_len
    assert pkg["hash"].startswith("blake3-")
    if object_format == "sha256":
        assert pkg.get("object_format") == "sha256"

    checked = _run_kova(app, "check", "main.kova")
    assert checked.returncode == 0, checked.stdout + checked.stderr

    ran = _run_kova(app, "run", "main.kova")
    assert ran.returncode == 0, ran.stdout + ran.stderr


def test_sha256_truncated_40char_prefix_rejected_with_oid_format_mismatch(tmp_path: Path):
    repo = tmp_path / "repo-sha256"
    revs = _create_single_pkg_repo(repo, "sha256")
    full_rev = revs["rev1"]
    assert len(full_rev) == 64
    truncated = full_rev[:40]

    app = tmp_path / "app-trunc"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    greeter: {{ git: "{repo.as_posix()}", tag: "v0.1.0" }}\n  }}\n}}\n',
        encoding="utf-8",
    )
    (app / "main.kova").write_text(
        "package main\nimport greeter\npub fn main() -> i64 { return greeter.answer() - 41 }\n",
        encoding="utf-8",
    )

    fetched = _run_kova(app, "fetch")
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    # Case A: truncate 64-hex rev to first 40 hex chars while keeping object_format in kova.lock
    lock_path = app / "kova.lock"
    orig_lock = lock_path.read_text(encoding="utf-8")
    assert full_rev in orig_lock
    lock_path.write_text(orig_lock.replace(full_rev, truncated), encoding="utf-8")

    # Both `kova fetch --offline` and `kova check` must reject with lock.git_oid_format_mismatch
    res_offline = _run_kova(app, "fetch", "--offline")
    assert res_offline.returncode != 0
    assert "lock.git_oid_format_mismatch" in (res_offline.stdout + res_offline.stderr)

    res_check = _run_kova(app, "check", "main.kova")
    assert res_check.returncode != 0
    assert "lock.git_oid_format_mismatch" in (res_check.stdout + res_check.stderr)

    # Case B: strip object_format from kova.lock and clear cache so cold checkout detects sha256 via git rev-parse
    lock_obj = json.loads(orig_lock)
    lock_obj["packages"][0]["rev"] = truncated
    lock_obj["packages"][0].pop("object_format", None)
    lock_path.write_text(json.dumps(lock_obj, indent=2) + "\n", encoding="utf-8")
    shutil.rmtree(app / ".kova-cache", ignore_errors=True)

    res_cold = _run_kova(app, "fetch")
    assert res_cold.returncode != 0
    assert "lock.git_oid_format_mismatch" in (res_cold.stdout + res_cold.stderr)


def test_monorepo_subdir_independent_fetch_lock_build_and_cas_isolation(tmp_path: Path):
    repo = tmp_path / "monorepo"
    repo.mkdir()
    _git(repo, "init", "--object-format=sha256", "-b", "main")
    (repo / "README.md").write_text("root file outside subpackages\n", encoding="utf-8")

    alpha = repo / "pkgs" / "alpha"
    alpha.mkdir(parents=True)
    (alpha / "mod.kova").write_text('Mod { name: "alpha", version: "0.1.0" }\n', encoding="utf-8")
    (alpha / "alpha.kova").write_text("package alpha\npub fn a() -> i64 { return 10 }\n", encoding="utf-8")

    beta = repo / "pkgs" / "beta"
    beta.mkdir(parents=True)
    (beta / "mod.kova").write_text('Mod { name: "beta", version: "0.2.0" }\n', encoding="utf-8")
    (beta / "beta.kova").write_text("package beta\npub fn b() -> i64 { return 32 }\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "monorepo initial")
    rev = _git(repo, "rev-parse", "HEAD")
    assert len(rev) == 64

    app = tmp_path / "app-mono"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    alpha: {{ git: "{repo.as_posix()}", rev: "{rev}", subdir: "pkgs/alpha" }},\n'
        f'    beta: {{ git: "{repo.as_posix()}", rev: "{rev}", subdir: "pkgs/beta" }}\n'
        f'  }}\n}}\n',
        encoding="utf-8",
    )
    (app / "main.kova").write_text(
        "package main\nimport alpha\nimport beta\n"
        "pub fn main() -> i64 {\n"
        "    if alpha.a() + beta.b() == 42 { return 0 }\n"
        "    return 1\n}\n",
        encoding="utf-8",
    )

    cas_dir = tmp_path / "cas-root"
    env_cas = {"KEEL_GLOBAL_CACHE": "1", "KEEL_GLOBAL_CACHE_DIR": str(cas_dir)}

    fetched = _run_kova(app, "fetch", env_extra=env_cas)
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    by_name = {p["name"]: p for p in lock_data["packages"]}
    assert set(by_name.keys()) == {"alpha", "beta"}
    assert by_name["alpha"]["subdir"] == "pkgs/alpha"
    assert by_name["beta"]["subdir"] == "pkgs/beta"
    assert by_name["alpha"]["hash"] != by_name["beta"]["hash"]
    assert by_name["alpha"]["object_format"] == "sha256"
    assert by_name["beta"]["object_format"] == "sha256"

    # Verify CAS sealed directories contain only each subpackage's files (not sibling or root README)
    for name, expected_file in [("alpha", "alpha.kova"), ("beta", "beta.kova")]:
        h = by_name[name]["hash"].removeprefix("blake3-")
        pkg_dir = cas_dir / "p" / h[:2] / h
        assert (pkg_dir / "mod.kova").is_file()
        assert (pkg_dir / expected_file).is_file()
        assert not (pkg_dir / "README.md").exists()

    # Offline fetch + build/run succeed using isolated CAS packages
    off = _run_kova(app, "fetch", "--offline", env_extra=env_cas)
    assert off.returncode == 0, off.stdout + off.stderr
    ran = _run_kova(app, "run", "main.kova", env_extra=env_cas)
    assert ran.returncode == 0, ran.stdout + ran.stderr


@pytest.mark.parametrize(
    "bad_subdir",
    ["", "../escape", "pkgs/../escape", "/etc", "pkgs\\alpha", "./pkgs", "pkgs/"],
)
def test_subdir_path_traversal_rejected(tmp_path: Path, bad_subdir: str):
    repo = tmp_path / "repo"
    revs = _create_single_pkg_repo(repo, "sha1")
    app = tmp_path / "app"
    app.mkdir()
    escaped = bad_subdir.replace("\\", "\\\\")
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    greeter: {{ git: "{repo.as_posix()}", rev: "{revs["rev1"]}", subdir: "{escaped}" }}\n'
        f'  }}\n}}\n',
        encoding="utf-8",
    )
    res = _run_kova(app, "fetch")
    assert res.returncode != 0
    assert "subdir" in (res.stdout + res.stderr).lower()


def test_subdir_escaping_symlink_rejected(tmp_path: Path):
    outside = tmp_path / "outside-pkg"
    outside.mkdir()
    (outside / "mod.kova").write_text('Mod { name: "evil", version: "0.1.0" }\n', encoding="utf-8")
    (outside / "evil.kova").write_text("package evil\npub fn x() -> i64 { return 0 }\n", encoding="utf-8")

    repo = tmp_path / "repo-symlink"
    repo.mkdir()
    _git(repo, "init", "--object-format=sha1", "-b", "main")
    (repo / "pkgs").mkdir()
    os.symlink(str(outside), str(repo / "pkgs" / "escape"))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "add escaping symlink")
    rev = _git(repo, "rev-parse", "HEAD")

    app = tmp_path / "app-sym"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    evil: {{ git: "{repo.as_posix()}", rev: "{rev}", subdir: "pkgs/escape" }}\n'
        f'  }}\n}}\n',
        encoding="utf-8",
    )
    res = _run_kova(app, "fetch")
    assert res.returncode != 0
    out = (res.stdout + res.stderr).lower()
    assert "symlink" in out or "escape" in out or "subdir" in out


def _run_kova_clean_cache_env(
    cwd: Path, *args: str, env_extra: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["KOVA_NO_CACHE"] = "1"
    for var in (
        "KOVA_GLOBAL_CACHE",
        "KEEL_GLOBAL_CACHE",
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


def _create_simple_git_pkg(repo: Path, pkg_name: str, ret_val: int) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "mod.kova").write_text(f'Mod {{ name: "{pkg_name}", version: "0.1.0" }}\n', encoding="utf-8")
    (repo / f"{pkg_name}.kova").write_text(
        f"package {pkg_name}\npub fn val() -> i64 {{ return {ret_val} }}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


def test_legacy_keel_global_cache_dir_layout_hit_without_reclone(tmp_path: Path):
    repo = tmp_path / "repo_keel_dir"
    rev = _create_simple_git_pkg(repo, "cached_lib", 77)
    app = tmp_path / "app_keel_dir"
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

    cas_dir = tmp_path / "cas_keel_dir"
    env_cas = {"KEEL_GLOBAL_CACHE_DIR": str(cas_dir)}

    fetched = _run_kova_clean_cache_env(app, "fetch", env_extra=env_cas)
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert len(lock_data["packages"]) == 1
    h = lock_data["packages"][0]["hash"]
    assert h.startswith("blake3-")
    hex_digest = h.removeprefix("blake3-")

    pkg_dir = cas_dir / "p" / hex_digest[:2] / hex_digest
    assert (pkg_dir / "mod.kova").is_file(), f"missing CAS package at {pkg_dir}"
    assert not (cas_dir / "p" / hex_digest[:2] / h).exists()
    assert not (app / ".kova-cache").exists()

    shutil.rmtree(repo)

    offline = _run_kova_clean_cache_env(app, "fetch", "--offline", env_extra=env_cas)
    assert offline.returncode == 0, offline.stdout + offline.stderr

    built = _run_kova_clean_cache_env(app, "build", "main.kova", "-o", str(app / "bin_out"), env_extra=env_cas)
    assert built.returncode == 0, built.stdout + built.stderr
    run = subprocess.run([str(app / "bin_out")], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0


def test_legacy_keel_global_cache_env_without_explicit_root(tmp_path: Path):
    """Verify KEEL_GLOBAL_CACHE=1 enables the default global CAS without explicit root vars."""
    repo = tmp_path / "repo_keel_env"
    rev = _create_simple_git_pkg(repo, "cached_lib", 77)
    app = tmp_path / "app_keel_env"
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

    isolated_home = tmp_path / "home_keel_env"
    isolated_home.mkdir()
    default_cas_dir = isolated_home / ".cache" / "kova"
    env_global = {
        "KEEL_GLOBAL_CACHE": "1",
        "HOME": str(isolated_home),
        "USERPROFILE": str(isolated_home),
        "XDG_CACHE_HOME": str(isolated_home / ".cache"),
        "LOCALAPPDATA": str(isolated_home / "AppData" / "Local"),
    }

    fetched = _run_kova_clean_cache_env(app, "fetch", env_extra=env_global)
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    lock_data = json.loads((app / "kova.lock").read_text(encoding="utf-8"))
    assert len(lock_data["packages"]) == 1
    h = lock_data["packages"][0]["hash"]
    assert h.startswith("blake3-")
    hex_digest = h.removeprefix("blake3-")

    pkg_dir = default_cas_dir / "p" / hex_digest[:2] / hex_digest
    assert (pkg_dir / "mod.kova").is_file(), f"missing default global CAS package at {pkg_dir}"
    assert not (default_cas_dir / "p" / hex_digest[:2] / h).exists()
    assert not (app / ".kova-cache").exists()

    shutil.rmtree(repo)

    offline = _run_kova_clean_cache_env(app, "fetch", "--offline", env_extra=env_global)
    assert offline.returncode == 0, offline.stdout + offline.stderr

    built = _run_kova_clean_cache_env(app, "build", "main.kova", "-o", str(app / "bin_out"), env_extra=env_global)
    assert built.returncode == 0, built.stdout + built.stderr
    run = subprocess.run([str(app / "bin_out")], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0


def test_kova_global_cache_zero_overrides_keel_global_cache(tmp_path: Path):
    """Verify KOVA_GLOBAL_CACHE=0 takes precedence over KEEL_GLOBAL_CACHE=1
    when no BUILD_CAS_ROOT_VARIABLES are set."""
    repo = tmp_path / "repo_override"
    rev = _create_simple_git_pkg(repo, "cached_lib", 77)
    app = tmp_path / "app_override"
    app.mkdir()
    (app / "mod.kova").write_text(
        f'Mod {{\n  name: "app",\n  version: "0.1.0",\n  deps: {{\n'
        f'    cached_lib: {{ git: "{repo.as_posix()}", rev: "{rev}" }}\n  }}\n}}\n',
        encoding="utf-8",
    )

    isolated_home = tmp_path / "home_override"
    isolated_home.mkdir()
    default_cas_dir = isolated_home / ".cache" / "kova"
    env_override = {
        "KOVA_GLOBAL_CACHE": "0",
        "KEEL_GLOBAL_CACHE": "1",
        "HOME": str(isolated_home),
        "USERPROFILE": str(isolated_home),
        "XDG_CACHE_HOME": str(isolated_home / ".cache"),
        "LOCALAPPDATA": str(isolated_home / "AppData" / "Local"),
    }

    fetched = _run_kova_clean_cache_env(app, "fetch", env_extra=env_override)
    assert fetched.returncode == 0, fetched.stdout + fetched.stderr

    assert (app / ".kova-cache" / f"cached_lib@{rev}" / "cached_lib.kova").is_file()
    assert not (default_cas_dir / "p").exists()
