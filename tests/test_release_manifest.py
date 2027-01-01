"""Offline contracts for Kova single-track release planning, packaging and publication."""
import gzip, hashlib, io, json, os, re, shutil, subprocess, sys, tarfile, tempfile, unittest, zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/release.yml"
NIGHTLY_WORKFLOW = ROOT / ".github/workflows/_nightly-build.yml"
NIGHTLY_YEAR_BOUNDARY_STAMPS = ("19000101", "190001010000", "20991231", "209912312359")
VERSION = "v0.4.4"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
REPOSITORY = "kova-pl/kova"
EPOCH = "1790000000"
TARGETS = {
    "linux-aarch64": ("tar.gz", "aarch64-unknown-linux-musl"),
    "linux-x86_64": ("tar.gz", "x86_64-unknown-linux-musl"),
    "macos-arm64": ("tar.gz", "aarch64-apple-darwin"),
    "windows-x86_64": ("zip", "x86_64-pc-windows-msvc"),
}
RUNTIME_OBS_MODULES = (
    "runtime/obs/event_ring.kova",
    "runtime/obs/events.kova",
    "runtime/obs/incident_sink.kova",
    "runtime/obs/ledger.kova",
    "runtime/obs/log_anchor.kova",
    "runtime/obs/log_export.kova",
)


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def archive_name(version, target):
    return f"kova-{version}-{target}.{TARGETS[target][0]}"


def write_archive(directory, version, target, *, missing=(), extra=None, non_executable=()):
    extension, _ = TARGETS[target]
    path = Path(directory) / archive_name(version, target)
    root = path.name[: -len(f".{extension}")]
    suffix = ".exe" if extension == "zip" else ""
    compiler = b"#!/bin/sh\necho kova\n"
    companion = b"#!/bin/sh\necho kova-obsd\n"
    files = {
        f"{root}/bin/kova{suffix}": compiler,
        f"{root}/bin/kova-obsd{suffix}": companion,
        f"{root}/lib/libkova_rt.a": b"runtime",
        f"{root}/lib/libkova_crypto_rt.a": b"crypto",
        f"{root}/std/sync/sync.kova": b"package std.sync\n",
        f"{root}/include/kova/runtime_sdk.h": b"#pragma once\n",
        f"{root}/README.md": b"Kova\n",
        f"{root}/LICENSE": b"license\n",
    }
    files.update({
        f"{root}/{module}": f"package rt.{module.removeprefix('runtime/').removesuffix('.kova').replace('/', '.')}\n".encode()
        for module in RUNTIME_OBS_MODULES
    })
    files.update({name.format(root=root): payload for name, payload in (extra or {}).items()})
    for name in missing:
        files.pop(name.format(root=root), None)
    blocked = {name.format(root=root) for name in non_executable}
    if extension == "zip":
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as package:
            for name, payload in files.items():
                package.writestr(name, payload)
    else:
        with tarfile.open(path, "w:gz") as package:
            for name, payload in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(payload)
                if name.startswith(f"{root}/bin/"):
                    member.mode = 0o644 if name in blocked else 0o755
                else:
                    member.mode = 0o644
                package.addfile(member, io.BytesIO(payload))
    return path


def refresh_checksums(directory):
    directory = Path(directory)
    paths = sorted(path for path in directory.iterdir()
                   if path.name.endswith((".tar.gz", ".zip")))
    records = {path.name: digest(path.read_bytes()) for path in paths}
    (directory / "SHA256SUMS.txt").write_text(
        "".join(f"{records[name]}  {name}\n" for name in sorted(records)), encoding="ascii")
    return records


def append_tar_trailing_data(directory, target, payload=b"trailing data"):
    path = Path(directory) / archive_name(VERSION, target)
    raw = gzip.decompress(path.read_bytes())
    path.write_bytes(gzip.compress(raw + payload, mtime=0))
    refresh_checksums(directory)


