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
        self.assertIn("name: Publish the legacy source-repository release", text)
        self.assertIn("GH_REPO: ${{ github.repository }}", text)
        self.assertIn("--verify-tag --generate-notes", text)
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
import hashlib, json, sys
from pathlib import Path
root = Path(__file__).resolve().parent
state = json.loads((root / "state.json").read_text())
args = sys.argv[1:]
def write(action, value):
    with (root / "writes").open("a") as stream:
        print(action, value, file=stream)
if args[0] == "api":
    endpoint = next((arg for arg in args[1:] if arg.startswith("repos/")), args[-1])
    if "/git/matching-refs/tags/" in endpoint:
        tag = endpoint.split("/tags/", 1)[1]
        ref = state["refs"].get(tag)
        print(json.dumps([{"ref": "refs/tags/" + tag, "object": ref}] if ref else []))
    elif "/releases?" in endpoint:
        print(json.dumps([state["releases"]]))
    elif "/commits/" in endpoint:
        ref = endpoint.split("/commits/", 1)[1]
        sha = state.get("commits", {}).get(ref)
        if sha is None:
            sys.exit("unknown commit ref: " + ref)
        print(json.dumps({"sha": sha}))
    else:
        sys.exit("unexpected API request: " + endpoint)
elif args[:2] == ["release", "download"]:
    tag = args[2]
    payload = state.get("manifests", {}).get(tag, state.get("manifest"))
    if payload is None:
        sys.exit("unknown release manifest: " + tag)
    Path(args[args.index("--output") + 1]).write_text(
        payload if isinstance(payload, str) else json.dumps(payload))
elif args[:2] == ["release", "upload"]:
    for path in args[3:]:
        if path.startswith("--"): break
        payload = Path(path).read_bytes()
        write("upload", Path(path).name)
        with (root / "uploaded").open("a") as stream:
            print(Path(path).name, hashlib.sha256(payload).hexdigest(), file=stream)
elif args[:2] == ["release", "edit"]:
    write("edit", args[2])
elif args[:2] == ["release", "create"]:
    write("create", args[2])
else:
    sys.exit("unexpected gh command: " + " ".join(args))
