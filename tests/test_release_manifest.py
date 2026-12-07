"""Offline contracts for Kova release planning, packaging and publication."""
import gzip, hashlib, io, json, os, re, shutil, subprocess, tarfile, tempfile, unittest, zipfile
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/release.yml"
VERSION = "v0.4.3"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
REPOSITORY = "kova-pl/kova"
EPOCH = "1790000000"
TARGETS = {
    "linux-aarch64": ("tar.gz", "aarch64-unknown-linux-gnu"),
    "linux-x86_64": ("tar.gz", "x86_64-unknown-linux-gnu"),
    "macos-arm64": ("tar.gz", "aarch64-apple-darwin"),
    "windows-x86_64": ("zip", "x86_64-pc-windows-msvc"),
}
def digest(payload):
    return hashlib.sha256(payload).hexdigest()
def archive_name(version, target, branding="kova"):
    return f"{branding}-{version}-{target}.{TARGETS[target][0]}"
def write_archive(directory, version, target, *, branding="kova", include_root=True,
                  root_payload=None, missing=(), extra=None, non_executable=()):
    extension, _ = TARGETS[target]
    path = Path(directory) / archive_name(version, target, branding)
    root = path.name[: -len(f".{extension}")]
    suffix = ".exe" if extension == "zip" else ""
    compiler = b"#!/bin/sh\necho kova\n"
    files = {
        f"{root}/bin/kova{suffix}": compiler,
        f"{root}/bin/keelc{suffix}": compiler,
        f"{root}/bin/kova-stage1{suffix}": compiler,
        f"{root}/bin/keelc-stage1{suffix}": compiler,
        f"{root}/lib/libkeel_rt.a": b"runtime",
        f"{root}/lib/libkeel_crypto_rt.a": b"crypto",
        f"{root}/std/sync/sync.keel": b"package std.sync\n",
        f"{root}/include/kova.h": b"#pragma once\n",
        f"{root}/README.md": b"Kova\n",
        f"{root}/LICENSE": b"license\n",
    }
    if branding == "kova":
        for library in ("libkeel_rt.a", "libkeel_crypto_rt.a"):
            files[library] = files[f"{root}/lib/{library}"]
        if include_root:
            files[f"kova{suffix}"] = compiler if root_payload is None else root_payload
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
                if name == "kova" or name.startswith(f"{root}/bin/"):
                    member.mode = 0o644 if name in blocked else 0o755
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
    def publish(self, *, version=VERSION, release_tag="release/v0.4.3",
                channel="stable", mode="--check", legacy_bundle=False):
        environment = os.environ.copy()
        for name in ("KOVA_RELEASE_TAG", "KEEL_RELEASE_TAG", "RELEASE_TAG",
                     "KEEL_SOURCE_ROOT", "SOURCE_DATE_EPOCH"):
            environment.pop(name, None)
        environment["SOURCE_DATE_EPOCH"] = EPOCH
        if release_tag is not None:
            environment["RELEASE_TAG"] = release_tag
        return subprocess.run(
            [str(ROOT / "scripts/publish_dist.sh"), mode,
             *(["--legacy-bundle"] if legacy_bundle else ()), REPOSITORY,
             channel, version, COMMIT, str(self.directory)],
            capture_output=True, text=True, env=environment,
        )
    def test_four_target_manifest_matches_sorted_checksums(self):
        records = make_bundle(self.directory)
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.directory / "manifest.json").read_text())
        self.assertEqual({key: manifest[key] for key in ("schema_version", "version",
            "release_tag", "source_commit", "published_at", "repository", "channel")},
            {"schema_version": 1, "version": VERSION, "release_tag": "release/v0.4.3",
             "source_commit": COMMIT, "published_at": "2026-09-21T14:13:20Z",
             "repository": REPOSITORY, "channel": "stable"})
        for target, (extension, _) in TARGETS.items():
            filename = f"kova-{VERSION}-{target}.{extension}"
            artifact = manifest["artifacts"][target]
            self.assertEqual(artifact["filename"], filename)
            self.assertEqual(artifact["target"], target)
            self.assertEqual(artifact["sha256"], records[filename])
            self.assertEqual(artifact["size"], (self.directory / filename).stat().st_size)
            self.assertEqual(artifact["url"], f"https://github.com/{REPOSITORY}/releases/"
                             f"download/release/{VERSION}/{filename}")
    def test_tag_forms_preview_legacy_and_apple_double_sidecars(self):
        self.reset()
        result = self.publish(release_tag=VERSION)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.directory / "manifest.json").read_text())["release_tag"], VERSION)
        result = self.publish(version="release/v0.4.3", release_tag=None)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.directory / "manifest.json").read_text())["release_tag"],
                         "release/v0.4.3")
        preview = "v0.4.3-preview.2"
        self.reset(preview)
        result = self.publish(version=preview, release_tag=None, channel="preview")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.directory / "manifest.json").read_text())["release_tag"], preview)
        self.reset()
        write_archive(self.directory, VERSION, "macos-arm64", extra={
            "._kova-v0.4.3-macos-arm64": b"metadata",
            "kova-v0.4.3-macos-arm64/lib/._libkeel_rt.a": b"metadata",
        })
        refresh_checksums(self.directory)
        result = self.publish()
        self.assertEqual(result.returncode, 0, result.stderr)
        legacy = "v0.4.3-rc.1"
        records = self.reset(legacy, branding="keel")
        result = self.publish(version=legacy, release_tag=legacy)
        self.assertEqual(result.returncode, 2)
        result = self.publish(version=legacy, release_tag=legacy, mode="--check-legacy",
                              legacy_bundle=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        manifest = json.loads((self.directory / "manifest.json").read_text())
        self.assertEqual(manifest["artifacts"]["linux-aarch64"]["filename"],
                         archive_name(legacy, "linux-aarch64", "keel"))
        self.assertEqual(manifest["artifacts"]["linux-aarch64"]["sha256"],
                         records[archive_name(legacy, "linux-aarch64", "keel")])
    def test_nightly_manifest_accepts_semver_dated_and_rolling_tags(self):
        nightly = "v0.4.4-nightly.20261205"
        self.reset(nightly)
        for release_tag in (nightly, "nightly-20261205", "nightly"):
            with self.subTest(release_tag=release_tag):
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
        other_date = "nightly-20261206"
        result = self.publish(version=nightly, release_tag=other_date,
                              channel="nightly")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("does not match version", result.stderr)
        result = self.publish(version="v0.4.4-nightly.20261340",
                              release_tag="nightly-20261340", channel="nightly")
        self.assertEqual(result.returncode, 2)
        self.assertIn("invalid release version", result.stderr)
    def test_nightly_manifests_share_assets_across_three_tags(self):
        nightly = "v0.4.4-nightly.20261205"
        self.reset(nightly)
        destination = self.directory / "nightly-manifests"
        destination.mkdir()
        environment = dict(os.environ, NIGHTLY_DATE_STAMP="20261205",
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
        for tag in (nightly, "nightly-20261205", "nightly"):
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
                         sorted((nightly, "nightly-20261205", "nightly")))
    def test_invalid_bundles_never_write_a_manifest(self):
        def rejected(error, *, options=None, mutate=None, **publish):
            self.reset(**(options or {}))
            if mutate:
                mutate()
            result = self.publish(**publish)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(error, result.stderr)
            self.assertFalse((self.directory / "manifest.json").exists())
        rejected("does not identify version", release_tag="release/v0.4.4")
        rejected("SHA-256 mismatch", mutate=lambda: (
            self.directory / "SHA256SUMS.txt").write_bytes(
                b"0" * 64 + (self.directory / "SHA256SUMS.txt").read_bytes()[64:]))
        rejected("artifact asset set mismatch", mutate=lambda:
                 (self.directory / archive_name(VERSION, "linux-aarch64")).unlink())
        rejected("missing required files", options={"missing": ("{root}/LICENSE",)})
        rejected("libkeel_crypto_rt.a", options={"missing": ("libkeel_crypto_rt.a",)})
        rejected("missing the root kova executable", options={"include_root": False})
        rejected("must contain identical bytes", options={"root_payload": b"stale"})
        rejected("archive-root libkeel_rt.a differs", options={"extra": {
            "libkeel_rt.a": b"stale"}})
        rejected("lacks execute bits", options={"non_executable": ("{root}/bin/kova",)})
        rejected("error:", mutate=lambda: (
            self.directory / archive_name(VERSION, "linux-x86_64")).write_bytes(b"broken")
            or refresh_checksums(self.directory))
        rejected("checksum asset set mismatch", mutate=lambda: (
            (self.directory / "kova-v9.9.9-linux-x86_64.tar.gz").touch(),
            refresh_checksums(self.directory)))
        rejected("non-zero data follows tar end-of-archive marker", mutate=lambda:
                 append_tar_trailing_data(self.directory, "linux-aarch64"))
class LayoutTests(unittest.TestCase):
    def test_packagers_emit_kova_keelc_and_legacy_layouts(self):
        shell = (ROOT / "scripts/package_release.sh").read_text()
        powershell = (ROOT / "scripts/package_release.ps1").read_text()
        for source in (shell, powershell):
            for token in ("KOVA_DIST_DIR", "KOVAR_DIST_DIR", "KEEL_DIST_DIR",
                          "kova-v", "LICENSE", "stage1", "kova.exe"):
                self.assertIn(token, source)
        for token in ("bin/kova", "bin/keelc", "for candidate in kova keelc kovar",
                      "root_executable=\"kova$suffix\"",
                      "install -m 755 \"$package/bin/kova$suffix\" \"$work/$root_executable\"",
                      "sort -k2,2", "sha256sum --check --strict"):
            self.assertIn(token, shell)
        for token in ("$rootExecutable = Join-Path $work 'kova.exe'",
                      ".kova-package.lock", "[StringComparer]::Ordinal",
                      "Join-Path $unpacked \"$name/bin/kova.exe\"",
                      "Final archive checksum mismatch"):
            self.assertIn(token, powershell)
    def test_workflow_plan_matrix_and_publish_boundaries(self):
        text = WORKFLOW.read_text()
        jobs_text = text.split("\njobs:", 1)[1]
        self.assertEqual(set(re.findall(r"(?m)^  ([A-Za-z0-9_-]+):$", jobs_text)),
                         {"plan", "linux", "macos-arm64", "windows-x64", "verify-bundle", "publish-source-release"})
        self.assertIn("tags: ['v*', 'release/v*']", text)
        for job in ("linux", "macos-arm64", "windows-x64"):
            self.assertIn(f"  {job}:\n    needs: plan", text)
        self.assertEqual(text.count("ref: ${{ needs.plan.outputs.source-commit }}"), 5)
        for token in ("target: linux-x86_64", "target: linux-aarch64", "RELEASE_TARGET: macos-arm64",
                      "RELEASE_TARGET: windows-x86_64", "needs: [plan, linux, macos-arm64, windows-x64]",
                      "needs: [plan, verify-bundle]"):
            self.assertIn(token, text)
        self.assertIn("github.event_name == 'push' && github.ref_type == 'tag'",
                      text)
        self.assertIn("contents: write", text)
        self.assertIn("group: kova-publish-${{ needs.plan.outputs.canonical-tag }}", text)
        self.assertIn("name: keel-bundle-${{ needs.plan.outputs.version }}", text)
        self.assertIn("name: Publish the Kova and legacy release bundles", text)
        self.assertIn("SOURCE_TOKEN: ${{ github.token }}", text)
        self.assertIn('publish_release "$GITHUB_REPOSITORY" "$SOURCE_TOKEN" "$TAG"', text)
        self.assertNotIn("--clobber", text)
    @unittest.skipUnless(shutil.which("bash"), "bash is required")
    def test_plan_accepts_tags_and_rejects_dispatch_commit_mismatch(self):
        script = extract_step("Resolve the release version and source commit")
        head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        def resolve(event="push", ref="refs/tags/v0.4.3", ref_type="tag",
                    ref_name=VERSION, requested="", sha=head):
            with tempfile.NamedTemporaryFile(delete=False) as output:
                output_path = output.name
            self.addCleanup(Path(output_path).unlink, missing_ok=True)
            environment = dict(os.environ, GITHUB_EVENT_NAME=event, GITHUB_REF=ref, GITHUB_REF_TYPE=ref_type,
                GITHUB_REF_NAME=ref_name, GITHUB_SHA=sha, GITHUB_RUN_NUMBER="7", GITHUB_OUTPUT=output_path,
                REQUESTED_VERSION=requested, PREVIEW_BASE_VERSION="v0.4.0")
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
        result, values = resolve(ref="refs/tags/release/v0.4.3", ref_name="release/v0.4.3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values["release-tag"], "release/v0.4.3")
        result, values = resolve(event="workflow_dispatch", ref="refs/heads/main",
                                 ref_type="branch", ref_name="main",
                                 requested="release/v0.4.3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(values["canonical-tag"], VERSION)
        result, _ = resolve(event="workflow_dispatch", ref="refs/heads/main",
                            ref_type="branch", ref_name="main", requested=VERSION,
                            sha="f" * 40)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must match the commit", result.stdout + result.stderr)
def extract_step(name):
    lines = WORKFLOW.read_text().splitlines()
    start = lines.index(f"      - name: {name}")
    run = next(index for index in range(start + 1, len(lines))
               if lines[index] == "        run: |")
    block = []
    for line in lines[run + 1:]:
        if line.strip() and len(line) - len(line.lstrip()) < 10:
            break
        block.append(line[10:])
    return "\n".join(block) + "\n"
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
        self.script = extract_step("Publish the Kova and legacy release bundles")
        self.bundles = {"kova": self.root / "release", "keel": self.root / "legacy-release"}
        self.manifests = {}
        for branding, bundle in self.bundles.items():
            bundle.mkdir()
            make_bundle(bundle, branding=branding)
            for tag in (VERSION, self.alias):
                options = ["--legacy-bundle"] if branding == "keel" else []
                environment = dict(os.environ, SOURCE_DATE_EPOCH=EPOCH, RELEASE_TAG=tag)
                subprocess.run([str(ROOT / "scripts/publish_dist.sh"), "--check", *options,
                                REPOSITORY, "stable", VERSION, COMMIT, str(bundle)],
                               check=True, capture_output=True, env=environment)
                self.manifests[branding, tag] = (bundle / "manifest.json").read_bytes()
        (self.root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
        fake = self.root / "gh"
        fake.write_text(FAKE_GH)
        fake.chmod(0o755)
        self.state = {
            "source_repo": "example/keel", "releases": {}, "commits": {"main": COMMIT},
            "refs": {tag: {"type": "commit", "sha": COMMIT} for tag in (VERSION, self.alias)},
        }

    def asset_digests(self, repo, tag):
        assets = self.state["releases"][repo.lower()][tag]["assets"]
        return {item["name"]: item["digest"] for item in assets}

    def bundle_digests(self, branding, tag):
        files = {path.name: path.read_bytes() for path in self.bundles[branding].iterdir()
                 if path.name != "manifest.json"}
        files["manifest.json"] = self.manifests[branding, tag]
        return {name: "sha256:" + digest(payload) for name, payload in files.items()}

    def seed_release(self, repo, tag, digests, *, draft, target=COMMIT):
        self.state["releases"].setdefault(repo.lower(), {})[tag] = dict(
            tag_name=tag, draft=draft, target_commitish=target,
            assets=[dict(name=name, digest=sha, state="uploaded") for name, sha in digests.items()])

    def publish(self, *, tag=None, error=None):
        tag = tag or self.alias
        for branding, bundle in self.bundles.items():
            (bundle / "manifest.json").write_bytes(self.manifests[branding, tag])
        state_path = self.root / "state.json"
        state_path.write_text(json.dumps(self.state))
        log = self.root / "writes"
        log.unlink(missing_ok=True)
        environment = dict(os.environ, PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}",
                           GH_REPO=REPOSITORY, GITHUB_REPOSITORY=self.state["source_repo"],
                           GH_TOKEN="dist-token", SOURCE_TOKEN="source-token", TAG=tag,
                           CANONICAL_TAG=VERSION, RELEASE_VERSION=VERSION, SOURCE_COMMIT=COMMIT,
                           SOURCE_DATE_EPOCH=EPOCH, RELEASE_CHANNEL="stable", CHECK_MODE="--check")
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

    def test_distinct_repositories_publish_both_bundles_and_accept_later_alias(self):
        source = self.state["source_repo"]
        for tag in (VERSION, self.alias):
            with self.subTest(tag=tag):
                writes = self.publish(tag=tag)
                self.assertEqual([entry[:3] for entry in writes],
                                 [["create", REPOSITORY, tag], ["create", source, tag]])
                self.assertEqual(self.asset_digests(REPOSITORY, tag), self.bundle_digests("kova", tag))
                self.assertEqual(self.asset_digests(source, tag), self.bundle_digests("keel", tag))
                self.assertEqual(self.publish(tag=tag), [])

    def test_shared_repository_creates_one_release_per_tag_and_recovers_legacy_asset(self):
        self.state["source_repo"] = REPOSITORY.upper()
        writes = self.publish()
        self.assertEqual([entry[:3] for entry in writes],
                         [["create", REPOSITORY, self.alias], ["create", REPOSITORY, VERSION]])
        keel_archive = archive_name(VERSION, "linux-aarch64", "keel")
        for tag in (VERSION, self.alias):
            expected = self.bundle_digests("kova", tag)
            legacy = self.bundle_digests("keel", tag)
            checksums = [line for bundle in self.bundles.values()
                         for line in (bundle / "SHA256SUMS.txt").read_bytes().splitlines(keepends=True)]
            checksums.sort(key=lambda line: line.split(b"  ", 1)[1])
            expected.update({name: sha for name, sha in legacy.items() if name.startswith("keel-")})
            expected["SHA256SUMS.txt"] = "sha256:" + digest(b"".join(checksums))
            expected["keel-manifest.json"] = legacy["manifest.json"]
            self.assertEqual(self.asset_digests(REPOSITORY, tag), expected)
        self.assertEqual(self.publish(tag=VERSION), [])

        existing = self.asset_digests(REPOSITORY, self.alias)
        existing.pop(keel_archive)
        self.seed_release(REPOSITORY, self.alias, existing, draft=False)
        self.publish(error="incomplete published bundle")
        self.seed_release(REPOSITORY, self.alias, existing, draft=True, target="main")
        self.assertEqual(self.publish(), [
            ["upload", REPOSITORY, self.alias, [keel_archive]],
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
        for repo, branding in ((REPOSITORY, "kova"), (source, "keel")):
            digests = self.bundle_digests(branding, self.alias)
            self.seed_release(repo, self.alias, {"manifest.json": digests["manifest.json"]},
                              draft=True, target="main")
        writes = self.publish()
        self.assertEqual([entry[:3] for entry in writes], [
            ["upload", REPOSITORY, self.alias], ["edit", REPOSITORY, self.alias],
            ["create", REPOSITORY, VERSION],
            ["upload", source, self.alias], ["edit", source, self.alias],
        ])
        for index, repo, branding in ((0, REPOSITORY, "kova"), (3, source, "keel")):
            expected = self.bundle_digests(branding, self.alias)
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

        self.state["source_repo"] = "example/keel"
        self.state["releases"].clear()
        self.seed_release(REPOSITORY, VERSION, {}, draft=False, target="f" * 40)
        self.publish(error="different source commit")
        self.seed_release(REPOSITORY, VERSION, {}, draft=False)
        self.publish(error="incomplete published bundle")
        self.seed_release(REPOSITORY, VERSION, {"manifest.json": "sha256:" + "0" * 64}, draft=True)
        self.publish(error="conflicting assets")

    def test_downloaded_bundle_conflicts_prevent_all_remote_writes(self):
        for branding, bundle in self.bundles.items():
            with self.subTest(branding=branding):
                victim = bundle / archive_name(VERSION, "linux-x86_64", branding)
                archive = victim.read_bytes()
                victim.write_bytes(archive + b"stale")
                refresh_checksums(bundle)
                self.publish(error=f"Downloaded {branding} manifest digests")
                victim.write_bytes(archive)
                refresh_checksums(bundle)