def make_bundle(directory, version=VERSION, **options):
    directory = Path(directory)
    for target in TARGETS:
        write_archive(directory, version, target, **options)
    return refresh_checksums(directory)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kova-manifest-")
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def reset(self, version=VERSION, **options):
        for path in self.directory.iterdir():
            if path.is_file() or path.is_symlink():
                path.unlink()
        return make_bundle(self.directory, version, **options)

    def publish(self, *, version=VERSION, release_tag=f"release/{VERSION}",
                channel="stable", mode="--check"):
        environment = os.environ.copy()
        environment.pop("BASH_ENV", None)
        for name in ("KOVA_RELEASE_TAG", "RELEASE_TAG",
                     "KOVA_SOURCE_ROOT", "SOURCE_DATE_EPOCH"):
            environment.pop(name, None)
        environment["SOURCE_DATE_EPOCH"] = EPOCH
        if release_tag is not None:
            environment["RELEASE_TAG"] = release_tag
        return subprocess.run(
            [str(ROOT / "scripts/publish_dist.sh"), mode, REPOSITORY,
             channel, version, COMMIT, str(self.directory)],
            capture_output=True, text=True, env=environment,
        )

    def test_four_target_manifest_matches_sorted_checksums(self):
        records = make_bundle(self.directory)
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.directory / "manifest.json").read_text())
        self.assertEqual(
            {key: manifest[key] for key in ("schema_version", "version",
             "release_tag", "source_commit", "published_at", "repository", "channel")},
            {"schema_version": 1, "version": VERSION, "release_tag": f"release/{VERSION}",
             "source_commit": COMMIT, "published_at": "2026-09-21T14:13:20Z",
             "repository": REPOSITORY, "channel": "stable"},
        )
        for target, (extension, _) in TARGETS.items():
            filename = f"kova-{VERSION}-{target}.{extension}"
            artifact = manifest["artifacts"][target]
            self.assertEqual(artifact["filename"], filename)
            self.assertEqual(artifact["target"], target)
            self.assertEqual(artifact["sha256"], records[filename])
            self.assertEqual(artifact["size"], (self.directory / filename).stat().st_size)
            self.assertEqual(artifact["url"], f"https://github.com/{REPOSITORY}/releases/"
                             f"download/release/{VERSION}/{filename}")

    def test_sdk_archive_size_limits_by_format(self):
        for target, limit in (("linux-aarch64", 65), ("windows-x86_64", 80)):
            with self.subTest(target=target):
                self.reset()
                path = self.directory / archive_name(VERSION, target)
                # ZIP permits a prefix and gzip permits trailing zero padding.
                # Use sparse files to reach the exact limits without large fixtures.
                size = limit * 1024 * 1024
                if path.suffix == ".zip":
                    payload = path.read_bytes()
                    with path.open("wb") as archive:
                        archive.seek(size - len(payload))
                        archive.write(payload)
                else:
                    with path.open("r+b") as archive:
                        archive.truncate(size)
                refresh_checksums(self.directory)
                result = self.publish()
                self.assertEqual(result.returncode, 0, result.stderr)
                with path.open("ab") as archive:
                    archive.write(b"\0")
                refresh_checksums(self.directory)
                result = self.publish()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"archive exceeds {limit} MiB: {path.name}", result.stderr)

    def test_tag_forms_preview_rc_and_apple_double_sidecars(self):
        self.reset()
        result = self.publish(release_tag=VERSION)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.directory / "manifest.json").read_text())["release_tag"], VERSION)
        result = self.publish(version=f"release/{VERSION}", release_tag=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.directory / "manifest.json").read_text())["release_tag"],
                         f"release/{VERSION}")
        preview = "v0.4.4-preview.2"
        self.reset(preview)
        result = self.publish(version=preview, release_tag=None, channel="preview")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.directory / "manifest.json").read_text())["release_tag"], preview)
        self.reset()
        write_archive(self.directory, VERSION, "macos-arm64", extra={
            f"._kova-{VERSION}-macos-arm64": b"metadata",
            f"kova-{VERSION}-macos-arm64/lib/._libkova_rt.a": b"metadata",
        })
        refresh_checksums(self.directory)
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        rc = "v0.4.4-rc.1"
        records = self.reset(rc)
        result = self.publish(version=rc, release_tag=rc)
        self.assertEqual(result.returncode, 2)
        result = self.publish(version=rc, release_tag=rc, mode="--check-legacy")
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.directory / "manifest.json").read_text())
        self.assertEqual(manifest["artifacts"]["linux-aarch64"]["filename"],
                         archive_name(rc, "linux-aarch64"))
        self.assertEqual(manifest["artifacts"]["linux-aarch64"]["sha256"],
                         records[archive_name(rc, "linux-aarch64")])

    def test_nightly_manifest_accepts_semver_dated_and_rolling_tags(self):
        for stamp in ("20261205", "202612091435", *NIGHTLY_YEAR_BOUNDARY_STAMPS):
            nightly = f"v0.0.0-nightly.{stamp}"
            self.reset(nightly)
            for release_tag in (nightly, f"nightly-{stamp}", "nightly"):
                with self.subTest(nightly=nightly, release_tag=release_tag):
                    result = self.publish(version=nightly, release_tag=release_tag,
                                          channel="nightly")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    manifest = json.loads((self.directory / "manifest.json").read_text())
                    self.assertEqual(manifest["channel"], "nightly")
                    self.assertEqual(manifest["version"], nightly)
                    self.assertEqual(manifest["release_tag"], release_tag)
                    self.assertEqual(
                        manifest["artifacts"]["linux-x86_64"]["url"],
                        f"https://github.com/{REPOSITORY}/releases/download/{release_tag}/"
                        f"kova-{nightly}-linux-x86_64.tar.gz",
                    )
        nightly = "v0.4.4-nightly.20261205"
        self.reset(nightly)
        other_date = "nightly-20261206"
        result = self.publish(version=nightly, release_tag=other_date,
                              channel="nightly")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match version", result.stderr)
        for stamp in (
            "20261340", "202602301200", "202612092400", "202612091260",
        ):
            with self.subTest(stamp=stamp):
                result = self.publish(version=f"v0.4.4-nightly.{stamp}",
                                      release_tag=f"nightly-{stamp}", channel="nightly")
                self.assertEqual(result.returncode, 2)
                self.assertIn("nightly", result.stderr)
        result = self.publish(version="v0.4.4-nightly.202612091435",
                              release_tag="nightly-20261209", channel="nightly")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match version", result.stderr)
        result = self.publish(version="v0.4.4-nightly.20261209",
                              release_tag="nightly-202612091435", channel="nightly")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match version", result.stderr)

    def test_nightly_versions_reject_years_outside_1900_through_2099(self):
        for stamp in ("210001012359", "189912312359"):
            with self.subTest(stamp=stamp):
                result = self.publish(version=f"v0.4.4-nightly.{stamp}",
                                      release_tag=f"nightly-{stamp}", channel="nightly")
                self.assertEqual(result.returncode, 2)
                self.assertIn("year must be between 1900 and 2099", result.stderr)
                self.assertEqual(list(self.directory.iterdir()), [])

    def test_dev_nightly_manifests_use_branch_tags(self):
        stamp = "202612091435"
        version = f"v0.4.7-nightly.{stamp}"
        rolling = "nightly-dev-0.4.7"
        dated = f"{rolling}-{stamp}"
        self.reset(version)
        destination = self.directory / "nightly-manifests"
        destination.mkdir()
        environment = dict(os.environ, NIGHTLY_DATE_STAMP=stamp,
                           NIGHTLY_MANIFEST_DIR=str(destination), SOURCE_DATE_EPOCH=EPOCH,
                           NIGHTLY_ROLLING_TAG=rolling, NIGHTLY_DATED_TAG=dated)
        for name in ("KOVA_RELEASE_TAG", "KEEL_RELEASE_TAG", "RELEASE_TAG",
                     "KEEL_SOURCE_ROOT", "MANIFEST_DIST_DIR"):
            environment.pop(name, None)
        result = subprocess.run([str(ROOT / "scripts/publish_dist.sh"), "--nightly-manifests",
                                 REPOSITORY, "nightly", version, COMMIT, str(self.directory)],
                                capture_output=True, text=True, env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.name for p in destination.iterdir()}, {version, dated, rolling})
        for tag in (version, dated, rolling):
            manifest = json.loads((destination / tag / "manifest.json").read_text())
            self.assertEqual(manifest["release_tag"], tag)

    def test_nightly_manifests_share_assets_across_three_tags(self):
        for stamp in ("20261205", "202612091435", "202402292359", *NIGHTLY_YEAR_BOUNDARY_STAMPS):
            nightly = f"v0.4.4-nightly.{stamp}"
            with self.subTest(stamp=stamp):
                self.reset(nightly)
                destination = self.directory / "nightly-manifests"
                destination.mkdir()
                environment = dict(os.environ, NIGHTLY_DATE_STAMP=stamp,
                                   NIGHTLY_MANIFEST_DIR=str(destination),
                                   SOURCE_DATE_EPOCH=EPOCH)
                for name in ("KOVA_RELEASE_TAG", "KEEL_RELEASE_TAG", "RELEASE_TAG",
                             "KEEL_SOURCE_ROOT", "MANIFEST_DIST_DIR"):
                    environment.pop(name, None)
                result = subprocess.run(
                    [str(ROOT / "scripts/publish_dist.sh"), "--nightly-manifests",
                     REPOSITORY, "nightly", nightly, COMMIT, str(self.directory)],
                    capture_output=True, text=True, env=environment,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                for tag in (nightly, f"nightly-{stamp}", "nightly"):
                    manifest_path = destination / tag / "manifest.json"
                    self.assertTrue(manifest_path.is_file(), tag)
                    manifest = json.loads(manifest_path.read_text())
                    self.assertEqual(manifest["release_tag"], tag)
                    self.assertEqual(manifest["channel"], "nightly")
                    self.assertEqual(manifest["artifacts"]["windows-x86_64"]["url"],
                                     f"https://github.com/{REPOSITORY}/releases/download/{tag}/"
                                     f"kova-{nightly}-windows-x86_64.zip")
                    self.assertFalse(list(manifest_path.parent.glob("*.tar.gz")))
                    self.assertFalse(list(manifest_path.parent.glob("*.zip")))
                self.assertEqual(sorted(path.name for path in destination.iterdir()),
                                 sorted((nightly, f"nightly-{stamp}", "nightly")))
                shutil.rmtree(destination)

        for stamp in ("202602301200", "202612092400", "20261209", "210001012359", "189912312359"):
            nightly = "v0.4.4-nightly.202612091435"
            self.reset(nightly)
            destination = self.directory / "nightly-manifests"
            destination.mkdir()
            environment = dict(os.environ, NIGHTLY_DATE_STAMP=stamp,
                               NIGHTLY_MANIFEST_DIR=str(destination),
                               SOURCE_DATE_EPOCH=EPOCH)
            for name in ("KOVA_RELEASE_TAG", "KEEL_RELEASE_TAG", "RELEASE_TAG",
                         "KEEL_SOURCE_ROOT", "MANIFEST_DIST_DIR"):
                environment.pop(name, None)
            result = subprocess.run(
                [str(ROOT / "scripts/publish_dist.sh"), "--nightly-manifests",
                 REPOSITORY, "nightly", nightly, COMMIT, str(self.directory)],
                capture_output=True, text=True, env=environment,
            )
            with self.subTest(nightly_stamp=stamp):
                self.assertEqual(result.returncode, 2)
                self.assertTrue("NIGHTLY_DATE_STAMP" in result.stderr
                                or "date stamp" in result.stderr, result.stderr)
            shutil.rmtree(destination)

    def test_optional_split_debug_sidecars_preserve_four_target_manifest(self):
        self.reset()
        debug_root = f"kova-{VERSION}-linux-x86_64-debug"
        debug_tar = self.directory / f"{debug_root}.tar.gz"
        with tarfile.open(debug_tar, "w:gz") as pkg:
            payload = b"ELF-DEBUG-SYMBOLS"
            info = tarfile.TarInfo(f"{debug_root}/bin/kova.debug")
            info.size = len(payload)
            info.mode = 0o644
            pkg.addfile(info, io.BytesIO(payload))
        win_debug_root = f"kova-{VERSION}-windows-x86_64-debug"
        win_debug_zip = self.directory / f"{win_debug_root}.zip"
        with zipfile.ZipFile(win_debug_zip, "w", compression=zipfile.ZIP_DEFLATED) as pkg:
            pkg.writestr(f"{win_debug_root}/bin/kova.pdb", b"PDB-SYMBOLS")
        records = refresh_checksums(self.directory)
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.directory / "manifest.json").read_text())
        self.assertEqual(sorted(manifest["artifacts"].keys()), sorted(TARGETS.keys()))
        self.assertIn(debug_tar.name, records)
        self.assertIn(win_debug_zip.name, records)

    def test_linux_sdk_archive_allows_only_named_crypto_licenses(self):
        make_bundle(self.directory)
        target = "linux-aarch64"
        licenses = {
            "{root}/share/licenses/AWS-LC.txt": b"AWS-LC license",
            "{root}/share/licenses/OpenSSL-LICENSE.txt": b"OpenSSL license",
            "{root}/share/licenses/OpenSSL.txt": b"OpenSSL license",
        }
        write_archive(self.directory, VERSION, target, extra=licenses)
        refresh_checksums(self.directory)
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)

        licenses["{root}/share/licenses/rogue.bin"] = b"forbidden"
        write_archive(self.directory, VERSION, target, extra=licenses)
        refresh_checksums(self.directory)
        result = self.publish()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "forbidden non-whitelist member: "
            f"'kova-{VERSION}-{target}/share/licenses/rogue.bin'", result.stderr,
        )

    def test_archives_missing_shared_core_obs_sources_are_rejected(self):
        for missing in (
            tuple("{root}/" + module for module in RUNTIME_OBS_MODULES),
            ("{root}/runtime/obs/ledger.kova",),
        ):
            with self.subTest(missing=missing):
                self.reset(missing=missing)
                result = self.publish()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("missing required files", result.stderr)
                self.assertFalse((self.directory / "manifest.json").exists())

    def test_forbidden_non_whitelist_members_rejected_in_sdk_archives(self):
        for bad_member in (
            "{root}/lib/libLLVM.dylib",
            "{root}/lib/libzstd.so.1",
            "{root}/bin/vcruntime140.dll",
            "{root}/bin/kova.pdb",
            "{root}/lib/libkova_llvm_bridge.a",
            "{root}/lib/runtime.bc",
            "{root}/bootstrap/boot_from_bc.c",
        ):
            with self.subTest(member=bad_member):
                self.reset(extra={bad_member: b"forbidden"})
                result = self.publish()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("forbidden non-whitelist member", result.stderr)

    def test_runtime_and_index_sdk_members_allow_only_documented_extensions(self):
        allowed = {
            "{root}/runtime/std/runtime.kova": b"package runtime.std\n",
            "{root}/runtime/abi/runtime.def": b"runtime\n",
            "{root}/runtime/web/loader.mjs": b"export {}\n",
            "{root}/index/std.json": b"{}\n",
            "{root}/index/std.index": b"index\n",
            "{root}/index/std.txt": b"index\n",
            "{root}/index/std.kova": b"package index.std\n",
        }
        self.reset(extra=allowed)
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_runtime_and_index_sdk_members_reject_undocumented_extensions(self):
        for bad_member in (
            "{root}/runtime/native/rt_core.c",
            "{root}/runtime/extra.bin",
            "{root}/index/extra.bin",
        ):
            with self.subTest(member=bad_member):
                self.reset(extra={bad_member: b"forbidden"})
                result = self.publish()
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("forbidden non-whitelist member", result.stderr)

    def test_invalid_bundles_and_legacy_binaries_never_write_a_manifest(self):
        def rejected(error, *, options=None, mutate=None, **publish):
            self.reset(**(options or {}))
            if mutate:
                mutate()
            result = self.publish(**publish)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(error, result.stderr)
            self.assertFalse((self.directory / "manifest.json").exists())

        rejected("does not identify version", release_tag="release/v0.4.5")
        rejected("SHA-256 mismatch", mutate=lambda: (
            self.directory / "SHA256SUMS.txt").write_bytes(
                b"0" * 64 + (self.directory / "SHA256SUMS.txt").read_bytes()[64:]))
        rejected("artifact asset set mismatch", mutate=lambda:
                 (self.directory / archive_name(VERSION, "linux-aarch64")).unlink())
        rejected("missing required files", options={"missing": ("{root}/LICENSE",)})
        rejected("libkova_crypto_rt.a", options={"missing": ("{root}/lib/libkova_crypto_rt.a",)})
        rejected("outside", options={"extra": {"kova": b"duplicate root executable"}})
        rejected("legacy or disallowed binary in bin/", options={"extra": {"{root}/bin/kova-copy": b"legacy"}})
        rejected("legacy or disallowed binary in bin/", options={"extra": {"{root}/bin/keel-obsd": b"legacy"}})
        rejected("legacy or disallowed binary in bin/", options={"extra": {"{root}/bin/kova-stage1": b"legacy"}})
        rejected("lacks execute bits", options={"non_executable": ("{root}/bin/kova",)})
        rejected("lacks execute bits", options={"non_executable": ("{root}/bin/kova-obsd",)})
        rejected("error:", mutate=lambda: (
            self.directory / archive_name(VERSION, "linux-x86_64")).write_bytes(b"broken")
            or refresh_checksums(self.directory))
        rejected("checksum asset set mismatch", mutate=lambda: (
            (self.directory / "kova-v9.9.9-linux-x86_64.tar.gz").touch(),
            refresh_checksums(self.directory)))
        rejected("non-zero data follows tar end-of-archive marker", mutate=lambda:
                 append_tar_trailing_data(self.directory, "linux-aarch64"))


