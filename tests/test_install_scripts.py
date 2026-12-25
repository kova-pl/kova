import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tarfile
import tempfile
import unittest
import zipfile


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
STABLE = "v1.2.3"
PREVIEW = "v1.2.3-preview.42"
NIGHTLY_STAMPS = (
    "v1.2.3-nightly.20261209", "v1.2.3-nightly.202612091435", "v1.2.3-nightly.202402292359",
    "v1.2.3-nightly.19000101", "v1.2.3-nightly.190001010000",
    "v1.2.3-nightly.20991231", "v1.2.3-nightly.209912312359",
)
SHARED_CORE_MODULES = (
    "runtime/obs/event_ring.kova",
    "runtime/obs/events.kova",
    "runtime/obs/incident_sink.kova",
    "runtime/obs/ledger.kova",
    "runtime/obs/log_anchor.kova",
    "runtime/obs/log_export.kova",
)
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")
ENV_KEYS = ("VERSION", "PREFIX", "ASSET_DIR", "REPO")


def write_release(directory, tag, target, *, omit_runtime=False, omit_shared_core=False,
                  extra_files=None, compiler_mode=0o755):
    directory.mkdir(parents=True, exist_ok=True)
    windows = target == "windows-x86_64"
    name = f"kova-{tag}-{target}"
    archive = directory / f"{name}.{('zip' if windows else 'tar.gz')}"
    compiler = "bin/kova.exe" if windows else "bin/kova"
    companion = "bin/kova-obsd.exe" if windows else "bin/kova-obsd"
    files = {
        compiler: b"windows test executable" if windows else b"#!/bin/sh\necho 'kova fixture'\n",
        companion: b"windows companion executable" if windows else b"#!/bin/sh\necho 'kova-obsd fixture'\n",
        "lib/libkova_rt.a": b"new runtime",
        "include/keel/runtime.h": b"new header",
        "std/core.kova": b"new standard library",
        "x/module.kova": b"new package",
    }
    files.update({
        module: f"package {module.removesuffix('.kova').replace('/', '.')}\n".encode()
        for module in SHARED_CORE_MODULES
    })
    if omit_runtime:
        del files["lib/libkova_rt.a"]
    if omit_shared_core:
        files = {name: contents for name, contents in files.items()
                 if not name.startswith("runtime/obs/")}
    if extra_files:
        files.update(extra_files)
    if windows:
        with zipfile.ZipFile(archive, "w") as package:
            for filename, contents in files.items():
                package.writestr(f"{name}/{filename}", contents)
    else:
        with tarfile.open(archive, "w:gz") as package:
            for filename, contents in files.items():
                member = tarfile.TarInfo(f"{name}/{filename}")
                if filename == compiler:
                    member.mode = compiler_mode
                elif filename.startswith("bin/"):
                    member.mode = 0o755
                else:
                    member.mode = 0o644
                member.size = len(contents)
                package.addfile(member, io.BytesIO(contents))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    channel = "preview" if "-preview." in tag else "nightly" if "-nightly." in tag else "stable"
    (directory / "manifest.json").write_text(
        json.dumps({
            "schema_version": 1,
            "channel": channel,
            "version": tag,
            "source_commit": "1" * 40,
            "published_at": "2026-01-01T00:00:00Z",
            "artifacts": {target: {"filename": archive.name, "sha256": digest}},
        }),
        encoding="utf-8",
    )
    (directory / "SHA256SUMS.txt").write_bytes(f"{digest}  {archive.name}\n".encode("ascii"))
    return archive