'''
@unittest.skipUnless(all(shutil.which(tool) for tool in ("bash", "jq", "sha256sum")),
                     "bash, jq and sha256sum are required")
class PublicationTests(unittest.TestCase):
    def test_publication_creates_retries_and_fails_closed(self):
        script = extract_step("Publish the Kova distribution release")
        with tempfile.TemporaryDirectory(prefix="kova-publish-") as directory:
            root = Path(directory)
            bundle = root / "release"
            bundle.mkdir()
            make_bundle(bundle)
            (root / "scripts").symlink_to(ROOT / "scripts", target_is_directory=True)
            def render_manifest(tag):
                environment = dict(os.environ, SOURCE_DATE_EPOCH=EPOCH, RELEASE_TAG=tag)
                subprocess.run([str(ROOT / "scripts/publish_dist.sh"), "--check", REPOSITORY,
                                "stable", VERSION, COMMIT, str(bundle)],
                               check=True, capture_output=True, env=environment)
                return (bundle / "manifest.json").read_bytes()
            canonical_manifest = render_manifest(VERSION)
            alias_manifest = render_manifest(f"release/{VERSION}")
            (bundle / "manifest.json").write_bytes(alias_manifest)
            archive_assets = sorted((
                {"name": path.name, "state": "uploaded", "digest": "sha256:" + digest(path.read_bytes())}
                for path in bundle.iterdir()
                if path.name.endswith((".tar.gz", ".zip")) or path.name == "SHA256SUMS.txt"
            ), key=lambda item: item["name"])
            def assets_for(manifest_bytes):
                return sorted(archive_assets + [{
                    "name": "manifest.json", "state": "uploaded",
                    "digest": "sha256:" + digest(manifest_bytes)}],
                    key=lambda item: item["name"])
            alias_assets = assets_for(alias_manifest)
            canonical_assets = assets_for(canonical_manifest)
            all_names = {asset["name"] for asset in alias_assets}
            fake = root / "gh"
            fake.write_text(FAKE_GH)
            fake.chmod(0o755)
            env = dict(os.environ, PATH=f"{root}{os.pathsep}{os.environ['PATH']}", GH_REPO=REPOSITORY,
                GITHUB_REPOSITORY="example/keel", SOURCE_TOKEN="stub", TAG=f"release/{VERSION}",
                CANONICAL_TAG=VERSION, RELEASE_VERSION=VERSION, SOURCE_COMMIT=COMMIT,
                SOURCE_DATE_EPOCH=EPOCH, RELEASE_CHANNEL="stable", CHECK_MODE="--check")
            def run(releases=(), refs=None, names=None, target=COMMIT, tamper=None,
                    asset_set=None, commits=None, gh_repo=REPOSITORY,
                    source_repo="example/keel", manifests=None):
                (bundle / "manifest.json").write_bytes(alias_manifest)
                selected = [asset for asset in (asset_set or alias_assets)
                            if names is None or asset["name"] in names]
                if tamper:
                    selected = tamper(selected)
                remote = []
                for index, release in enumerate(releases, 1):
                    item = dict(release)
                    release_assets = item.pop("assets", selected)
                    remote.append(dict(item, id=index, assets=release_assets,
                                       target_commitish=target))
                state = {"refs": {VERSION: {"type": "commit", "sha": COMMIT},
                                  f"release/{VERSION}": {"type": "commit", "sha": COMMIT}},
                         "commits": dict({"main": COMMIT}, **(commits or {})),
                         "releases": remote, "manifest": alias_manifest.decode(),
                         "manifests": manifests or {}}
                state["refs"].update(refs or {})
                (root / "state.json").write_text(json.dumps(state))
                (root / "writes").unlink(missing_ok=True)
                (root / "uploaded").unlink(missing_ok=True)
                runtime_env = dict(env, GH_REPO=gh_repo, GITHUB_REPOSITORY=source_repo)
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                                        cwd=root, env=runtime_env, capture_output=True, text=True)
                log = root / "writes"
                writes = log.read_text().splitlines() if log.exists() else []
                return result, writes
            def succeeds(*args, **options):
                result, writes = run(*args, **options)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return writes
            def fails(error, *args, **options):
                result, writes = run(*args, **options)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(error, result.stdout + result.stderr)
                self.assertEqual(writes, [])
            writes = succeeds()
            self.assertEqual(writes, [f"create release/{VERSION}", f"create {VERSION}"])
            public = {"tag_name": f"release/{VERSION}", "draft": False}
            writes = succeeds([public, dict(public, tag_name=VERSION, assets=canonical_assets)])
            self.assertEqual(writes, [])
            writes = succeeds([dict(public, draft=True)], names={"manifest.json"})
            self.assertEqual(set(writes[:-2]), {"upload " + name for name in all_names - {"manifest.json"}})
            self.assertEqual(writes[-2:], [f"edit release/{VERSION}", f"create {VERSION}"])

            canonical_public = {"tag_name": VERSION, "draft": False, "assets": canonical_assets}
            alias_draft = {"tag_name": f"release/{VERSION}", "draft": True, "assets": []}
            writes = succeeds([canonical_public, alias_draft])
            self.assertEqual(writes[-1], f"edit release/{VERSION}")
            uploads = (root / "uploaded").read_text()
            self.assertIn(f"manifest.json {digest(alias_manifest)}", uploads)

            fails("does not point", [dict(public, tag_name=VERSION)], refs={
                VERSION: {"type": "commit", "sha": "f" * 40}})
            fails("different source commit", [public], target="f" * 40)
            fails("different source commit", [{"tag_name": VERSION, "draft": True, "assets": []}],
                  refs={VERSION: None}, target="main", commits={"main": "f" * 40},
                  source_repo=REPOSITORY)
            zero = lambda items: [dict(item, digest="sha256:" + "0" * 64) for item in items]
            fails("conflicting", [public], tamper=zero)
            fails("conflicting assets", [dict(public, draft=True)], names={"manifest.json"}, tamper=zero)
            victim = bundle / archive_name(VERSION, "linux-x86_64")
            victim.write_bytes(victim.read_bytes() + b"stale")
            refresh_checksums(bundle)
            fails("Downloaded manifest digests")

    def test_legacy_source_release_is_published_without_clobbering(self):
        script = extract_step("Publish the legacy source-repository release")
        with tempfile.TemporaryDirectory(prefix="keel-source-publish-") as directory:
            root = Path(directory)
            bundle = root / "legacy-release"
            bundle.mkdir()
            make_bundle(bundle, branding="keel")
            environment = dict(os.environ, SOURCE_DATE_EPOCH=EPOCH, RELEASE_TAG=VERSION)
            subprocess.run([str(ROOT / "scripts/publish_dist.sh"), "--check",
                            "--legacy-bundle", REPOSITORY, "stable", VERSION, COMMIT, str(bundle)],
                           check=True, capture_output=True, env=environment)
            manifest = (bundle / "manifest.json").read_bytes()
            assets = sorted(({"name": path.name, "state": "uploaded", "digest": "sha256:" + digest(path.read_bytes())}
                             for path in bundle.iterdir()), key=lambda item: item["name"])
            all_names = {asset["name"] for asset in assets}
            fake = root / "gh"
            fake.write_text(FAKE_GH)
            fake.chmod(0o755)
            env = dict(os.environ, PATH=f"{root}{os.pathsep}{os.environ['PATH']}",
                GH_REPO=REPOSITORY, GITHUB_REPOSITORY=REPOSITORY, TAG=VERSION,
                RELEASE_VERSION=VERSION, SOURCE_COMMIT=COMMIT)
            def run(releases=(), names=None, target=COMMIT, tamper=None,
                    commits=None, refs=None):
                selected = [asset for asset in assets if names is None or asset["name"] in names]
                if tamper:
                    selected = tamper(selected)
                remote = []
                for index, release in enumerate(releases, 1):
                    item = dict(release)
                    release_assets = item.pop("assets", selected)
                    remote.append(dict(item, id=index, assets=release_assets,
                                       target_commitish=target))
                state = {"refs": refs or {}, "commits": dict({"main": COMMIT}, **(commits or {})),
                         "releases": remote, "manifest": manifest.decode(), "manifests": {}}
                (root / "state.json").write_text(json.dumps(state))
                (root / "writes").unlink(missing_ok=True)
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                                        cwd=root, env=env, capture_output=True, text=True)
                log = root / "writes"
                writes = log.read_text().splitlines() if log.exists() else []
                return result, writes
            def succeeds(*args, **options):
                result, writes = run(*args, **options)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return writes
            def fails(error, *args, **options):
                result, writes = run(*args, **options)
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(error, result.stdout + result.stderr)
                self.assertEqual(writes, [])
            public = {"tag_name": VERSION, "draft": False}
            writes = succeeds()
            self.assertEqual(writes, [f"create {VERSION}"])
            writes = succeeds([public])
            self.assertEqual(writes, [])
            writes = succeeds([dict(public, draft=True)], names={"manifest.json"})
            self.assertEqual(set(writes[:-1]), {"upload " + name for name in all_names - {"manifest.json"}})
            self.assertEqual(writes[-1], f"edit {VERSION}")
            zero = lambda items: [dict(item, digest="sha256:" + "0" * 64) for item in items]
            fails("conflicting", [public], tamper=zero)
            fails("different source commit", [public], target="main", commits={"main": "f" * 40})