class LayoutTests(unittest.TestCase):
    def test_packagers_emit_only_single_track_kova_sdk_layout(self):
        self.assertFalse((ROOT / "scripts/publish_compiler_aliases.py").exists())
        shell = (ROOT / "scripts/package_release.sh").read_text()
        powershell = (ROOT / "scripts/package_release.ps1").read_text()
        for source in (shell, powershell):
            for token in ("KOVA_DIST_DIR", "kova-v", "LICENSE", "stage1"):
                self.assertIn(token, source)
            for forbidden in ("keel-v", "legacy-kova", "kova-stage1", "kovar-obsd"):
                self.assertNotIn(forbidden, source)
        for token in ("bin/kova", "bin/kova-obsd", "sort -k2,2", "sha256sum --check --strict"):
            self.assertIn(token, shell)
        for token in ("bin/kova.exe", "bin/kova-obsd.exe", ".kova-package.lock",
                      "[StringComparer]::Ordinal", "Final archive checksum mismatch"):
            self.assertIn(token, powershell)

    def test_windows_packager_archive_budget_and_size_report(self):
        script = ROOT / "scripts/package_release.ps1"
        source = script.read_text()
        for token in ("else { 80.0 }", "$maxMib -le 0", "$maxMib -gt 80",
                      "$archiveMib -gt $maxMib", "[SDK Size Report]",
                      "Sort-Object Length -Descending", "Select-Object -First 10"):
            self.assertIn(token, source)
        if shutil.which("pwsh"):
            result = subprocess.run(
                ["pwsh", "-NoProfile", "-Command",
                 "[scriptblock]::Create((Get-Content -LiteralPath ./scripts/package_release.ps1 -Raw)) | Out-Null"],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_workflows_enforce_concurrency_cancellation_and_publish_boundaries(self):
        for wf_name in ("ci.yml", "release-smoke.yml", "release.yml"):
            wf_text = (ROOT / ".github/workflows" / wf_name).read_text()
            self.assertIn("concurrency:", wf_text, wf_name)
            self.assertIn("cancel-in-progress:", wf_text, wf_name)
        text = WORKFLOW.read_text()
        jobs_text = text.split("\njobs:", 1)[1]
        self.assertEqual(set(re.findall(r"(?m)^  ([A-Za-z0-9_-]+):$", jobs_text)),
                         {"plan", "linux", "macos-arm64", "windows-x64", "verify-bundle", "publish-source-release"})
        self.assertIn("tags: ['v*', 'release/v*']", text)
        self.assertIn("cancel-in-progress: ${{ github.ref_type != 'tag' }}", text)
        for job in ("linux", "macos-arm64", "windows-x64"):
            self.assertIn(f"  {job}:\n    needs: plan", text)
        self.assertEqual(text.count("ref: ${{ needs.plan.outputs.source-commit }}"), 5)
        for token in ("target: linux-x86_64", "target: linux-aarch64", "RELEASE_TARGET: macos-arm64",
                      "RELEASE_TARGET: windows-x86_64", "needs: [plan, linux, macos-arm64, windows-x64]",
                      "needs: [plan, verify-bundle]",
                      "group: kova-publish-${{ needs.plan.outputs.canonical-tag }}",
                      "name: Publish the Kova release bundle",
                      "SOURCE_TOKEN: ${{ github.token }}"):
            self.assertIn(token, text)
        self.assertNotIn("keel-bundle-", text)
        self.assertNotIn("legacy-release", text)
        self.assertNotIn("--clobber", text)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("node"), "bash and node are required")
    def test_packager_strips_elf_emits_split_debug_sidecar_and_enforces_65mib_budget(self):
        if os.name == "nt":
            self.skipTest("POSIX packager test")
        cc = shutil.which("clang-22") or shutil.which("clang") or shutil.which("gcc")
        if not cc:
            self.skipTest("C compiler required for ELF split-debuginfo test")
        with tempfile.TemporaryDirectory(prefix="kova-s5-pkg-") as tmp:
            root = Path(tmp)
            for d in ("runtime/obs", "std/sync", "x", "runtime/abi/include/kova", "editors/vscode", "scripts"):
                (root / d).mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / "scripts/package_release.sh", root / "scripts/package_release.sh")
            (root / "LICENSE").write_text("MIT\n", encoding="utf-8")
            (root / "README.md").write_text("Kova\n", encoding="utf-8")
            (root / "std/sync/sync.kova").write_text("package std.sync\n", encoding="utf-8")
            (root / "runtime/obs/ledger.kova").write_text("package rt.obs.ledger\n", encoding="utf-8")
            (root / "runtime/atomic.kova").write_text("package rt.atomic\n", encoding="utf-8")
            (root / "runtime/abi/include/kova/runtime_sdk.h").write_text("#pragma once\n", encoding="utf-8")
            (root / "editors/vscode/test_lsp_stdio.mjs").write_text("process.exit(0);\n", encoding="utf-8")
            build = root / "build"
            (build / "index").mkdir(parents=True)
            c_src = root / "fake_kova.c"
            c_src.write_text(
                '#include <stdio.h>\n'
                '#include <stdlib.h>\n'
                '#include <string.h>\n'
                '#include <sys/stat.h>\n'
                'int kova_debug_marker_fn(int x) { return x + 42; }\n'
                'int main(int argc, char **argv) {\n'
                '  if (argc > 1 && strcmp(argv[1], "--version") == 0) {\n'
                '    puts("kova 0.4.4 (stage1 self-hosted)");\n'
                '    return 0;\n'
                '  }\n'
                '  if (argc > 2 && strcmp(argv[1], "init") == 0) {\n'
                '    char buf[512];\n'
                '    mkdir(argv[2], 0755);\n'
                '    snprintf(buf, sizeof(buf), "%s/src", argv[2]);\n'
                '    mkdir(buf, 0755);\n'
                '    return 0;\n'
                '  }\n'
                '  if (argc > 1 && strcmp(argv[1], "check") == 0) {\n'
                '    char exe[1024];\n'
                '    realpath(argv[0], exe);\n'
                '    char *slash = strrchr(exe, \'/\'); if (slash) *slash = 0;\n'
                '    slash = strrchr(exe, \'/\'); if (slash) *slash = 0;\n'
                r'    printf("{\"schema_version\":1,\"diagnostics\":[],\"files\":['
                r'{\"path\":\"%s/std/sync/sync.kova\"},'
                r'{\"path\":\"%s/runtime/obs/ledger.kova\"},'
                r'{\"path\":\"%s/runtime/atomic.kova\"}]}\n", exe, exe, exe);' + "\n"
                '    return 0;\n'
                '  }\n'
                '  return kova_debug_marker_fn(0) - 42;\n'
                '}\n',
                encoding="utf-8",
            )
            subprocess.run([cc, "-g", "-O1", str(c_src), "-o", str(build / "kova")], check=True)
            unstripped_size = (build / "kova").stat().st_size
            for rt in ("libkova_rt.a", "libkova_crypto_rt.a"):
                (build / rt).write_bytes(b"!<arch>\n")

            dist = root / "dist"
            env_base = {k: v for k, v in os.environ.items() if k != "BASH_ENV"}
            env_base.update({"KOVA_DIST_DIR": str(dist), "KOVA_SKIP_SYSROOT_STUBS": "1"})

            # 1) Hard size budget failure check
            res_over = subprocess.run(
                ["bash", str(root / "scripts/package_release.sh"), str(build), "0.4.4"],
                env={**env_base, "KOVA_MAX_ARCHIVE_MIB": "0.0001"},
                capture_output=True, text=True,
            )
            self.assertNotEqual(res_over.returncode, 0)
            self.assertIn("exceeds hard budget", res_over.stderr)

            # 2) Successful Split Debuginfo packaging + Top-10 Size Report
            res_ok = subprocess.run(
                ["bash", str(root / "scripts/package_release.sh"), str(build), "0.4.4"],
                env=env_base, capture_output=True, text=True,
            )
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
            self.assertIn("[SDK Size Report]", res_ok.stdout)
            main_tars = [p for p in dist.glob("kova-v0.4.4-*.tar.gz") if not p.name.endswith("-debug.tar.gz")]
            debug_tars = list(dist.glob("kova-v0.4.4-*-debug.tar.gz"))
            self.assertEqual(len(main_tars), 1)
            with tarfile.open(main_tars[0], "r:gz") as archive:
                package = main_tars[0].name.removesuffix(".tar.gz")
                for member in ("runtime/obs/ledger.kova", "runtime/atomic.kova", "index"):
                    self.assertIn(f"{package}/{member}", archive.getnames())
            if os.uname().sysname == "Linux":
                self.assertEqual(len(debug_tars), 1)
                sums = (dist / "SHA256SUMS.txt").read_text(encoding="utf-8")
                self.assertIn(main_tars[0].name, sums)
                self.assertIn(debug_tars[0].name, sums)
                unpack = root / "inspect"
                unpack.mkdir()
                with tarfile.open(main_tars[0], "r:gz") as tf:
                    tf.extractall(unpack)
                with tarfile.open(debug_tars[0], "r:gz") as tf:
                    tf.extractall(unpack)
                stripped_kova = next(unpack.glob("kova-v0.4.4-*/bin/kova"))
                debug_kova = next(unpack.glob("kova-v0.4.4-*-debug/bin/kova.debug"))
                self.assertLess(stripped_kova.stat().st_size, unstripped_size)
                self.assertGreater(debug_kova.stat().st_size, 0)
                if shutil.which("readelf"):
                    sections = subprocess.check_output(["readelf", "-S", str(stripped_kova)], text=True)
                    self.assertIn(".gnu_debuglink", sections)
                    self.assertNotIn(".debug_info", sections)
                    dbg_sections = subprocess.check_output(["readelf", "-S", str(debug_kova)], text=True)
                    self.assertIn(".debug_info", dbg_sections)

    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_plan_accepts_tags_and_rejects_dispatch_commit_mismatch(self):
        script = extract_step("Resolve the release version and source commit")
        head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()

        def resolve(event="push", ref=f"refs/tags/{VERSION}", ref_type="tag",
                    ref_name=VERSION, requested="", sha=head):
            with tempfile.NamedTemporaryFile(delete=False) as output:
                output_path = output.name
            self.addCleanup(Path(output_path).unlink, missing_ok=True)
            environment = dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF=ref, GITHUB_REF_TYPE=ref_type,
                GITHUB_REF_NAME=ref_name, GITHUB_SHA=sha, GITHUB_RUN_NUMBER="7", GITHUB_OUTPUT=output_path,
                REQUESTED_VERSION=requested, PREVIEW_BASE_VERSION="v0.4.0")
            environment.pop("BASH_ENV", None)
            result = subprocess.run(["bash", "-c", script], cwd=ROOT, env=environment,
                                    capture_output=True, text=True)
            values = {}
            for line in Path(output_path).read_text().splitlines():
                key, value = line.split("=", 1)
                values[key] = value
            return result, values

        result, values = resolve()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({key: values[key] for key in ("version", "canonical-tag", "release-tag", "source-commit")},
                         {"version": VERSION, "canonical-tag": VERSION, "release-tag": VERSION, "source-commit": head})
        result, values = resolve(ref=f"refs/tags/release/{VERSION}", ref_name=f"release/{VERSION}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values["release-tag"], f"release/{VERSION}")
        result, values = resolve(event="workflow_dispatch", ref="refs/heads/main",
                                 ref_type="branch", ref_name="main",
                                 requested=f"release/{VERSION}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values["canonical-tag"], VERSION)
        result, _ = resolve(event="workflow_dispatch", ref="refs/heads/main",
                            ref_type="branch", ref_name="main", requested=VERSION,
                            sha="f" * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must match the commit", result.stdout + result.stderr)


def extract_step(name, workflow=WORKFLOW):
    lines = workflow.read_text().splitlines()
    start = lines.index(f"      - name: {name}")
    run = next(index for index in range(start + 1, len(lines))
               if lines[index] == "        run: |")
    block = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < 10:
            break
        block.append(line[10:])
    return "\n".join(block) + "\n"


NIGHTLY_SHA256SUM = shutil.which("gsha256sum")
if sys.platform != "darwin" and not NIGHTLY_SHA256SUM:
    NIGHTLY_SHA256SUM = shutil.which("sha256sum")


@unittest.skipUnless(NIGHTLY_SHA256SUM and shutil.which("bash") and shutil.which("jq"),
                     "bash, jq and GNU sha256sum are required")
class NightlyPublicationTests(unittest.TestCase):
    stamp = "202612091435"
    version = f"v0.0.0-nightly.{stamp}"
    dated = f"nightly-{stamp}"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kova-nightly-publish-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        bundle = self.root / "release"
        metadata = self.root / "nightly-metadata"
        bundle.mkdir()
        metadata.mkdir()
        make_bundle(bundle, self.version)
        self.env = dict(os.environ, PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}",
                        GH_REPO=REPOSITORY, GH_TOKEN="dist-token", SOURCE_COMMIT=COMMIT,
                        RELEASE_VERSION=self.version, SEMVER_TAG=self.version, DATED_TAG=self.dated, ROLLING_TAG="nightly",
                        RUNNER_TEMP=str(self.root), SOURCE_DATE_EPOCH=EPOCH,
                        NIGHTLY_DATE_STAMP=self.stamp, NIGHTLY_MANIFEST_DIR=str(metadata))
        self.env.pop("BASH_ENV", None)
        subprocess.run([str(ROOT / "scripts/publish_dist.sh"), "--nightly-manifests",
                        REPOSITORY, "nightly", self.version, COMMIT, str(bundle)],
                       check=True, capture_output=True, env=self.env)
        (self.root / "sha256sum").symlink_to(NIGHTLY_SHA256SUM)
        fake = self.root / "gh"
        fake.write_text(r'''#!/bin/sh
set -eu
case "$1" in
    api)
        case "$2" in
            --paginate)
                printf '%s' "${EXISTING_RELEASES_JSON:-[[]]}"
                exit 0 ;;
            "repos/$GH_REPO/git/matching-refs/tags/"*)
                tag=${2#"repos/$GH_REPO/git/matching-refs/tags/"}
                if [ "$tag" = "$REF_TAG" ]; then
                    case "$REF_MODE" in
                        error) exit 1 ;;
                        annotated) printf '[{"ref":"refs/tags/%s","object":{"type":"tag","sha":"%s"}}]' "$tag" "$SOURCE_COMMIT" ;;
                        *) printf '[{"ref":"refs/tags/%s","object":{"type":"commit","sha":"%s"}}]' "$tag" "$REF_MODE" ;;
                    esac
                else
                    printf '[]'
                fi
                exit 0 ;;
            "repos/$GH_REPO/git/tags/"*)
                printf '{"type":"commit","sha":"%s"}' "$ANNOTATED_COMMIT"
                exit 0 ;;
        esac
        [ "$2" = --include ] && [ "$3" = --silent ]
        prefix="repos/$GH_REPO/releases/tags/"
        tag=${4#"$prefix"}
        [ "$tag" != "$4" ]
        echo "lookup $tag" >> "$RUNNER_TEMP/gh-calls"
        case "$tag" in
            "$SEMVER_TAG") status=$SEMVER_LOOKUP ;;
            "$DATED_TAG") status=$DATED_LOOKUP ;;
            "$ROLLING_TAG") status=$ROLLING_LOOKUP ;;
            *) exit 2 ;;
        esac
        if [ "$status" = network ]; then
            echo 'gh: network failure while looking up HTTP 404 fixture' >&2
            exit 1
        fi
        printf 'HTTP/2.0 %s fixture\r\n\r\n' "$status"
        [ "$status" = 200 ]
        ;;
    release)
        echo "$2 $3" >> "$RUNNER_TEMP/gh-calls"
        [ "$2" != create ] || [ "$3" != "$FAIL_CREATE" ] || {
            echo "simulated create failure for $3" >&2
            exit 1
        }
        ;;
    *) exit 2 ;;
esac
''', encoding="utf-8")
        fake.chmod(0o755)

    def publish(self, *, semver="404", dated="404", rolling="200", fail_create="",
                ref_tag="", ref_mode="", annotated_commit=COMMIT, bootstrap_checkpoint=False,
                existing_releases_json="[[]]"):
        calls = self.root / "gh-calls"
        calls.unlink(missing_ok=True)
        script = extract_step("Publish the dated, semver, and rolling nightly releases", NIGHTLY_WORKFLOW)
        env = dict(self.env, SEMVER_LOOKUP=semver, DATED_LOOKUP=dated,
                   ROLLING_LOOKUP=rolling, FAIL_CREATE=fail_create, REF_TAG=ref_tag,
                   REF_MODE=ref_mode, ANNOTATED_COMMIT=annotated_commit,
                   EXISTING_RELEASES_JSON=existing_releases_json,
                   BOOTSTRAP_CHECKPOINT="true" if bootstrap_checkpoint else "false")
        if bootstrap_checkpoint:
            env["ROLLING_TAG"] = ""
            env["DATED_TAG"] = ""
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                                cwd=self.root, env=env, capture_output=True, text=True)
        return result, calls.read_text().splitlines() if calls.exists() else []

    def test_immutable_lookups_require_explicit_404_before_any_writes(self):
        for status in ("200", "401", "403", "429", "500", "network"):
            for selector, tag in (("semver", self.version), ("dated", self.dated)):
                with self.subTest(status=status, tag=tag):
                    result, calls = self.publish(**{selector: status})
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    message = (f"Release {REPOSITORY}@{tag} already exists" if status == "200"
                               else f"Could not check release {REPOSITORY}@{tag}")
                    self.assertIn(message, result.stdout)
                    expected = [f"lookup {self.version}"]
                    if selector == "dated":
                        expected.append(f"lookup {self.dated}")
                    self.assertEqual(calls, expected)

    def test_existing_git_tags_must_resolve_to_built_commit(self):
        for tag in (self.version, self.dated):
            for mode, annotated_commit, succeeds in ((COMMIT, COMMIT, True),
                                                       ("b" * 40, COMMIT, False),
                                                       ("annotated", COMMIT, True),
                                                       ("annotated", "b" * 40, False),
                                                       ("error", COMMIT, False)):
                with self.subTest(tag=tag, mode=mode, commit=annotated_commit):
                    result, calls = self.publish(ref_tag=tag, ref_mode=mode,
                                                 annotated_commit=annotated_commit)
                    self.assertEqual(result.returncode == 0, succeeds, result.stdout + result.stderr)
                    if not succeeds:
                        self.assertFalse(any(call.startswith("create ") for call in calls))
                        self.assertIn("Git tag", result.stdout)

    def test_rolling_release_is_replaced_after_both_immutable_creates(self):
        for status in ("200", "404"):
            with self.subTest(rolling_status=status):
                result, calls = self.publish(rolling=status)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                expected = [f"lookup {self.version}", f"lookup {self.dated}",
                            f"create {self.version}", f"create {self.dated}", "lookup nightly"]
                if status == "200":
                    expected.append("delete nightly")
                self.assertEqual(calls, expected + ["create nightly"])

    def test_branch_rolling_release_is_replaced_without_touching_main(self):
        rolling = "nightly-dev-0.4.7"
        (self.root / "nightly-metadata" / "nightly").rename(
            self.root / "nightly-metadata" / rolling)
        self.env["ROLLING_TAG"] = rolling
        result, calls = self.publish()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls[-3:], [f"lookup {rolling}", f"delete {rolling}", f"create {rolling}"])
        self.assertNotIn("delete nightly", calls)

    def test_immutable_create_failure_preserves_rolling_release(self):
        for tag in (self.version, self.dated):
            with self.subTest(tag=tag):
                result, calls = self.publish(fail_create=tag)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"simulated create failure for {tag}", result.stderr)
                expected = [f"lookup {self.version}", f"lookup {self.dated}", f"create {self.version}"]
                if tag == self.dated:
                    expected.append(f"create {self.dated}")
                self.assertEqual(calls, expected)

    def _write_checkpoint_receipt(self, tag=None):
        tag = tag or self.version
        meta_dir = self.root / "nightly-metadata" / tag
        manifest_path = meta_dir / "manifest.json"
        bundle = self.root / "release"
        artifacts = {}
        for line in (bundle / "SHA256SUMS.txt").read_text(encoding="ascii").splitlines():
            digest_hex, name = line.split("  ", 1)
            artifacts[name] = {"sha256": digest_hex, "size": (bundle / name).stat().st_size}
        receipt = {
            "schema_version": 1,
            "kind": "bootstrap-053-checkpoint",
            "branch": "feat/0.5.3-integration",
            "version": self.version,
            "release_tag": tag,
            "source_commit": COMMIT,
            "date_stamp": self.stamp,
            "source_date_epoch": EPOCH,
            "native_abi_version": 1,
            "toolchain_sdk": {"tag": "sdk", "llvm_version": "23.1.6", "targets": {"linux-x86_64": "0" * 64}},
            "toolchain_host_tools": {"tag": "host", "targets": {"linux-x86_64": "1" * 64}},
            "artifacts": artifacts,
            "manifest_sha256": digest(manifest_path.read_bytes()),
        }
        (meta_dir / "checkpoint-receipt.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

    def test_bootstrap_checkpoint_publishes_only_single_immutable_release(self):
        self._write_checkpoint_receipt()
        result, calls = self.publish(bootstrap_checkpoint=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls, [f"lookup {self.version}", f"create {self.version}"])

        # Idempotent retry for exact same (source_commit, date_stamp) succeeds with no writes.
        same = json.dumps([[{"tag_name": self.version, "target_commitish": COMMIT}]])
        result, calls = self.publish(semver="200", bootstrap_checkpoint=True, existing_releases_json=same)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("idempotent retry", result.stdout)
        self.assertEqual(calls, [f"lookup {self.version}"])

        # Different commit for same tag is rejected.
        wrong_sha = json.dumps([[{"tag_name": self.version, "target_commitish": "f" * 40}]])
        result, calls = self.publish(semver="200", bootstrap_checkpoint=True, existing_releases_json=wrong_sha)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("already exists for commit", result.stdout)
        self.assertEqual(calls, [f"lookup {self.version}"])

        # A second checkpoint tag on 20270101 is rejected.
        other_tag = json.dumps([[{"tag_name": "v0.0.0-nightly.202701010100", "target_commitish": COMMIT}]])
        result, calls = self.publish(bootstrap_checkpoint=True, existing_releases_json=other_tag)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Another bootstrap checkpoint release already exists", result.stdout)
        self.assertEqual(calls, [])

        # Missing/tampered checkpoint-receipt.json is rejected.
        (self.root / "nightly-metadata" / self.version / "checkpoint-receipt.json").unlink()
        result, calls = self.publish(bootstrap_checkpoint=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(calls, [])


FAKE_GH = r'''#!/usr/bin/env python3
import hashlib, json, os, sys
from pathlib import Path

root = Path(__file__).resolve().parent
state_path = root / "state.json"
state = json.loads(state_path.read_text())
args = sys.argv[1:]


def check_token(repo):
    expected = "source-token" if repo.lower() == state["source_repo"].lower() else "dist-token"
    if os.environ["GH_TOKEN"] != expected:
        sys.exit("wrong token for " + repo)


def save(action, repo, tag, files=()):
    with (root / "writes").open("a") as stream:
        print(json.dumps([action, repo, tag, [item["name"] for item in files]]), file=stream)
    state_path.write_text(json.dumps(state))


if args[0] == "api":
    endpoint = next(arg for arg in args[1:] if arg.startswith("repos/"))
    _, owner, name, route = endpoint.split("/", 3)
    repo = f"{owner}/{name}"
    check_token(repo)
    if route.startswith("git/matching-refs/tags/"):
        tag = route.split("/tags/", 1)[1]
        ref = state["refs"].get(tag)
        print(json.dumps([{"ref": "refs/tags/" + tag, "object": ref}] if ref else []))
    elif route.startswith("releases?"):
        print(json.dumps([list(state["releases"].get(repo.lower(), {}).values())]))
    elif route.startswith("commits/"):
        ref = route.split("/", 1)[1]
        sha = state["commits"].get(ref)
        if sha is None:
            sys.exit("unknown commit ref: " + ref)
        print(json.dumps({"sha": sha}))
    else:
        sys.exit("unexpected API request: " + endpoint)
elif args[0] == "release":
    action, tag = args[1:3]
    repo_index = args.index("--repo")
    repo = args[repo_index + 1]
    check_token(repo)
    releases = state["releases"].setdefault(repo.lower(), {})
    files = [{"name": Path(path).name, "state": "uploaded",
              "digest": "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()}
             for path in args[3:repo_index]]
    if action == "create":
        if tag in releases:
            sys.exit("duplicate release " + tag)
        if "--verify-tag" in args and not state["refs"].get(tag):
            sys.exit("release tag is missing " + tag)
        target = args[args.index("--target") + 1] if "--target" in args else "main"
        releases[tag] = dict(tag_name=tag, target_commitish=target, draft=False, assets=files)
    elif action == "upload":
        if not releases[tag]["draft"] or ({item["name"] for item in files} &
                                           {item["name"] for item in releases[tag]["assets"]}):
            sys.exit("upload would overwrite a release or asset")
        releases[tag]["assets"].extend(files)
    elif action == "edit" and "--draft=false" in args:
        releases[tag]["draft"] = False
    else:
        sys.exit("unexpected gh command: " + " ".join(args))
    save(action, repo.lower(), tag, files)
else:
    sys.exit("unexpected gh command: " + " ".join(args))
'''


@unittest.skipUnless(all(shutil.which(tool) for tool in ("bash", "jq", "sha256sum")),
                     "bash, jq and sha256sum are required")
class PublicationTests(unittest.TestCase):
    alias = f"release/{VERSION}"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kova-publish-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.script = extract_step("Publish the Kova release bundle")
        self.bundle = self.root / "release"
        self.bundle.mkdir()
        make_bundle(self.bundle)
        self.manifests = {}
        for repo in (REPOSITORY, "example/kova-src"):
            for tag in (VERSION, self.alias):
                environment = dict(os.environ, SOURCE_DATE_EPOCH=EPOCH, RELEASE_TAG=tag)
                environment.pop("BASH_ENV", None)
                subprocess.run([str(ROOT / "scripts/publish_dist.sh"), "--check",
                                repo, "stable", VERSION, COMMIT, str(self.bundle)],
                               check=True, capture_output=True, env=environment)
                self.manifests[repo.lower(), tag] = (self.bundle / "manifest.json").read_bytes()
        (self.root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        fake = self.root / "gh"
        fake.write_text(FAKE_GH)
        fake.chmod(0o755)
        self.state = {
            "source_repo": "example/kova-src", "releases": {}, "commits": {"main": COMMIT},
            "refs": {tag: {"type": "commit", "sha": COMMIT} for tag in (VERSION, self.alias)},
        }

    def asset_digests(self, repo, tag):
        assets = self.state["releases"][repo.lower()][tag]["assets"]
        return {item["name"]: item["digest"] for item in assets}

    def bundle_digests(self, repo, tag):
        files = {path.name: path.read_bytes() for path in self.bundle.iterdir()
                 if path.name != "manifest.json"}
        files["manifest.json"] = self.manifests[repo.lower(), tag]
        return {name: "sha256:" + digest(payload) for name, payload in files.items()}

    def seed_release(self, repo, tag, digests, *, draft, target=COMMIT):
        self.state["releases"].setdefault(repo.lower(), {})[tag] = dict(
            tag_name=tag, draft=draft, target_commitish=target,
            assets=[dict(name=name, digest=sha, state="uploaded") for name, sha in digests.items()])

    def publish(self, *, tag=None, error=None):
        tag = tag or self.alias
        (self.bundle / "manifest.json").write_bytes(self.manifests[REPOSITORY.lower(), tag])
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps(self.state))
        log = self.root / "writes"
        log.unlink(missing_ok=True)
        environment = dict(os.environ, PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}",
                           GH_REPO=REPOSITORY, GITHUB_REPOSITORY=self.state["source_repo"],
                           GH_TOKEN="dist-token", SOURCE_TOKEN="source-token", TAG=tag,
                           CANONICAL_TAG=VERSION, RELEASE_VERSION=VERSION, SOURCE_COMMIT=COMMIT,
                           SOURCE_DATE_EPOCH=EPOCH, RELEASE_CHANNEL="stable", CHECK_MODE="--check")
        environment.pop("BASH_ENV", None)
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", self.script],
                                cwd=self.root, env=environment, capture_output=True, text=True)
        writes = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        self.state = json.loads(state_path.read_text())
        output = result.stdout + result.stderr
        if error is None:
            self.assertEqual(result.returncode, 0, output)
        else:
            self.assertNotEqual(result.returncode, 0, output)
            self.assertIn(error, output)
            self.assertEqual(writes, [])
        return writes

    def test_distinct_repositories_publish_kova_bundles_and_accept_later_alias(self):
        source = self.state["source_repo"]
        for tag in (VERSION, self.alias):
            with self.subTest(tag=tag):
                writes = self.publish(tag=tag)
                self.assertEqual([entry[:3] for entry in writes],
                                 [["create", REPOSITORY, tag], ["create", source, tag]])
                self.assertEqual(self.asset_digests(REPOSITORY, tag), self.bundle_digests(REPOSITORY, tag))
                self.assertEqual(self.asset_digests(source, tag), self.bundle_digests(source, tag))
                self.assertEqual(self.publish(tag=tag), [])

    def test_shared_repository_creates_one_release_per_tag_and_recovers_missing_asset(self):
        self.state["source_repo"] = REPOSITORY.upper()
        writes = self.publish()
        self.assertEqual([entry[:3] for entry in writes],
                         [["create", REPOSITORY, self.alias], ["create", REPOSITORY, VERSION]])
        arm_archive = archive_name(VERSION, "linux-aarch64")
        for tag in (VERSION, self.alias):
            expected = self.bundle_digests(REPOSITORY, tag)
            self.assertEqual(self.asset_digests(REPOSITORY, tag), expected)
        self.assertEqual(self.publish(tag=VERSION), [])

        existing = self.asset_digests(REPOSITORY, self.alias)
        existing.pop(arm_archive)
        self.seed_release(REPOSITORY, self.alias, existing, draft=False)
        self.publish(error="incomplete published bundle")
        self.seed_release(REPOSITORY, self.alias, existing, draft=True, target="main")
        self.assertEqual(self.publish(), [
            ["upload", REPOSITORY, self.alias, [arm_archive]],
            ["edit", REPOSITORY, self.alias, []],
        ])
        self.assertEqual(self.publish(), [])

    def test_source_conflicts_prevent_all_remote_writes(self):
        source = self.state["source_repo"]
        for draft in (True, False):
            with self.subTest(draft=draft):
                self.seed_release(source, self.alias, {"manifest.json": "sha256:" + "0" * 64},
                                  draft=draft)
                self.publish(error="conflicting assets")
        self.seed_release(REPOSITORY, self.alias, {}, draft=True)
        self.seed_release(source, self.alias, {}, draft=True, target="other")
        self.state["commits"]["other"] = "f" * 40
        self.publish(error="different source commit")

    def test_missing_assets_only_are_uploaded_to_drafts(self):
        source = self.state["source_repo"]
        for repo in (REPOSITORY, source):
            digests = self.bundle_digests(repo, self.alias)
            self.seed_release(repo, self.alias, {"manifest.json": digests["manifest.json"]},
                              draft=True, target="main")
        writes = self.publish()
        self.assertEqual([entry[:3] for entry in writes], [
            ["upload", REPOSITORY, self.alias], ["edit", REPOSITORY, self.alias],
            ["create", REPOSITORY, VERSION],
            ["upload", source, self.alias], ["edit", source, self.alias],
        ])
        for index, repo in ((0, REPOSITORY), (3, source)):
            expected = self.bundle_digests(repo, self.alias)
            self.assertEqual(set(writes[index][3]), set(expected) - {"manifest.json"})
            self.assertEqual(self.asset_digests(repo, self.alias), expected)
        self.assertEqual(self.publish(), [])

    def test_distribution_conflicts_prevent_all_remote_writes(self):
        self.state["refs"][VERSION] = {"type": "commit", "sha": "f" * 40}
        self.publish(error="does not point")
        self.state["refs"][VERSION] = None
        self.state["source_repo"] = REPOSITORY
        self.seed_release(REPOSITORY, VERSION, {}, draft=True, target="other")
        self.state["commits"]["other"] = "f" * 40
        self.publish(error="different source commit")

        self.state["source_repo"] = "example/kova-src"
        self.state["releases"].clear()
        self.seed_release(REPOSITORY, VERSION, {}, draft=False, target="f" * 40)
        self.publish(error="different source commit")
        self.seed_release(REPOSITORY, VERSION, {}, draft=False)
        self.publish(error="incomplete published bundle")
        self.seed_release(REPOSITORY, VERSION, {"manifest.json": "sha256:" + "0" * 64}, draft=True)
        self.publish(error="conflicting assets")

    def test_publication_uploads_split_debug_sidecars_while_matching_four_target_manifest(self):
        debug_root = f"kova-{VERSION}-linux-x86_64-debug"
        debug_tar = self.bundle / f"{debug_root}.tar.gz"
        with tarfile.open(debug_tar, "w:gz") as pkg:
            payload = b"DEBUG-SIDECAR"
            info = tarfile.TarInfo(f"{debug_root}/bin/kova.debug")
            info.size = len(payload)
            info.mode = 0o644
            pkg.addfile(info, io.BytesIO(payload))
        refresh_checksums(self.bundle)
        for repo in (REPOSITORY, "example/kova-src"):
            for tag in (VERSION, self.alias):
                environment = dict(os.environ, SOURCE_DATE_EPOCH=EPOCH, RELEASE_TAG=tag)
                environment.pop("BASH_ENV", None)
                subprocess.run([str(ROOT / "scripts/publish_dist.sh"), "--check",
                                repo, "stable", VERSION, COMMIT, str(self.bundle)],
                               check=True, capture_output=True, env=environment)
                self.manifests[repo.lower(), tag] = (self.bundle / "manifest.json").read_bytes()
        writes = self.publish(tag=VERSION)
        self.assertEqual(len(writes), 2)
        self.assertIn(debug_tar.name, self.asset_digests(REPOSITORY, VERSION))

    def test_downloaded_bundle_conflicts_prevent_all_remote_writes(self):
        victim = self.bundle / archive_name(VERSION, "linux-x86_64")
        archive = victim.read_bytes()
        victim.write_bytes(archive + b"stale")
        refresh_checksums(self.bundle)
        self.publish(error="Downloaded kova manifest digests")
        victim.write_bytes(archive)
        refresh_checksums(self.bundle)


if __name__ == "__main__":
    unittest.main()