class InstallerCases:
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.assets = self.root / "offline assets"
        self.prefix = self.root / "install prefix"
        self.env = os.environ.copy()
        for namespace in ("KOVA", "KEEL"):
            for key in ENV_KEYS:
                self.env.pop(f"{namespace}_{key}", None)
        self.set_defaults("KOVA")

    def set_defaults(self, namespace, *, tag=STABLE, prefix=None):
        self.env.update({
            f"{namespace}_VERSION": tag,
            f"{namespace}_PREFIX": str(prefix or self.prefix),
            f"{namespace}_ASSET_DIR": str(self.assets),
        })

    def invoke(self, *args, error=None):
        result = subprocess.run(
            [*self.command, *map(str, args)], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", timeout=60,
        )
        if error is None:
            self.assertEqual(result.returncode, 0, result.stdout)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error.lower(), result.stdout.lower())
        return result.stdout

    def seed_install(self):
        for name in (self.compiler, self.companion, "bin/other-tool", "lib/libkova_rt.a",
                     "lib/other.a", "include/keel/other.h", "std/stale.kova", "x/stale.kova"):
            path = self.prefix / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"existing")
        return self.snapshot()

    def snapshot(self):
        return {
            path.relative_to(self.prefix).as_posix(): path.read_bytes()
            for path in self.prefix.rglob("*") if path.is_file()
        }

    def assert_installed(self):
        self.assertTrue((self.prefix / self.compiler).is_file())
        self.assertTrue((self.prefix / self.companion).is_file())
        self.assertFalse((self.prefix / "bin" / "kova-stage1").exists())
        self.assertFalse(list((self.prefix / "bin").glob("keel-obsd*")))
        self.assertEqual((self.prefix / "lib/libkova_rt.a").read_bytes(), b"new runtime")
        self.assertTrue((self.prefix / "include/keel/runtime.h").is_file())
        self.assertTrue((self.prefix / "runtime/obs/ledger.kova").is_file())
        self.assertTrue((self.prefix / "std/core.kova").is_file())
        self.assertTrue((self.prefix / "x/module.kova").is_file())
        self.assertFalse((self.prefix / ".kova-install.lock").exists())

    def assert_preserved(self, snapshot):
        self.assertEqual(self.snapshot(), snapshot)
        self.assertFalse((self.prefix / ".kova-install.lock").exists())

    def test_legacy_keel_env_vars_are_ignored_on_upgrade(self):
        self.seed_install()
        self.set_defaults("KEEL", tag="invalid", prefix=self.root / "legacy prefix")
        self.env["KEEL_ASSET_DIR"] = str(self.root / "missing")
        write_release(self.assets, STABLE, self.target)
        self.invoke()
        self.assert_installed()
        for name in ("bin/other-tool", "lib/other.a", "include/keel/other.h"):
            self.assertEqual((self.prefix / name).read_bytes(), b"existing")
        for name in ("std/stale.kova", "x/stale.kova"):
            self.assertFalse((self.prefix / name).exists())
        self.assertFalse((self.root / "legacy prefix").exists())

    def test_crlf_checksums_and_no_keel_fallback(self):
        self.set_defaults("KEEL", tag=STABLE[1:], prefix=self.root / "legacy prefix")
        for key in ENV_KEYS:
            self.env.pop(f"KOVA_{key}", None)
        # Without KOVA_ASSET_DIR, KEEL_ASSET_DIR must NOT be used as a fallback;
        # the installer tries remote fetch (which our stub blocks).
        expected_err = "requires windows x64" if (self.target == "windows-x86_64" and os.name != "nt") else "network request"
        self.invoke(error=expected_err)
        self.assertFalse((self.root / "legacy prefix").exists())

        self.set_defaults("KOVA", tag=STABLE[1:])
        write_release(self.assets, STABLE, self.target)
        checksums = self.assets / "SHA256SUMS.txt"
        checksums.write_bytes(checksums.read_bytes().replace(b"\n", b"\r\n"))
        self.invoke()
        self.assert_installed()

    def test_archive_with_legacy_keel_obsd_is_rejected(self):
        suffix = ".exe" if self.target == "windows-x86_64" else ""
        legacy_bin = f"bin/keel-obsd{suffix}"
        write_release(self.assets, STABLE, self.target, extra_files={legacy_bin: b"legacy"})
        original = self.seed_install()
        self.invoke(error="legacy compatibility binary")
        self.assert_preserved(original)

    def test_explicit_preview_tag_overrides_environment(self):
        write_release(self.assets, PREVIEW, self.target)
        self.env.update(KOVA_VERSION="rolling", KOVA_ASSET_DIR=str(self.root / "missing"),
                        KOVA_PREFIX=str(self.root / "wrong prefix"))
        self.invoke(*self.flags(PREVIEW))
        self.assert_installed()

    def test_nightly_tags_with_legacy_and_minute_stamps(self):
        for tag in NIGHTLY_STAMPS:
            with self.subTest(tag=tag), tempfile.TemporaryDirectory() as tmp:
                prefix = Path(tmp) / "nightly prefix"
                write_release(self.assets, tag, self.target)
                self.env.update(KOVA_VERSION=tag, KOVA_PREFIX=str(prefix))
                self.invoke()
                for name in (self.compiler, self.companion, "lib/libkova_rt.a"):
                    self.assertTrue((prefix / name).is_file(), name)

    def test_invalid_nightly_stamps_are_rejected(self):
        for stamp in ("202602301200", "202612092400", "202612091260",
                      "210001012359", "189912312359"):
            for tag in (f"v1.2.3-nightly.{stamp}", f"nightly-{stamp}"):
                with self.subTest(tag=tag):
                    self.env["KOVA_VERSION"] = tag
                    self.invoke(error="invalid version")
                    self.assertFalse(self.prefix.exists())

    def test_nightly_aliases_resolve_manifest_version(self):
        aliases = [("nightly", NIGHTLY_STAMPS[1])]
        aliases.extend((f"nightly-{tag.rsplit('.', 1)[1]}", tag) for tag in NIGHTLY_STAMPS)
        for alias, version in aliases:
            with self.subTest(alias=alias):
                archive = write_release(self.assets / alias, version, self.target)
                output = self.invoke(*self.flags(alias))
                self.assertIn(f"Reading {archive.name} for {version}", output)
                self.assert_installed()

    def test_nightly_aliases_reject_invalid_manifest_versions(self):
        for alias, version, error in (
            ("nightly", PREVIEW, "invalid nightly version"),
            ("nightly", "v1.2.3-nightly.210001012359", "invalid nightly version"),
            ("nightly", "v1.2.3-nightly.202302292359", "nightly date stamp"),
            ("nightly-20261209", NIGHTLY_STAMPS[1], "expected nightly version matching"),
        ):
            with self.subTest(alias=alias, version=version):
                write_release(self.assets / alias, version, self.target)
                self.invoke(*self.flags(alias), error=error)
                self.assertFalse(self.prefix.exists())

    def test_rolling_resolves_preview(self):
        write_release(self.assets / PREVIEW, PREVIEW, self.target)
        index = self.assets / "preview/index.json"
        index.parent.mkdir()
        index.write_text(json.dumps({
            "schema_version": 1, "latest": PREVIEW, "versions": [PREVIEW, "v1.2.1-preview.9"],
        }), encoding="utf-8")
        self.set_defaults("KOVA", tag="rolling")
        self.invoke()
        self.assert_installed()

        original = self.snapshot()
        index.write_text(json.dumps({
            "schema_version": 1, "latest": PREVIEW, "versions": [PREVIEW, "v1.2.2-preview.100"],
        }), encoding="utf-8")
        self.invoke(error="build numbers must decrease")
        self.assert_preserved(original)

    def test_invalid_version(self):
        self.env["KOVA_VERSION"] = "v1.2.3-preview.0"
        self.invoke(error="invalid version")
        self.assertFalse(self.prefix.exists())

    def test_selected_artifact_metadata_must_agree(self):
        archive = write_release(self.assets, STABLE, self.target)
        original = self.seed_install()
        (self.assets / "SHA256SUMS.txt").write_bytes(f"{'0' * 64}  {archive.name}\n".encode("ascii"))
        self.invoke(error="disagree")
        self.assert_preserved(original)

    def test_manifest_must_match_requested_channel(self):
        write_release(self.assets, STABLE, self.target)
        manifest_path = self.assets / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["channel"] = "preview"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.invoke(error="stable release")
        self.assertFalse(self.prefix.exists())

    def test_duplicate_checksum_record(self):
        write_release(self.assets, STABLE, self.target)
        checksums = self.assets / "SHA256SUMS.txt"
        checksums.write_bytes(checksums.read_bytes() * 2)
        self.invoke(error="SHA256SUMS.txt")
        self.assertFalse(self.prefix.exists())

    def test_corrupt_archive_preserves_install(self):
        archive = write_release(self.assets, STABLE, self.target)
        archive.write_bytes(archive.read_bytes() + b"changed after publication")
        original = self.seed_install()
        self.invoke(error="SHA-256 mismatch")
        self.assert_preserved(original)

    def test_required_files_checked_before_upgrade(self):
        write_release(self.assets, STABLE, self.target, omit_runtime=True)
        original = self.seed_install()
        self.invoke(error="libkova_rt.a")
        self.assert_preserved(original)

    def test_archive_missing_shared_core_obs_sources_is_rejected(self):
        write_release(self.assets, STABLE, self.target, omit_shared_core=True)
        original = self.seed_install()
        self.invoke(error="runtime/obs")
        self.assert_preserved(original)

    def test_upgrade_preserves_files_added_after_staging(self):
        write_release(self.assets, STABLE, self.target)
        self.seed_install()
        self.env["INSTALL_TEST_ADD_SHARED"] = "1"
        self.invoke()
        self.assert_installed()
        for name in ("bin/late-tool", "include/keel/late.h"):
            self.assertEqual((self.prefix / name).read_text(encoding="utf-8").strip(), "added during install")

    def test_upgrade_rejects_directory_in_place_of_compiler(self):
        write_release(self.assets, STABLE, self.target)
        self.seed_install()
        collision = self.prefix / self.compiler
        collision.unlink()
        collision.mkdir()
        (collision / "keep.txt").write_bytes(b"user file")
        original = self.snapshot()
        self.invoke(error="expected a file")
        self.assert_preserved(original)

    def test_upgrade_rejects_file_in_place_of_nested_directory(self):
        write_release(self.assets, STABLE, self.target)
        self.seed_install()
        collision = self.prefix / "include/keel"
        shutil.rmtree(collision)
        collision.write_bytes(b"user file")
        original = self.snapshot()
        self.env["INSTALL_TEST_ADD_SHARED"] = "1"
        self.invoke(error="expected a directory")
        self.assert_preserved(original)

    def test_failed_swap_rolls_back_and_can_retry(self):
        write_release(self.assets, STABLE, self.target)
        original = self.seed_install()
        self.env["INSTALL_TEST_FAIL_SWAP"] = "1"
        self.invoke(error="simulated swap failure")
        self.assert_preserved(original)
        del self.env["INSTALL_TEST_FAIL_SWAP"]
        self.invoke()
        self.assert_installed()

    def test_failed_fresh_install_preserves_files_added_to_new_directory(self):
        write_release(self.assets, STABLE, self.target)
        self.env.update(INSTALL_TEST_ADD_SHARED="1", INSTALL_TEST_FAIL_SWAP="1")
        self.invoke(error="simulated swap failure")
        self.assert_preserved({"bin/late-tool": b"added during install\n"})
        self.assertFalse((self.prefix / "include").exists())
        self.assertFalse((self.prefix / "lib").exists())

    def test_backup_cleanup_failure_releases_lock_and_allows_upgrade(self):
        write_release(self.assets, STABLE, self.target)
        self.seed_install()
        self.env["INSTALL_TEST_FAIL_CLEANUP"] = "1"
        output = self.invoke()
        self.assertIn("could not remove installation staging or backups", output.lower())
        self.assertNotIn("lock was held during backup cleanup", output.lower())
        self.assert_installed()
        backups = list(self.prefix.glob(".kova-install.*/**/stale.kova"))
        self.assertTrue(backups)
        del self.env["INSTALL_TEST_FAIL_CLEANUP"]
        self.invoke()
        self.assert_installed()
        self.assertTrue(all(backup.is_file() for backup in backups))

    def test_existing_install_lock_keeps_recovery_files(self):
        write_release(self.assets, STABLE, self.target)
        self.seed_install()
        lock = self.prefix / ".kova-install.lock"
        lock.mkdir()
        (lock / "backup").write_bytes(b"another installation's backup")
        original = self.snapshot()
        self.invoke(error=".kova-install.lock")
        self.assertEqual(self.snapshot(), original)


