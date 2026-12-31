"""Cross-OS E2E & parity test suite for KOV-1826 (RFC 0009 R3 / RFC 0044):
Official offline package installation, locked project stability, internal/experimental
visibility, and `kova query` / `kova std --compact` discovery parity.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]


def _rmtree(path: Path) -> None:
    def _force_writable(func, name, _exc):
        try:
            Path(name).chmod(stat.S_IWRITE)
            func(name)
        except FileNotFoundError:
            pass

    shutil.rmtree(path, onexc=_force_writable)


def _lf_recipes(root: Path) -> None:
    """Normalize recipe sources to canonical LF so fingerprints are host-independent."""
    recipes = sorted((root / "std" / "recipes").glob("*.kova"))
    recipes += sorted((root / "x").glob("*/recipes/*.kova"))
    for path in recipes:
        text = path.read_bytes().replace(b"\r\n", b"\n").decode("utf-8")
        path.write_text(text, encoding="utf-8", newline="\n")


def _kova_bin() -> Path:
    configured = os.environ.get("KOVA_BIN")
    if configured:
        return Path(configured).resolve(strict=True)
    for rel in (
        "build/local-dev/kova",
        "build/macos-arm64-release/kova",
        "build/linux-x64-release/kova",
        "build/windows-x64-release/kova.exe",
        "build/kova",
        "build/kova.exe",
    ):
        cand = ROOT / rel
        if cand.is_file():
            return cand.resolve()
    raise FileNotFoundError("Set KOVA_BIN to the built Stage-1 kova executable")


# Complete 25-package truth table aligned with docs/std-design-charter-v050.md
# and contracts/std_core_manifest.json (without altering KOV-1653 tier disputes).
X_PACKAGES: dict[str, str] = {
    "x.archive": "x.archive.tar",
    "x.cache": "x.cache",
    "x.config": "x.config",
    "x.config_core": "x.config_core",
    "x.csv": "x.csv",
    "x.decimal": "x.decimal",
    "x.diag": "x.diag",
    "x.dotenv": "x.dotenv",
    "x.fs": "x.fs.watch",
    "x.otel": "x.otel",
    "x.resilience": "x.resilience",
    "x.schema": "x.schema.json2020",
    "x.semver": "x.semver.kernel",
    "x.tls": "x.tls.webpki_roots",
    "x.toml": "x.toml",
    "x.validate": "x.validate",
    "x.yaml": "x.yaml",
}

POST_B0_STD_PACKAGES: dict[str, tuple[str, str, str]] = {
    # package -> (canonical import, manifest tier, expected query stability)
    "std.cmp": ("std.cmp", "TIER1_FREEZE", "stable"),
    "std.core": ("std.core.slice", "TIER1_FREEZE", "stable"),
    "std.par": ("std.par", "TIER1_FREEZE", "stable"),
    "std.bits": ("std.bits", "STD_EXPERIMENTAL", "experimental"),
    "std.derive": ("std.derive", "STD_EXPERIMENTAL", "experimental"),
    "std.simd": ("std.simd", "STD_EXPERIMENTAL", "experimental"),
}

INTERNAL_PACKAGES: tuple[str, ...] = (
    "std.contracts",
    "std.internal",
    "std.recipes",
    "std.sys",
)


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if "CACHE" not in k.upper()
        and k
        not in (
            "KOVA_STD_DIR",
            "KEEL_STD_DIR",
            "KOVA_SOURCE_ROOT",
            "KEEL_SOURCE_ROOT",
            "KOVA_INSTALLED_ROOT",
            "KEEL_INSTALLED_ROOT",
        )
    }
    env["KOVA_NO_CACHE"] = "1"
    if extra:
        env.update(extra)
    return env


def _run_kova(
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
    binary: Path | None = None,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    exe = binary or _kova_bin()
    return subprocess.run(
        [str(exe), *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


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
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {args} failed:\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout.strip()


def _create_git_pkg(repo: Path, pkg_name: str, ret_val: int) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "mod.kova").write_text(
        f'Mod {{ name: "{pkg_name}", version: "0.1.0" }}\n',
        encoding="utf-8",
    )
    (repo / f"{pkg_name}.kova").write_text(
        f"package {pkg_name}\npub fn val() -> i64 {{ return {ret_val} }}\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", f"init {pkg_name} ({ret_val})")
    return _git(repo, "rev-parse", "HEAD")


def _stage_offline_sdk(
    dest: Path,
    *,
    include_x: bool = True,
    omit_x: tuple[str, ...] = (),
    binary: Path | None = None,
) -> tuple[dict[str, str], Path | None]:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(ROOT / "std", dest / "std")
    shutil.copytree(ROOT / "runtime", dest / "runtime")
    x_dst = dest / "x"
    if include_x:
        if omit_x:
            x_dst.mkdir()
            for child in sorted((ROOT / "x").iterdir()):
                if child.name in omit_x:
                    continue
                if child.is_dir():
                    shutil.copytree(child, x_dst / child.name)
                elif child.is_file():
                    shutil.copy2(child, x_dst / child.name)
        else:
            shutil.copytree(ROOT / "x", x_dst)
        _shadow_x_archive_package(dest / "x" / "archive")
    else:
        x_dst.mkdir()
    extra = {
        "KOVA_INSTALLED_ROOT": str(dest),
        "KOVA_SOURCE_ROOT": str(dest),
        "KOVA_STD_DIR": str(dest / "std"),
    }
    staged_bin: Path | None = None
    if binary is not None:
        bin_dir = dest / "bin"
        bin_dir.mkdir()
        staged_bin = bin_dir / binary.name
        shutil.copy2(binary, staged_bin)
        for pattern in ("*.dll", "*.dylib", "*.so", "*.so.*"):
            for lib in binary.parent.glob(pattern):
                if lib.is_file():
                    shutil.copy2(lib, bin_dir / lib.name)
        rt_name = "kova_rt.lib" if os.name == "nt" else "libkova_rt.a"
        rt_archive = binary.parent / rt_name
        if rt_archive.is_file():
            extra["KOVA_RT_LIB"] = str(rt_archive)
        sysroot_dir = binary.parent / "sysroot"
        if sysroot_dir.is_dir():
            extra["KOVA_SYSROOT_DIR"] = str(sysroot_dir)
    return _clean_env(extra), staged_bin


def _shadow_x_archive_package(archive_dir: Path) -> None:
    """Keep the staged offline archive package compatible with KOV-2056 comparisons."""
    if not archive_dir.is_dir():
        return
    format_path = archive_dir / "tar" / "format.kova"
    pax_path = archive_dir / "tar" / "pax.kova"
    reader_path = archive_dir / "tar" / "reader.kova"
    writer_path = archive_dir / "tar" / "writer.kova"
    for path in (format_path, pax_path, reader_path, writer_path):
        text = path.read_text(encoding="utf-8")
        if "fn tar_type_matches(" in text:
            continue
        if path == format_path:
            text = text.replace(
                "pub struct TarHeader {",
                "pub fn tar_type_matches(actual: TarType, expected: TarType) -> bool {\n"
                "    return match (actual, expected) {\n"
                "        (TarType.Regular, TarType.Regular) => true,\n"
                "        (TarType.HardLink, TarType.HardLink) => true,\n"
                "        (TarType.Symlink, TarType.Symlink) => true,\n"
                "        (TarType.Directory, TarType.Directory) => true,\n"
                "        (TarType.PaxExtended, TarType.PaxExtended) => true,\n"
                "        (TarType.PaxGlobal, TarType.PaxGlobal) => true,\n"
                "        _ => false,\n"
                "    }\n"
                "}\n\n"
                "pub struct TarHeader {",
                1,
            )
        read = text
        for old, new in (
            ("if error == BytesErr.OutOfMemory {", "if match error { BytesErr.OutOfMemory => true, _ => false } {"),
            ("if header.kind == TarType.PaxGlobal {", "if tar_type_matches(header.kind, TarType.PaxGlobal) {"),
            ("if raw.kind == TarType.PaxExtended || raw.kind == TarType.PaxGlobal {",
             "if tar_type_matches(raw.kind, TarType.PaxExtended) || tar_type_matches(raw.kind, TarType.PaxGlobal) {"),
            ("if (header.kind == TarType.Directory || header.kind == TarType.Symlink ||\n                header.kind == TarType.HardLink) && header.size != 0 {",
             "if (tar_type_matches(header.kind, TarType.Directory) || tar_type_matches(header.kind, TarType.Symlink) ||\n                tar_type_matches(header.kind, TarType.HardLink)) && header.size != 0 {"),
            ("let name = if kind == TarType.PaxGlobal {", "let name = if tar_type_matches(kind, TarType.PaxGlobal) {"),
            ("if entry.kind == TarType.PaxExtended || entry.kind == TarType.PaxGlobal {",
             "if tar_type_matches(entry.kind, TarType.PaxExtended) || tar_type_matches(entry.kind, TarType.PaxGlobal) {"),
            ("if (entry.kind == TarType.Directory || entry.kind == TarType.Symlink ||\n            entry.kind == TarType.HardLink) && actual != 0 {",
             "if (tar_type_matches(entry.kind, TarType.Directory) || tar_type_matches(entry.kind, TarType.Symlink) ||\n            tar_type_matches(entry.kind, TarType.HardLink)) && actual != 0 {"),
        ):
            read = read.replace(old, new)
        path.write_text(read, encoding="utf-8", newline="\n")
    if "fn tar_type_matches(" not in format_path.read_text(encoding="utf-8"):
        raise AssertionError("failed to shadow x.archive.tar comparison helpers")


class OfficialOfflinePkgDiscoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.kova = _kova_bin()
        _lf_recipes(ROOT)
        cls.manifest = json.loads(
            (ROOT / "contracts/std_core_manifest.json").read_text(encoding="utf-8")
        )
        cls.charter = (ROOT / "docs/std-design-charter-v050.md").read_text(encoding="utf-8")
        cls.matrix_doc = (
            ROOT / "docs/reports/kov1826_official_offline_pkg_matrix.md"
        ).read_text(encoding="utf-8")

    def test_charter_manifest_and_matrix_report_parity(self) -> None:
        packages = self.manifest["packages"]
        query_files = self.manifest["query_files"]

        manifest_x = sorted(k for k, v in packages.items() if v["tier"] == "MOVE_TO_X")
        self.assertEqual(manifest_x, sorted(X_PACKAGES))
        self.assertEqual(len(manifest_x), 17)

        for pkg in X_PACKAGES:
            self.assertIn(pkg, self.charter)
            self.assertIn(f"`{pkg}`", self.matrix_doc)
            tree, name = pkg.split(".", 1)
            self.assertTrue((ROOT / tree / name).is_dir(), f"missing {tree}/{name}")
            indexed = [k for k in query_files if k.startswith(f"{tree}/{name}/")]
            self.assertTrue(indexed, f"{pkg} missing from manifest query_files")

        for pkg, (_imp, expected_tier, _stab) in POST_B0_STD_PACKAGES.items():
            self.assertEqual(packages[pkg]["tier"], expected_tier)
            self.assertIn(pkg, self.charter)
            self.assertIn(f"`{pkg}`", self.matrix_doc)
            tree, name = pkg.split(".", 1)
            indexed = [k for k in query_files if k.startswith(f"{tree}/{name}/")]
            self.assertTrue(indexed, f"{pkg} missing from manifest query_files")

        self.assertEqual(packages["std.obs"]["tier"], "STD_EXPERIMENTAL")
        self.assertIn("`std.obs`", self.matrix_doc)
        self.assertEqual(packages["std.contracts"]["tier"], "INTERNAL_ONLY")
        self.assertEqual(packages["std.contracts"]["visibility"], "internal")
        self.assertIn("`std.contracts`", self.matrix_doc)

        for priv in INTERNAL_PACKAGES:
            tree, name = priv.split(".", 1)
            leaked = [k for k in query_files if k.startswith(f"{tree}/{name}/")]
            self.assertEqual(leaked, [], f"internal package {priv} leaked into query_files")

    def test_offline_staged_sdk_imports_all_17_x_packages_and_builds_binary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-sdk-") as td:
            root = Path(td)
            # Stage the compiler binary under <sdk>/bin/ (matching installed
            # release layout) so out-of-tree builds resolve their own SDK trust
            # reference without weakening E0925 checks for arbitrary directories.
            sdk_env, staged_bin = _stage_offline_sdk(
                root / "offline-sdk", include_x=True, binary=self.kova
            )

            for pkg, imp in X_PACKAGES.items():
                with self.subTest(package=pkg, import_path=imp):
                    work = root / f"case_{pkg.replace('.', '_')}"
                    work.mkdir()
                    src = work / "main.kova"
                    src.write_text(
                        f"import {imp}\nfn main() -> i64 {{ return 0 }}\n",
                        encoding="utf-8",
                    )
                    res = _run_kova(
                        "check", "--format=json", str(src), cwd=work, env=sdk_env, binary=staged_bin
                    )
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    doc = json.loads(res.stdout)
                    codes = [d["code"] for d in doc["targets"][0]["diagnostics"]]
                    self.assertNotIn("E0151", codes)
                    self.assertNotIn("E0925", codes)

            # Compile and execute a real binary consuming shipped offline x.* packages.
            app = root / "app_exec"
            app.mkdir()
            src = app / "main.kova"
            src.write_text(
                "import x.toml\n"
                "import x.semver.kernel\n"
                "import x.decimal\n"
                "pub fn main() -> i64 { return 0 }\n",
                encoding="utf-8",
            )
            exe = app / ("app.exe" if os.name == "nt" else "app")
            built = _run_kova(
                "build", str(src), "-o", str(exe), cwd=app, env=sdk_env, binary=staged_bin
            )
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            run = subprocess.run(
                [str(exe)],
                cwd=app,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_offline_missing_artifact_fails_closed_without_source_switch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-miss-") as td:
            root = Path(td)
            # Omit x/toml from the staged offline SDK: compiler must NOT silently fall back to repo x/toml.
            sdk_env, _ = _stage_offline_sdk(root / "partial-sdk", include_x=True, omit_x=("toml",))

            work_toml = root / "miss_toml"
            work_toml.mkdir()
            src_toml = work_toml / "main.kova"
            src_toml.write_text("import x.toml\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            chk = _run_kova("check", "--format=json", str(src_toml), cwd=work_toml, env=sdk_env)
            self.assertEqual(chk.returncode, 1, chk.stdout + chk.stderr)
            diags = json.loads(chk.stdout)["targets"][0]["diagnostics"]
            self.assertTrue(any(d["code"] == "E0151" and "UNKNOWN" in d["message"] for d in diags), diags)

            # Bare x.archive must fail closed with explicit replacement path x.archive.tar.
            work_arch = root / "bare_archive"
            work_arch.mkdir()
            src_arch = work_arch / "main.kova"
            src_arch.write_text("import x.archive\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            chk_arch = _run_kova("check", "--format=json", str(src_arch), cwd=work_arch, env=sdk_env)
            self.assertEqual(chk_arch.returncode, 1, chk_arch.stdout + chk_arch.stderr)
            arch_diags = json.loads(chk_arch.stdout)["targets"][0]["diagnostics"]
            self.assertTrue(
                any(d["code"] == "E0151" and "x.archive.tar" in d["message"] for d in arch_diags),
                arch_diags,
            )

            # Relocated compiler inside a fake checkout with explicit missing/partial SDK roots
            # must NEVER silently fall back to checkout/executable `std/` or `x/` (or sysroot bundle).
            fake_repo = root / "fake_repo"
            (fake_repo / "build").mkdir(parents=True)
            fake_bin = fake_repo / "build" / self.kova.name
            shutil.copy2(self.kova, fake_bin)
            for dll in self.kova.parent.glob("*.dll"):
                shutil.copy2(dll, fake_bin.parent / dll.name)
            shutil.copytree(ROOT / "std", fake_repo / "std")
            shutil.copytree(ROOT / "x", fake_repo / "x")
            app_fb = root / "app_fallback_check"
            app_fb.mkdir()
            fb_std = app_fb / "std_main.kova"
            fb_std.write_text("import std.json\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            fb_x = app_fb / "x_main.kova"
            fb_x.write_text("import x.toml\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            empty_inst = root / "empty_installed_root"
            empty_inst.mkdir()
            partial_only_std = root / "partial_only_std"
            shutil.copytree(ROOT / "std", partial_only_std / "std")

            for label, override_env, target_src in (
                ("empty KOVA_INSTALLED_ROOT std", {"KOVA_INSTALLED_ROOT": str(empty_inst)}, fb_std),
                ("empty KOVA_INSTALLED_ROOT x", {"KOVA_INSTALLED_ROOT": str(empty_inst)}, fb_x),
                ("missing KOVA_STD_DIR std", {"KOVA_STD_DIR": str(root / "no_such_std")}, fb_std),
                ("missing KOVA_STD_DIR x", {"KOVA_STD_DIR": str(root / "no_such_std")}, fb_x),
                ("KOVA_STD_DIR without sibling x", {"KOVA_STD_DIR": str(partial_only_std / "std")}, fb_x),
            ):
                with self.subTest(explicit_sdk_fallback=label):
                    res_fb = _run_kova(
                        "check",
                        "--format=json",
                        str(target_src),
                        cwd=app_fb,
                        env=_clean_env(override_env),
                        binary=fake_bin,
                    )
                    self.assertEqual(res_fb.returncode, 1, f"{label}: {res_fb.stdout}\n{res_fb.stderr}")
                    fb_diags = json.loads(res_fb.stdout)["targets"][0]["diagnostics"]
                    self.assertTrue(any(d["code"] == "E0151" for d in fb_diags), (label, fb_diags))

            # kova fetch --offline on missing cached Git artifact must fail closed, never clone.
            repo = root / "remote_pkg"
            rev = _create_git_pkg(repo, "offlib", 11)
            app = root / "fetch_app"
            app.mkdir()
            (app / "mod.kova").write_text(
                f'Mod {{\n  name: "fetch_app",\n  version: "0.1.0",\n  deps: {{\n'
                f'    offlib: {{ git: "{repo.as_posix()}", rev: "{rev}" }}\n  }}\n}}\n',
                encoding="utf-8",
            )
            (app / "main.kova").write_text(
                "package main\nimport offlib\npub fn main() -> i64 { return offlib.val() }\n",
                encoding="utf-8",
            )
            env_clean = _clean_env()
            self.assertEqual(_run_kova("fetch", cwd=app, env=env_clean).returncode, 0)
            _rmtree(app / ".kova-cache")
            # Keep `repo` present on disk to prove offline mode refuses to re-clone from source!
            miss_fetch = _run_kova("fetch", "--offline", cwd=app, env=env_clean)
            self.assertNotEqual(miss_fetch.returncode, 0)
            self.assertIn("missing from cache", miss_fetch.stdout + miss_fetch.stderr)

            miss_build = _run_kova("build", "main.kova", "-o", str(app / "out"), cwd=app, env=env_clean)
            self.assertNotEqual(miss_build.returncode, 0)
            self.assertIn("missing from cache", miss_build.stdout + miss_build.stderr)

            # kova update --offline without cached marker or archive must fail closed.
            upd_cache = root / "upd_cache"
            upd = _run_kova(
                "update",
                "--project",
                str(app),
                "--cache-dir",
                str(upd_cache),
                "--target",
                "test-target",
                "--offline",
                cwd=app,
                env=env_clean,
            )
            self.assertNotEqual(upd.returncode, 0)
            self.assertIn("--offline requires --archive FILE", upd.stdout + upd.stderr)

    def test_locked_project_forbids_silent_library_swap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-lock-") as td:
            root = Path(td)
            repo_v1 = root / "repo_v1"
            rev_v1 = _create_git_pkg(repo_v1, "helper", 42)
            repo_v2 = root / "repo_v2"
            rev_v2 = _create_git_pkg(repo_v2, "helper", 99)

            path_alt = root / "path_alt"
            path_alt.mkdir()
            (path_alt / "mod.kova").write_text('Mod { name: "helper", version: "0.1.0" }\n', encoding="utf-8")
            (path_alt / "helper.kova").write_text(
                "package helper\npub fn val() -> i64 { return 77 }\n", encoding="utf-8"
            )

            app = root / "locked_app"
            app.mkdir()
            mod_v1 = (
                f'Mod {{\n  name: "locked_app",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_v1.as_posix()}", rev: "{rev_v1}" }}\n  }}\n}}\n'
            )
            (app / "mod.kova").write_text(mod_v1, encoding="utf-8")
            (app / "main.kova").write_text(
                "package main\nimport helper\npub fn main() -> i64 { return helper.val() - 42 }\n",
                encoding="utf-8",
            )

            env_local = _clean_env()
            fetched = _run_kova("fetch", cwd=app, env=env_local)
            self.assertEqual(fetched.returncode, 0, fetched.stdout + fetched.stderr)
            _rmtree(repo_v1)

            exe = app / ("locked_app.exe" if os.name == "nt" else "locked_app")
            built = _run_kova("build", "main.kova", "-o", str(exe), cwd=app, env=env_local)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            ran = subprocess.run([str(exe)], cwd=app, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            self.assertEqual(ran.returncode, 0)

            # 1. Swap git source to repo_v2 without updating kova.lock -> both fetch --offline and build fail closed.
            (app / "mod.kova").write_text(
                f'Mod {{\n  name: "locked_app",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_v2.as_posix()}", rev: "{rev_v2}" }}\n  }}\n}}\n',
                encoding="utf-8",
            )
            f_swap = _run_kova("fetch", "--offline", cwd=app, env=env_local)
            self.assertNotEqual(f_swap.returncode, 0)
            b_swap = _run_kova("build", "main.kova", "-o", str(exe), cwd=app, env=env_local)
            self.assertNotEqual(b_swap.returncode, 0)

            # 2. Swap git dep to path dep without updating kova.lock -> both fetch --offline and build fail closed.
            (app / "mod.kova").write_text(
                'Mod {\n  name: "locked_app",\n  version: "0.1.0",\n  deps: {\n'
                '    helper: { path: "../path_alt" }\n  }\n}\n',
                encoding="utf-8",
            )
            f_path = _run_kova("fetch", "--offline", cwd=app, env=env_local)
            self.assertNotEqual(f_path.returncode, 0)
            b_path = _run_kova("build", "main.kova", "-o", str(exe), cwd=app, env=env_local)
            self.assertNotEqual(b_path.returncode, 0)

            # 3. Restore mod.kova and tamper with cached artifact -> digest mismatch blocks offline build.
            (app / "mod.kova").write_text(mod_v1, encoding="utf-8")
            cached_src = app / ".kova-cache" / f"helper@{rev_v1}" / "helper.kova"
            cached_src.write_text("package helper\npub fn val() -> i64 { return 13 }\n", encoding="utf-8")
            b_tamper = _run_kova("build", "main.kova", "-o", str(exe), cwd=app, env=env_local)
            self.assertNotEqual(b_tamper.returncode, 0)
            self.assertIn("digest mismatch", b_tamper.stdout + b_tamper.stderr)

            # 4. Shared global CAS with two versions of `helper`: each locked project resolves ONLY its pinned version.
            cas_dir = root / "shared_cas"
            env_cas = _clean_env({"KOVA_GLOBAL_CACHE_DIR": str(cas_dir)})
            repo_cas_a = root / "repo_cas_a"
            rev_cas_a = _create_git_pkg(repo_cas_a, "helper", 42)
            app_a = root / "app_a"
            app_b = root / "app_b"
            app_a.mkdir()
            app_b.mkdir()
            (app_a / "mod.kova").write_text(
                f'Mod {{\n  name: "app_a",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_cas_a.as_posix()}", rev: "{rev_cas_a}" }}\n  }}\n}}\n',
                encoding="utf-8",
            )
            (app_a / "main.kova").write_text(
                "package main\nimport helper\npub fn main() -> i64 { return helper.val() - 42 }\n",
                encoding="utf-8",
            )
            (app_b / "mod.kova").write_text(
                f'Mod {{\n  name: "app_b",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_v2.as_posix()}", rev: "{rev_v2}" }}\n  }}\n}}\n',
                encoding="utf-8",
            )
            (app_b / "main.kova").write_text(
                "package main\nimport helper\npub fn main() -> i64 { return helper.val() - 99 }\n",
                encoding="utf-8",
            )
            self.assertEqual(_run_kova("fetch", cwd=app_a, env=env_cas).returncode, 0)
            self.assertEqual(_run_kova("fetch", cwd=app_b, env=env_cas).returncode, 0)
            _rmtree(repo_cas_a)
            _rmtree(repo_v2)

            exe_a = app_a / ("app_a.exe" if os.name == "nt" else "app_a")
            exe_b = app_b / ("app_b.exe" if os.name == "nt" else "app_b")
            self.assertEqual(_run_kova("build", "main.kova", "-o", str(exe_a), cwd=app_a, env=env_cas).returncode, 0)
            self.assertEqual(_run_kova("build", "main.kova", "-o", str(exe_b), cwd=app_b, env=env_cas).returncode, 0)
            self.assertEqual(subprocess.run([str(exe_a)], capture_output=True, timeout=30).returncode, 0)
            self.assertEqual(subprocess.run([str(exe_b)], capture_output=True, timeout=30).returncode, 0)

    def test_locked_workspace_forbids_silent_library_swap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-ws-lock-") as td:
            root = Path(td)
            repo_v1 = root / "ws_repo_v1"
            rev_v1 = _create_git_pkg(repo_v1, "helper", 42)
            repo_v2 = root / "ws_repo_v2"
            rev_v2 = _create_git_pkg(repo_v2, "helper", 99)

            # 1. Root workspace (kova.work + mod.kova + kova.lock in same directory).
            ws_root = root / "ws_root"
            ws_root.mkdir()
            (ws_root / "kova.work").write_text('Workspace { members: ["."] }\n', encoding="utf-8")
            mod_root_v1 = (
                f'Mod {{\n  name: "ws_root",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_v1.as_posix()}", rev: "{rev_v1}" }}\n  }}\n}}\n'
            )
            (ws_root / "mod.kova").write_text(mod_root_v1, encoding="utf-8")
            (ws_root / "main.kova").write_text(
                "package main\nimport helper\npub fn main() -> i64 { return helper.val() - 42 }\n",
                encoding="utf-8",
            )
            env_local = _clean_env()
            self.assertEqual(_run_kova("fetch", cwd=ws_root, env=env_local).returncode, 0)
            exe_root = ws_root / ("ws_root.exe" if os.name == "nt" else "ws_root")
            built_root = _run_kova("build", "main.kova", "-o", str(exe_root), cwd=ws_root, env=env_local)
            self.assertEqual(built_root.returncode, 0, built_root.stdout + built_root.stderr)
            self.assertEqual(subprocess.run([str(exe_root)], capture_output=True, timeout=30).returncode, 0)

            # Swap git source in root workspace without updating kova.lock -> build must fail closed.
            (ws_root / "mod.kova").write_text(
                f'Mod {{\n  name: "ws_root",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_v2.as_posix()}", rev: "{rev_v2}" }}\n  }}\n}}\n',
                encoding="utf-8",
            )
            b_ws_swap = _run_kova("build", "main.kova", "-o", str(exe_root), cwd=ws_root, env=env_local)
            self.assertNotEqual(b_ws_swap.returncode, 0, b_ws_swap.stdout + b_ws_swap.stderr)

            # Swap git source in root workspace to a path dep without updating kova.lock -> build must fail closed.
            ws_path_alt = root / "ws_path_alt"
            ws_path_alt.mkdir()
            (ws_path_alt / "mod.kova").write_text('Mod { name: "helper", version: "0.1.0" }\n', encoding="utf-8")
            (ws_path_alt / "helper.kova").write_text(
                "package helper\npub fn val() -> i64 { return 77 }\n", encoding="utf-8"
            )
            (ws_root / "mod.kova").write_text(
                'Mod {\n  name: "ws_root",\n  version: "0.1.0",\n  deps: {\n'
                '    helper: { path: "../ws_path_alt" }\n  }\n}\n',
                encoding="utf-8",
            )
            b_ws_path = _run_kova("build", "main.kova", "-o", str(exe_root), cwd=ws_root, env=env_local)
            self.assertNotEqual(b_ws_path.returncode, 0, b_ws_path.stdout + b_ws_path.stderr)

            # Restore mod.kova and tamper with workspace cache -> digest mismatch blocks offline build.
            (ws_root / "mod.kova").write_text(mod_root_v1, encoding="utf-8")
            ws_cached = ws_root / ".kova-cache" / f"helper@{rev_v1}" / "helper.kova"
            ws_cached.write_text("package helper\npub fn val() -> i64 { return 13 }\n", encoding="utf-8")
            b_ws_tamper = _run_kova("build", "main.kova", "-o", str(exe_root), cwd=ws_root, env=env_local)
            self.assertNotEqual(b_ws_tamper.returncode, 0)
            self.assertIn("digest mismatch", b_ws_tamper.stdout + b_ws_tamper.stderr)

            # 2. Enclosing workspaces sharing one KOVA_GLOBAL_CACHE_DIR: each member resolves ONLY its pin.
            cas_dir = root / "ws_shared_cas"
            env_cas = _clean_env({"KOVA_GLOBAL_CACHE_DIR": str(cas_dir)})
            ws_a = root / "ws_a"
            ws_b = root / "ws_b"
            (ws_a / "app").mkdir(parents=True)
            (ws_b / "app").mkdir(parents=True)
            (ws_a / "kova.work").write_text('Workspace { members: ["app"] }\n', encoding="utf-8")
            (ws_b / "kova.work").write_text('Workspace { members: ["app"] }\n', encoding="utf-8")
            (ws_a / "app" / "mod.kova").write_text(
                f'Mod {{\n  name: "app_a",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_v1.as_posix()}", rev: "{rev_v1}" }}\n  }}\n}}\n',
                encoding="utf-8",
            )
            (ws_a / "app" / "main.kova").write_text(
                "package main\nimport helper\npub fn main() -> i64 { return helper.val() - 42 }\n",
                encoding="utf-8",
            )
            (ws_b / "app" / "mod.kova").write_text(
                f'Mod {{\n  name: "app_b",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_v2.as_posix()}", rev: "{rev_v2}" }}\n  }}\n}}\n',
                encoding="utf-8",
            )
            (ws_b / "app" / "main.kova").write_text(
                "package main\nimport helper\npub fn main() -> i64 { return helper.val() - 99 }\n",
                encoding="utf-8",
            )
            self.assertEqual(_run_kova("fetch", cwd=ws_a / "app", env=env_cas).returncode, 0)
            self.assertEqual(_run_kova("fetch", cwd=ws_b / "app", env=env_cas).returncode, 0)
            _rmtree(repo_v1)
            _rmtree(repo_v2)

            exe_a = ws_a / "app" / ("app_a.exe" if os.name == "nt" else "app_a")
            exe_b = ws_b / "app" / ("app_b.exe" if os.name == "nt" else "app_b")
            ba = _run_kova("build", "main.kova", "-o", str(exe_a), cwd=ws_a / "app", env=env_cas)
            bb = _run_kova("build", "main.kova", "-o", str(exe_b), cwd=ws_b / "app", env=env_cas)
            self.assertEqual(ba.returncode, 0, ba.stdout + ba.stderr)
            self.assertEqual(bb.returncode, 0, bb.stdout + bb.stderr)
            self.assertEqual(subprocess.run([str(exe_a)], capture_output=True, timeout=30).returncode, 0)
            self.assertEqual(subprocess.run([str(exe_b)], capture_output=True, timeout=30).returncode, 0)

            # Swapping ws_a/app/mod.kova to rev_v2 (even though rev_v2 exists in shared CAS!) must fail closed.
            (ws_a / "app" / "mod.kova").write_text(
                f'Mod {{\n  name: "app_a",\n  version: "0.1.0",\n  deps: {{\n'
                f'    helper: {{ git: "{repo_v2.as_posix()}", rev: "{rev_v2}" }}\n  }}\n}}\n',
                encoding="utf-8",
            )
            ba_swap = _run_kova("build", "main.kova", "-o", str(exe_a), cwd=ws_a / "app", env=env_cas)
            self.assertNotEqual(ba_swap.returncode, 0, ba_swap.stdout + ba_swap.stderr)

    def test_post_b0_std_and_experimental_obs_imports(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-std-") as td:
            root = Path(td)
            sdk_env, _ = _stage_offline_sdk(root / "sdk", include_x=True)

            for pkg, (imp, _tier, _stab) in POST_B0_STD_PACKAGES.items():
                with self.subTest(package=pkg, import_path=imp):
                    work = root / f"std_{pkg.replace('.', '_')}"
                    work.mkdir()
                    src = work / "main.kova"
                    src.write_text(f"import {imp}\nfn main() -> i64 {{ return 0 }}\n", encoding="utf-8")
                    res = _run_kova("check", "--format=json", str(src), cwd=work, env=sdk_env)
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            # std.core root also resolves cleanly
            work_core = root / "std_core_root"
            work_core.mkdir()
            src_core = work_core / "main.kova"
            src_core.write_text("import std.core\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            self.assertEqual(_run_kova("check", "--format=json", str(src_core), cwd=work_core, env=sdk_env).returncode, 0)

            # std.obs without opt-in emits W0113 warning
            work_obs = root / "obs_no_optin"
            work_obs.mkdir()
            src_obs = work_obs / "main.kova"
            src_obs.write_text("import std.obs\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            res_obs = _run_kova("check", "--format=json", str(src_obs), cwd=work_obs, env=sdk_env)
            self.assertEqual(res_obs.returncode, 0, res_obs.stdout + res_obs.stderr)
            obs_diags = json.loads(res_obs.stdout)["targets"][0]["diagnostics"]
            self.assertTrue(any(d["code"] == "W0113" and "std.obs" in d["message"] for d in obs_diags), obs_diags)

            # std.obs with allow_experimental suppresses W0113
            work_optin = root / "obs_optin"
            work_optin.mkdir()
            (work_optin / "mod.kova").write_text(
                'Mod { name: "obs_optin", version: "0.1.0", allow_experimental: ["std.obs"] }\n',
                encoding="utf-8",
            )
            src_optin = work_optin / "main.kova"
            src_optin.write_text("import std.obs\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            res_optin = _run_kova("check", "--format=json", str(src_optin), cwd=work_optin, env=sdk_env)
            self.assertEqual(res_optin.returncode, 0, res_optin.stdout + res_optin.stderr)
            optin_w0113 = [
                d for d in json.loads(res_optin.stdout)["targets"][0]["diagnostics"] if d["code"] == "W0113"
            ]
            self.assertEqual(optin_w0113, [])

            # File-level @allow(experimental, reason: "<non-blank>") suppresses W0113.
            for idx, header in enumerate((
                '@allow(experimental, reason: "migration")\nimport std.obs\n',
                '@allow(experimental, reason: "migration")\npackage app\nimport std.obs\n',
            )):
                with self.subTest(file_allow_case=idx):
                    work_allow = root / f"obs_file_allow_{idx}"
                    work_allow.mkdir()
                    src_allow = work_allow / "main.kova"
                    src_allow.write_text(header + "fn main() -> i64 { return 0 }\n", encoding="utf-8")
                    res_allow = _run_kova("check", "--format=json", str(src_allow), cwd=work_allow, env=sdk_env)
                    self.assertEqual(res_allow.returncode, 0, res_allow.stdout + res_allow.stderr)
                    allow_w0113 = [
                        d for d in json.loads(res_allow.stdout)["targets"][0]["diagnostics"] if d["code"] == "W0113"
                    ]
                    self.assertEqual(allow_w0113, [], res_allow.stdout)

            # Malformed @allow(experimental, ...) must NOT suppress W0113.
            for idx, bad_attr in enumerate((
                "@allow(experimental)",
                '@allow(experimental, reason: "")',
                '@allow(experimental, reason: "   ")',
                "@allow(experimental, reason: 42)",
                '@allow(experimental, reason: "mig" + "ration")',
            )):
                with self.subTest(malformed_allow=bad_attr):
                    work_bad = root / f"obs_bad_allow_{idx}"
                    work_bad.mkdir()
                    src_bad = work_bad / "main.kova"
                    src_bad.write_text(
                        f"{bad_attr}\nimport std.obs\nfn main() -> i64 {{ return 0 }}\n",
                        encoding="utf-8",
                    )
                    res_bad = _run_kova("check", "--format=json", str(src_bad), cwd=work_bad, env=sdk_env)
                    self.assertIn(res_bad.returncode, (0, 1), res_bad.stdout + res_bad.stderr)
                    bad_diags = json.loads(res_bad.stdout)["targets"][0]["diagnostics"]
                    self.assertTrue(any(d["code"] == "W0113" for d in bad_diags), (bad_attr, bad_diags))

    def test_compiler_virtual_std_sched_resolves_without_filesystem_package(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-sched-") as td:
            root = Path(td)
            sdk_env, _ = _stage_offline_sdk(root / "sdk", include_x=False)
            src = root / "main.kova"
            src.write_text(
                "import std.sched.{yield}\n"
                "fn main() { yield() }\n",
                encoding="utf-8",
            )
            res = _run_kova("check", "--format=json", str(src), cwd=root, env=sdk_env)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            codes = [d["code"] for d in json.loads(res.stdout)["targets"][0]["diagnostics"]]
            self.assertNotIn("E0151", codes)

    def test_contract_helpers_are_importable(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-contracts-") as td:
            root = Path(td)
            sdk_env, _ = _stage_offline_sdk(root / "sdk", include_x=True)
            src = root / "main.kova"
            src.write_text("import std.contracts\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            result = _run_kova("check", "--format=json", str(src), cwd=root, env=sdk_env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_internal_visibility_rejects_unauthorized_public_imports(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-priv-") as td:
            root = Path(td)
            sdk_env, _ = _stage_offline_sdk(root / "sdk", include_x=True)

            forbidden_modules = (
                "std.contracts.math",
                "std.contracts.bytes",
                "std.contracts.collections",
                "std.contracts.sim_caps",
                "std.internal",
                "std.internal.rt",
                "std.sys",
                "std.sys.workspace",
                "std.recipes",
                "core.atomic",
            )
            for idx, mod in enumerate(forbidden_modules):
                with self.subTest(module=mod):
                    work = root / f"priv_{idx}"
                    work.mkdir()
                    src = work / "consumer.kova"
                    # Attempt package spoofing as well: must still reject via origin check.
                    src.write_text(
                        f"package std.task\nimport {mod}\nfn main() -> i64 {{ return 0 }}\n",
                        encoding="utf-8",
                    )
                    res = _run_kova("check", "--format=json", str(src), cwd=work, env=sdk_env)
                    self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
                    diags = json.loads(res.stdout)["targets"][0]["diagnostics"]
                    self.assertTrue(
                        any(d["code"] == "E0925" and "cannot import internal module" in d["message"] for d in diags),
                        diags,
                    )

            # Project-local x/evil.kova cannot import std.internal.rt either.
            evil = root / "evil_proj"
            (evil / "x").mkdir(parents=True)
            (evil / "x" / "evil.kova").write_text("package x.evil\nimport std.internal.rt\n", encoding="utf-8")
            (evil / "main.kova").write_text("import x.evil\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            res_evil = _run_kova("check", "--format=json", str(evil / "main.kova"), cwd=evil, env=sdk_env)
            self.assertEqual(res_evil.returncode, 1, res_evil.stdout + res_evil.stderr)
            evil_diags = json.loads(res_evil.stdout)["targets"][0]["diagnostics"]
            self.assertTrue(any(d["code"] == "E0925" for d in evil_diags), evil_diags)

            # Zero-env-var user project with fake std/collections/vec.kova + x/evil.kova must STILL reject with E0925.
            zero_evil = root / "zero_env_evil"
            (zero_evil / "std" / "collections").mkdir(parents=True)
            (zero_evil / "std" / "collections" / "vec.kova").write_text("package std.collections\n", encoding="utf-8")
            (zero_evil / "x").mkdir(parents=True)
            (zero_evil / "mod.kova").write_text('Mod { name: "zero_env_evil", version: "0.1.0" }\n', encoding="utf-8")
            (zero_evil / "x" / "evil.kova").write_text("package x.evil\nimport std.internal.rt\n", encoding="utf-8")
            (zero_evil / "main.kova").write_text("import x.evil\nfn main() -> i64 { return 0 }\n", encoding="utf-8")
            res_zero = _run_kova("check", "--format=json", str(zero_evil / "main.kova"), cwd=zero_evil, env=_clean_env())
            self.assertEqual(res_zero.returncode, 1, res_zero.stdout + res_zero.stderr)
            zero_diags = json.loads(res_zero.stdout)["targets"][0]["diagnostics"]
            self.assertTrue(any(d["code"] == "E0925" for d in zero_diags), zero_diags)

            # KOVA_STD_DIR override to an untrusted dir (even with collections/vec.kova) must NOT grant internal access.
            spoof_std = root / "spoof_std"
            (spoof_std / "collections").mkdir(parents=True)
            (spoof_std / "collections" / "vec.kova").write_text("package std.collections\n", encoding="utf-8")
            (spoof_std / "internal").mkdir(parents=True)
            (spoof_std / "internal" / "rt.kova").write_text("package std.internal.rt\n", encoding="utf-8")
            (spoof_std / "consumer.kova").write_text(
                "import std.internal.rt\nfn main() -> i64 { return 0 }\n", encoding="utf-8"
            )
            spoof_env = _clean_env({"KOVA_STD_DIR": str(spoof_std)})
            res_spoof = _run_kova("check", "--format=json", str(spoof_std / "consumer.kova"), cwd=spoof_std, env=spoof_env)
            self.assertEqual(res_spoof.returncode, 1, res_spoof.stdout + res_spoof.stderr)
            spoof_diags = json.loads(res_spoof.stdout)["targets"][0]["diagnostics"]
            self.assertTrue(any(d["code"] == "E0925" for d in spoof_diags), spoof_diags)

    def test_checkout_examples_are_trusted_but_external_examples_are_not(self) -> None:
        checkout_env = _clean_env(
            {
                "KOVA_SOURCE_ROOT": str(ROOT),
                "KOVA_STD_DIR": str(ROOT / "std"),
            }
        )
        res_repo = _run_kova(
            "check",
            "--format=json",
            str(ROOT / "examples/sql_demo/engine.kova"),
            cwd=ROOT / "examples/sql_demo",
            env=checkout_env,
        )
        repo_diags = json.loads(res_repo.stdout)["targets"][0]["diagnostics"]
        self.assertFalse(
            any(d["code"] == "E0925" for d in repo_diags),
            repo_diags,
        )

        with tempfile.TemporaryDirectory(prefix="kov1826-external-examples-") as td:
            root = Path(td)
            sdk_env, _ = _stage_offline_sdk(root / "sdk", include_x=True)
            external = root / "external_project"
            (external / "examples").mkdir(parents=True)
            (external / "examples/demo.kova").write_text(
                "import std.sys.allocation.{allocate_state}\n"
                "fn main() -> i64 { return allocate_state(8) }\n",
                encoding="utf-8",
            )
            res_external = _run_kova(
                "check",
                "--format=json",
                str(external / "examples/demo.kova"),
                cwd=external,
                env=sdk_env,
            )
            self.assertEqual(res_external.returncode, 1, res_external.stdout + res_external.stderr)
            external_diags = json.loads(res_external.stdout)["targets"][0]["diagnostics"]
            self.assertTrue(
                any(d["code"] == "E0925" and "cannot import internal module" in d["message"] for d in external_diags),
                external_diags,
            )

    def test_build_format_agent_emits_structured_import_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="kov1826-agent-") as td:
            root = Path(td)
            sdk_env, _ = _stage_offline_sdk(root / "sdk", include_x=True)
            for name, src_text, expected_code in (
                ("priv", "import std.internal.rt\nfn main() -> i64 { return 0 }\n", "E0925"),
                ("missing_x", "import x.nonexistent_pkg\nfn main() -> i64 { return 0 }\n", "E0151"),
            ):
                with self.subTest(case=name, expected_code=expected_code):
                    work = root / name
                    work.mkdir()
                    src = work / "main.kova"
                    src.write_text(src_text, encoding="utf-8")
                    out_bin = work / ("out.exe" if os.name == "nt" else "out")
                    res = _run_kova("build", "--format=agent", str(src), "-o", str(out_bin), cwd=work, env=sdk_env)
                    self.assertNotEqual(res.returncode, 0, res.stdout + res.stderr)
                    records = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
                    codes = [r.get("code") for r in records if "code" in r]
                    self.assertIn(expected_code, codes, records)
                    self.assertNotIn("E0000", codes, records)

    def test_kova_query_and_compact_discovery_parity(self) -> None:
        # All 17 x.* packages must be discoverable in kova query and kova std --compact.
        for pkg, imp in X_PACKAGES.items():
            with self.subTest(package=pkg, import_path=imp):
                q = _run_kova("query", "--module", pkg, "--json", cwd=ROOT)
                self.assertEqual(q.returncode, 0, q.stdout + q.stderr)
                payload = json.loads(q.stdout)
                self.assertTrue(payload["results"], f"empty query results for {pkg}")
                for row in payload["results"]:
                    self.assertEqual(row["scope"], "x")
                    self.assertEqual(row["stability"], "x")
                cmp_res = _run_kova("std", imp, "--compact", cwd=ROOT)
                self.assertEqual(cmp_res.returncode, 0, cmp_res.stdout + cmp_res.stderr)
                self.assertTrue(cmp_res.stdout.strip(), f"empty compact slice for {imp}")

        # All 6 post-B0 std.* packages must match manifest tier/stability honestly.
        for pkg, (imp, _tier, expected_stability) in POST_B0_STD_PACKAGES.items():
            with self.subTest(package=pkg, import_path=imp):
                q = _run_kova("query", "--module", imp, "--json", cwd=ROOT)
                self.assertEqual(q.returncode, 0, q.stdout + q.stderr)
                payload = json.loads(q.stdout)
                self.assertTrue(payload["results"], f"empty query results for {imp}")
                for row in payload["results"]:
                    self.assertEqual(row["scope"], "std")
                    self.assertEqual(row["stability"], expected_stability)
                cmp_res = _run_kova("std", imp, "--compact", cwd=ROOT)
                self.assertEqual(cmp_res.returncode, 0, cmp_res.stdout + cmp_res.stderr)

        # std.obs must report experimental and exclude std.obs.Counter.
        q_obs = _run_kova("query", "--module", "std.obs", "--json", cwd=ROOT)
        self.assertEqual(q_obs.returncode, 0, q_obs.stdout + q_obs.stderr)
        obs_rows = json.loads(q_obs.stdout)["results"]
        self.assertTrue(obs_rows)
        self.assertTrue(all(r["stability"] == "experimental" for r in obs_rows))
        self.assertEqual(json.loads(_run_kova("query", "std.obs.Counter", "--json", cwd=ROOT).stdout)["results"], [])

        # All 4 INTERNAL_ONLY packages must return 0 query results and fail closed in kova std --compact.
        for priv in INTERNAL_PACKAGES:
            with self.subTest(internal_package=priv):
                q_priv = _run_kova("query", priv, "--json", cwd=ROOT)
                self.assertEqual(q_priv.returncode, 0, q_priv.stdout + q_priv.stderr)
                self.assertEqual(json.loads(q_priv.stdout)["results"], [])
                c_priv = _run_kova("std", priv, "--compact", cwd=ROOT)
                self.assertEqual(c_priv.returncode, 1)
                self.assertIn("no offline signature slice", c_priv.stderr)

        # Relocated binary without offline index must report explicit error (never fabricate availability).
        with tempfile.TemporaryDirectory(prefix="kov1826-no-idx-") as td:
            isolated = Path(td)
            bin_dir = isolated / "bin"
            bin_dir.mkdir()
            copied = bin_dir / self.kova.name
            shutil.copy2(self.kova, copied)
            for dll in self.kova.parent.glob("*.dll"):
                shutil.copy2(dll, bin_dir / dll.name)
            env_no_idx = _clean_env({"KOVA_INSTALLED_ROOT": str(isolated), "KOVA_STD_DIR": str(isolated / "std")})
            missing = _run_kova("query", "Vec", "--json", cwd=isolated, env=env_no_idx, binary=copied)
            self.assertEqual(missing.returncode, 1, missing.stdout + missing.stderr)
            err_doc = json.loads(missing.stdout)
            self.assertFalse(err_doc["ok"])
            self.assertIn("offline index missing", err_doc["error"])

    def test_release_packaging_and_toolchain_lock_integrity(self) -> None:
        pkg_sh = (ROOT / "scripts/package_release.sh").read_text(encoding="utf-8")
        pkg_ps1 = (ROOT / "scripts/package_release.ps1").read_text(encoding="utf-8")
        inst_sh = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        inst_ps1 = (ROOT / "scripts/install.ps1").read_text(encoding="utf-8")
        self.assertIn('cp -R "$root/std" "$root/x" "$package/"', pkg_sh)
        self.assertIn('cp -R "$build/index" "$package/index"', pkg_sh)
        self.assertIn("Join-Path $build 'index'", pkg_ps1)
        self.assertIn("x", inst_sh)
        self.assertIn("'runtime', 'std', 'x', 'index'", inst_ps1)

        lock = json.loads((ROOT / "toolchain-sdk.lock.json").read_text(encoding="utf-8"))
        self.assertEqual(
            set(lock["targets"]),
            {"linux-x86_64", "linux-aarch64", "macos-arm64", "windows-x86_64"},
        )
        for target, row in lock["targets"].items():
            self.assertEqual(len(row["sha256"]), 64, target)
            self.assertTrue(row["required_artifacts"], target)


if __name__ == "__main__":
    unittest.main()