@unittest.skipUnless(os.name == "posix", "POSIX shell and tar required")
class ShellInstallerTests(InstallerCases, unittest.TestCase):
    compiler = "bin/kova"
    companion = "bin/kova-obsd"
    command = ("sh", SCRIPTS / "install.sh")

    def setUp(self):
        super().setUp()
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.env["PATH"] = str(self.tools) + os.pathsep + self.env["PATH"]
        self.target = {
            ("Darwin", "arm64"): "macos-arm64",
            ("Linux", "x86_64"): "linux-x86_64",
            ("Linux", "aarch64"): "linux-aarch64",
            ("Linux", "arm64"): "linux-aarch64",
        }.get((platform.system(), platform.machine()))
        if not self.target:
            self.use_platform("Linux", "aarch64")
            self.target = "linux-aarch64"
        for name in ("curl", "wget"):
            self.stub(name, 'echo "unexpected network request" >&2\nexit 99\n')
        self.stub("mv", f"""
case "${{INSTALL_TEST_ADD_SHARED:-}}:${{2:-}}" in
    1:"$KOVA_PREFIX/bin"|1:*/.kova-install.*/new/bin/kova)
        echo 'added during install' > "$KOVA_PREFIX/bin/late-tool"
        if [ -d "$KOVA_PREFIX/include/keel" ]; then
            echo 'added during install' > "$KOVA_PREFIX/include/keel/late.h"
        fi
        ;;
esac
case "${{INSTALL_TEST_FAIL_SWAP:-}}:${{2:-}}" in
    1:*/.kova-install.*/new/std) echo 'simulated swap failure' >&2; exit 1 ;;
esac
exec "{shutil.which('mv')}" "$@"
""")
        self.stub("rm", f"""
target=${{3:-}}
case "${{INSTALL_TEST_FAIL_CLEANUP:-}}:${{target%/*}}:${{target##*/}}" in
    1:"$KOVA_PREFIX":.kova-install.*)
        if [ -d "$KOVA_PREFIX/.kova-install.lock" ]; then
            echo 'lock was held during backup cleanup' >&2
        fi
        echo 'simulated backup cleanup failure' >&2
        exit 1
        ;;
esac
exec "{shutil.which('rm')}" "$@"
""")

    def stub(self, name, contents):
        script = self.tools / name
        script.write_text("#!/bin/sh\n" + contents, encoding="utf-8")
        script.chmod(0o755)

    def use_platform(self, kernel, machine):
        self.stub("uname", f'case "$1" in -s) echo {kernel} ;; -m) echo {machine} ;; esac\n')

    def flags(self, tag):
        return ("--version", tag, "--asset-dir", self.assets, "--prefix", self.prefix)

    def test_non_executable_compiler_mode_is_rejected(self):
        write_release(self.assets, STABLE, self.target, compiler_mode=0o644)
        self.invoke(error="executable bin/kova")
        self.assertFalse(self.prefix.exists())

    def test_signal_during_lock_acquisition_releases_lock_and_allows_retry(self):
        write_release(self.assets, STABLE, self.target)
        original = self.seed_install()
        self.stub("mkdir", f"""
"{shutil.which('mkdir')}" "$@" || exit $?
if [ "${{INSTALL_TEST_INTERRUPT_LOCK:-}}" = 1 ] && [ "${{2:-}}" = "$KOVA_PREFIX/.kova-install.lock" ]; then
    echo 'simulated lock acquisition interrupt' >&2
    kill -s TERM "$PPID" "$$"
fi
""")
        self.env["INSTALL_TEST_INTERRUPT_LOCK"] = "1"
        self.invoke(error="simulated lock acquisition interrupt")
        self.assert_preserved(original)
        self.assertFalse(list(self.prefix.glob(".kova-install.*")))
        del self.env["INSTALL_TEST_INTERRUPT_LOCK"]
        self.invoke()
        self.assert_installed()

    def test_posix_platform_archive_selection(self):
        for kernel, machine, target in (
            ("Darwin", "arm64", "macos-arm64"),
            ("Linux", "x86_64", "linux-x86_64"),
            ("Linux", "amd64", "linux-x86_64"),
            ("Linux", "aarch64", "linux-aarch64"),
            ("Linux", "arm64", "linux-aarch64"),
        ):
            with self.subTest(kernel=kernel, machine=machine):
                self.use_platform(kernel, machine)
                archive = write_release(self.assets, STABLE, target)
                self.assertIn(archive.name, self.invoke())
                compiler = self.prefix / self.compiler
                self.assertEqual(subprocess.check_output([compiler], text=True).strip(), "kova fixture")
                companion = self.prefix / self.companion
                self.assertEqual(subprocess.check_output([companion], text=True).strip(), "kova-obsd fixture")

    def test_unsupported_platform(self):
        self.use_platform("Darwin", "x86_64")
        self.invoke(error="unsupported platform")
        self.assertFalse(self.prefix.exists())

    def test_remote_repo_defaults_to_kova_pl_kova_without_keel_fallback(self):
        write_release(self.assets, STABLE, self.target)
        self.env.pop("KOVA_ASSET_DIR")
        self.env.update(INSTALL_TEST_ASSETS=str(self.assets), KEEL_REPO="legacy/ignored")
        self.stub("curl", """
while [ "$1" != -o ]; do shift; done
output=$2
url=$4
filename=${url##*/}
if [ "$url" != "https://github.com/$INSTALL_TEST_REPO/releases/download/v1.2.3/$filename" ]; then
    echo "unexpected URL $url" >&2
    exit 1
fi
exec cp "$INSTALL_TEST_ASSETS/$filename" "$output"
""")
        self.env.update(KOVA_REPO="preferred/dist", INSTALL_TEST_REPO="preferred/dist")
        self.invoke()
        self.assert_installed()
        self.env.update(KOVA_REPO="", INSTALL_TEST_REPO="kova-pl/kova")
        self.invoke()
        self.assert_installed()


@unittest.skipUnless(POWERSHELL, "PowerShell required")
class PowerShellInstallerTests(InstallerCases, unittest.TestCase):
    compiler = "bin/kova.exe"
    companion = "bin/kova-obsd.exe"
    target = "windows-x86_64"

    def setUp(self):
        super().setUp()
        wrapper = self.root / "run-installer.ps1"
        wrapper.write_text(r"""
param([string]$Version, [string]$Prefix, [string]$AssetDir)
$ErrorActionPreference = 'Stop'
if (Get-Variable PSStyle -ErrorAction SilentlyContinue) { $PSStyle.OutputRendering = 'PlainText' }
function Invoke-WebRequest { throw 'Unexpected network request.' }
function Move-Item([string]$LiteralPath, [string]$Destination) {
    if ($env:INSTALL_TEST_ADD_SHARED -and (
        $LiteralPath -eq (Join-Path $env:KOVA_PREFIX 'bin') -or
        $LiteralPath -match '[\\/]\.kova-install\.[^\\/]+[\\/]new[\\/]bin[\\/]kova\.exe$')) {
        [IO.File]::WriteAllText((Join-Path $env:KOVA_PREFIX 'bin/late-tool'), "added during install`n")
        if (Test-Path -LiteralPath (Join-Path $env:KOVA_PREFIX 'include/keel')) {
            [IO.File]::WriteAllText((Join-Path $env:KOVA_PREFIX 'include/keel/late.h'), "added during install`n")
        }
    }
    if ($env:INSTALL_TEST_FAIL_SWAP -and $LiteralPath -match '[\\/]\.kova-install\.[^\\/]+[\\/]new[\\/]std$') {
        throw 'simulated swap failure'
    }
    Microsoft.PowerShell.Management\Move-Item -LiteralPath $LiteralPath -Destination $Destination
}
function Remove-Item([string]$LiteralPath, [switch]$Recurse, [switch]$Force) {
    if ($env:INSTALL_TEST_FAIL_CLEANUP -and (Split-Path -LiteralPath $LiteralPath) -eq $env:KOVA_PREFIX -and
        [IO.Path]::GetFileName($LiteralPath) -like '.kova-install.*') {
        if (Test-Path -LiteralPath (Join-Path $env:KOVA_PREFIX '.kova-install.lock')) {
            Write-Host 'lock was held during backup cleanup'
        }
        throw 'simulated backup cleanup failure'
    }
    Microsoft.PowerShell.Management\Remove-Item @PSBoundParameters
}
& $env:INSTALL_TEST_SCRIPT @PSBoundParameters
""", encoding="utf-8")
        self.env["INSTALL_TEST_SCRIPT"] = str(SCRIPTS / "install.ps1")
        self.command = (POWERSHELL, "-NoProfile", "-NonInteractive", "-File", wrapper)

    def flags(self, tag):
        return ("-Version", tag, "-AssetDir", self.assets, "-Prefix", self.prefix)


if __name__ == "__main__":
    unittest.main()
