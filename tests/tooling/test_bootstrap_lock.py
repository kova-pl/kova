"""Unit coverage for scripts/bootstrap_lock.py."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/bootstrap_lock.py"
sys.path.insert(0, str(ROOT / "scripts"))
import bootstrap_lock as lock


def git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "commit.gpgsign=false", *arguments],
        text=True, capture_output=True, check=True,
    )


class RepositoryFixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Tooling Test")
        git(self.root, "config", "user.email", "tooling@example.invalid")
        self.write("compiler/noise.kova", "package noise\n")
        self.write("compiler/compiler.kova", "package compiler\n")
        self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", "int bridge = 1;\n")
        self.write("compiler/backend/llvm/bridge/llvm_bridge.h", "#define ABI 1\n")
        self.write("runtime/native/runtime.c", "int runtime = 1;\n")
        self.write("runtime/abi/include/kova/runtime/rt.h", "#define RT 1\n")
        self.write("docs/unrelated.md", "unrelated\n")
        self.write("bootstrap.lock", json.dumps(self.lock_document()))
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "fixture")

    def write(self, relative: str, contents: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.exists():
            path.unlink()
        path.write_text(contents)
        return path

    @staticmethod
    def lock_document(**changes) -> dict:
        document = {
            "schema_version": 1,
            "stage0_version": "v0.4.3",
            "channel": "stable",
            "native_abi_version": 1,
            "artifacts": {
                target: {
                    "url": f"https://example.invalid/kova-{target}.tar.gz",
                    "sha256": str(index) * 64,
                }
                for index, target in enumerate(lock.TARGETS)
            },
        }
        document.update(changes)
        return document


class TreeHashTests(RepositoryFixture):
    def test_clean_tree_hashes_are_stable_and_scope_sensitive(self):
        first = lock.cache_keys(self.root)
        self.assertEqual(first, lock.cache_keys(self.root))
        self.assertRegex(first["compiler_cache_key"], r"^[0-9a-f]{64}$")
        self.assertRegex(first["runtime_cache_key"], r"^[0-9a-f]{64}$")
        self.write("docs/unrelated.md", "changed\n")
        self.assertEqual(first, lock.cache_keys(self.root))
        self.write("compiler/noise.kova", "package noise\n// compiler\n")
        self.assertEqual(first["runtime_cache_key"], lock.cache_keys(self.root)["runtime_cache_key"])
        self.assertNotEqual(first["compiler_cache_key"], lock.cache_keys(self.root)["compiler_cache_key"])
        self.write("compiler/noise.kova", "package noise\n")
        self.assertEqual(first, lock.cache_keys(self.root))

    def test_lock_file_is_a_compiler_input_only(self):
        baseline = lock.cache_keys(self.root)
        self.write("bootstrap.lock", json.dumps(self.lock_document(stage0_version="v0.4.4")))
        changed = lock.cache_keys(self.root)
        self.assertNotEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.assertEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])

    def test_keys_depend_on_contents_not_commit_identity(self):
        baseline = lock.cache_keys(self.root)
        self.write("docs/unrelated.md", "new commit content\n")
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "unrelated")
        self.assertEqual(baseline["compiler_cache_key"], lock.cache_keys(self.root)["compiler_cache_key"])
        self.assertEqual(baseline["runtime_cache_key"], lock.cache_keys(self.root)["runtime_cache_key"])

    def test_clean_crlf_checkout_uses_git_filter_rules(self):
        self.write(".gitattributes", "runtime/native/*.c text eol=crlf\n")
        git(self.root, "add", ".gitattributes")
        git(self.root, "commit", "-q", "-m", "crlf input")
        self.write("runtime/native/runtime.c", "int unix = 2;\r\n")
        git(self.root, "add", "--renormalize", "runtime/native/runtime.c")
        git(self.root, "commit", "-q", "-m", "runtime source")
        baseline = lock.cache_keys(self.root)
        self.assertEqual(baseline["runtime_reasons"], [])
        self.assertEqual(git(self.root, "status", "--porcelain").stdout, "")
        self.assertEqual(baseline["runtime_cache_key"], lock.cache_keys(self.root)["runtime_cache_key"])

    def test_runtime_hash_ignores_compiler_but_tracks_header_and_source(self):
        baseline = lock.cache_keys(self.root)
        self.write("runtime/native/runtime.c", "int runtime = 2;\n")
        changed = lock.cache_keys(self.root)
        self.assertNotEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])
        self.assertEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.write("runtime/native/runtime.c", "int runtime = 1;\n")
        self.write("runtime/abi/include/kova/runtime/rt.h", "#define RT 2\n")
        changed = lock.cache_keys(self.root)
        self.assertNotEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])

    def test_staged_modifications_are_reflected(self):
        baseline = lock.cache_keys(self.root)
        self.write("compiler/compiler.kova", "package compiler\n// staged\n")
        git(self.root, "add", "compiler/compiler.kova")
        self.assertNotEqual(baseline["compiler_cache_key"], lock.cache_keys(self.root)["compiler_cache_key"])

    def test_deleted_and_added_files_are_reflected(self):
        baseline = lock.cache_keys(self.root)
        (self.root / "runtime/native/runtime.c").unlink()
        deleted = lock.cache_keys(self.root)
        self.assertNotEqual(baseline["runtime_cache_key"], deleted["runtime_cache_key"])
        self.assertIn("deleted in the worktree", " ".join(deleted["runtime_reasons"]))
        self.write("runtime/native/new.c", "int added;\n")
        self.assertNotEqual(deleted["runtime_cache_key"], lock.cache_keys(self.root)["runtime_cache_key"])

    def test_deletion_in_scoped_clean_tree_changes_only_scope(self):
        baseline = lock.cache_keys(self.root)
        (self.root / "compiler/compiler.kova").unlink()
        changed = lock.cache_keys(self.root)
        self.assertNotEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.assertEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])
        self.assertIn("deleted in the worktree", " ".join(changed["compiler_reasons"]))

    def test_symlink_worktree_change_is_reflected(self):
        baseline = lock.cache_keys(self.root)
        target = self.root / "compiler/backend/llvm/bridge/llvm_bridge.cpp"
        target.unlink()
        target.symlink_to(self.root / "compiler/compiler.kova")
        changed = lock.cache_keys(self.root)
        self.assertNotEqual(baseline["compiler_cache_key"], changed["compiler_cache_key"])
        self.assertIn(
            "compiler/backend/llvm/bridge/llvm_bridge.cpp",
            " ".join(changed["compiler_reasons"]),
        )

    def test_executable_bit_is_reflected(self):
        baseline = lock.cache_keys(self.root)
        target = self.root / "runtime/native/runtime.c"
        os.chmod(target, 0o755)
        changed = lock.cache_keys(self.root)
        self.assertNotEqual(baseline["runtime_cache_key"], changed["runtime_cache_key"])

    def test_executable_bit_honors_core_filemode(self):
        baseline = lock.cache_keys(self.root)
        git(self.root, "config", "core.filemode", "false")
        os.chmod(self.root / "runtime/native/runtime.c", 0o755)
        self.assertEqual(baseline["runtime_cache_key"], lock.cache_keys(self.root)["runtime_cache_key"])

    def test_ignored_scope_files_do_not_affect_keys(self):
        (self.root / ".gitignore").write_text("runtime/native/*.o\n")
        git(self.root, "add", ".gitignore")
        git(self.root, "commit", "-q", "-m", "ignore objects")
        baseline = lock.cache_keys(self.root)
        self.write("runtime/native/output.o", "object bytes\n")
        self.assertEqual(baseline["runtime_cache_key"], lock.cache_keys(self.root)["runtime_cache_key"])

    def test_build_artifacts_outside_scopes_do_not_change_keys(self):
        baseline = lock.cache_keys(self.root)
        cmake = self.write("build/CMakeCache.txt", "CMAKE_HOME_DIRECTORY=...\n")
        object_file = self.write("build/CMakeFiles/kova.dir/main.c.o", "binary\n")
        os.utime(cmake, (1, 1))
        os.utime(object_file, (2, 2))
        self.assertEqual(baseline, lock.cache_keys(self.root))

    def test_revision_must_be_head_or_full_sha(self):
        with self.assertRaisesRegex(lock.BootstrapError, "revision must be"):
            lock.cache_keys(self.root, revision_name="main")

    def test_cli_json_and_github_output(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(lock.main(["--root", str(self.root), "tree-hash"]), 0)
        document = json.loads(output.getvalue())
        self.assertEqual(document, lock.cache_keys(self.root))
        destination = self.root / "github-output"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(lock.main([
                "--root", str(self.root), "tree-hash",
                "--github-output", "--output", str(destination),
            ]), 0)
        lines = destination.read_text().splitlines()
        self.assertIn("compiler_cache_key=" + document["compiler_cache_key"], lines)
        self.assertIn("runtime_cache_key=" + document["runtime_cache_key"], lines)

    def test_github_output_from_environment(self):
        destination = self.root / "github-summary"
        destination.write_text("prior=value\n")
        with patch.dict(os.environ, {"GITHUB_OUTPUT": str(destination)}), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(lock.main([
                "--root", str(self.root), "tree-hash", "--github-output",
            ]), 0)
        self.assertEqual(destination.read_text().splitlines()[0], "prior=value")


class ReceiptTests(RepositoryFixture):
    def test_receipt_and_should_rebuild_transitions(self):
        receipt_path = self.root / "receipt.json"
        lock.write_receipt(self.root, receipt_path)
        changes = [
            ("docs/unrelated.md", "changed\n", False, False),
            ("compiler/compiler.kova", "package compiler\n// changed\n", True, False),
            ("runtime/native/runtime.c", "int runtime = 2;\n", False, True),
        ]
        for relative, contents, compiler, runtime in changes:
            with self.subTest(relative=relative):
                lock.write_receipt(self.root, receipt_path)
                self.write(relative, contents)
                result = lock.compare_receipt(self.root, json.loads(receipt_path.read_text()))
                self.assertEqual(result["rebuild_compiler"], compiler)
                self.assertEqual(result["rebuild_runtime"], runtime)
                self.assertTrue(result["reason"])
        self.write("runtime/native/runtime.c", "int runtime = 1;\n")
        lock.write_receipt(self.root, receipt_path)
        result = lock.compare_receipt(self.root, json.loads(receipt_path.read_text()))
        self.assertFalse(result["rebuild_compiler"])
        self.assertFalse(result["rebuild_runtime"])
        self.assertEqual(result["reason"], "cache receipt and worktree match")
        receipt = json.loads(receipt_path.read_text())
        self.assertEqual(
            set(receipt),
            {"schema_version", "compiler_cache_key", "runtime_cache_key"},
        )

    def test_receipt_remains_valid_after_unrelated_commit(self):
        receipt_path = self.root / "receipt.json"
        lock.write_receipt(self.root, receipt_path)
        self.write("docs/unrelated.md", "new commit\n")
        git(self.root, "add", "docs/unrelated.md")
        git(self.root, "commit", "-q", "-m", "unrelated")
        result = lock.compare_receipt(self.root, json.loads(receipt_path.read_text()))
        self.assertFalse(result["rebuild_compiler"])
        self.assertFalse(result["rebuild_runtime"])

    def test_should_rebuild_cli_outputs_both_booleans(self):
        receipt = self.root / "receipt.json"
        lock.write_receipt(self.root, receipt)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(lock.main([
                "--root", str(self.root), "should-rebuild", "--receipt", str(receipt),
            ]), 0)
        self.assertEqual(json.loads(output.getvalue()), {
            "rebuild_compiler": False,
            "rebuild_runtime": False,
            "reason": "cache receipt and worktree match",
        })
        self.write("compiler/compiler.kova", "package compiler\n// changed\n")
        github = self.root / "output"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(lock.main([
                "--root", str(self.root), "should-rebuild", "--receipt", str(receipt),
                "--github-output", str(github),
            ]), 0)
        self.assertIn("rebuild_compiler=true", github.read_text().splitlines())
        self.assertIn("rebuild_runtime=false", github.read_text().splitlines())

    def test_missing_receipt_requests_both(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(lock.main([
                "--root", str(self.root), "should-rebuild",
                "--receipt", str(self.root / "missing.json"),
            ]), 0)
        self.assertEqual(json.loads(output.getvalue()), {
            "rebuild_compiler": True,
            "rebuild_runtime": True,
            "reason": "cache receipt is missing",
        })

    def test_invalid_receipts_fail_cleanly(self):
        for document in ([], {"worktree": []}, {"worktree": {"unknown": "blob:0"}}):
            with self.subTest(document=document), tempfile.TemporaryDirectory() as temporary:
                receipt = Path(temporary) / "receipt.json"
                receipt.write_text(json.dumps(document))
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(lock.main([
                        "--root", str(self.root), "should-rebuild", "--receipt", str(receipt),
                    ]), 1)


class LockValidationTests(unittest.TestCase):
    def validate(self, document) -> None:
        lock.validate_lock(document)

    def test_example_lock_is_valid(self):
        lock.load_lock(ROOT / "bootstrap.lock.example")

    def test_required_fields_and_types(self):
        baseline = RepositoryFixture.lock_document()
        nightly = json.loads(json.dumps(baseline))
        nightly["stage0_version"] = "v0.4.5-nightly.202612091435"
        nightly["release_tag"] = "nightly-202612091435"
        self.validate(nightly)
        for mutation in (
            lambda value: value.pop("schema_version"),
            lambda value: value.update(schema_version=2),
            lambda value: value.update(stage0_version="0.4.3"),
            lambda value: value.update(channel="rolling"),
            lambda value: value.update(native_abi_version=0),
            lambda value: value.pop("artifacts"),
            lambda value: value.update(extra=True),
        ):
            with self.subTest(mutation=mutation):
                document = json.loads(json.dumps(baseline))
                mutation(document)
                with self.assertRaises(lock.BootstrapError):
                    self.validate(document)

    def test_target_and_digest_validation(self):
        baseline = RepositoryFixture.lock_document()
        for mutation in (
            lambda value: value["artifacts"].pop("linux-aarch64"),
            lambda value: value["artifacts"].update(linux_sparc={"url": "x", "sha256": "0" * 64}),
            lambda value: value["artifacts"]["macos-arm64"].update(sha256="nope"),
            lambda value: value["artifacts"]["macos-arm64"].update(url="file:///tmp/a"),
            lambda value: value["artifacts"]["macos-arm64"].update(extra=True),
        ):
            with self.subTest(mutation=mutation):
                document = json.loads(json.dumps(baseline))
                mutation(document)
                with self.assertRaises(lock.BootstrapError):
                    self.validate(document)

    def test_linux_static_bootstrap_compatible_is_optional_boolean(self):
        baseline = RepositoryFixture.lock_document()
        self.assertFalse(baseline.get("linux_static_bootstrap_compatible", False))
        for value in (True, False):
            with self.subTest(value=value):
                document = json.loads(json.dumps(baseline))
                document["linux_static_bootstrap_compatible"] = value
                self.validate(document)
        for value in (1, 0, "true", None, []):
            with self.subTest(value=value):
                document = json.loads(json.dumps(baseline))
                document["linux_static_bootstrap_compatible"] = value
                with self.assertRaisesRegex(lock.BootstrapError, "must be a boolean"):
                    self.validate(document)

    def test_validate_cli_matches_version_and_abi(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "bootstrap.lock"
            path.write_text(json.dumps(RepositoryFixture.lock_document()))
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(lock.main([
                    "--root", temporary, "validate", str(path),
                    "--stage0-version", "v0.4.3", "--native-abi-version", "1",
                ]), 0)
            self.assertIn("valid bootstrap.lock", output.getvalue())
            with redirect_stderr(io.StringIO()):
                self.assertEqual(lock.main([
                    "validate", str(path), "--native-abi-version", "2",
                ]), 1)
            path.write_text("{not json")
            with redirect_stderr(io.StringIO()):
                self.assertEqual(lock.main(["validate", str(path)]), 1)

    def test_script_entry_and_dirty_worktree(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True)
            (root / "compiler").mkdir()
            (root / "compiler/compiler.kova").write_text("package compiler\n")
            (root / "bootstrap.lock").write_text(json.dumps(RepositoryFixture.lock_document()))
            subprocess.run(["git", "-C", str(root), "add", "."], check=True)
            subprocess.run(["git", "-C", str(root), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture"], check=True)
            result = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--root", str(root), "tree-hash"],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["revision"], lock.cache_keys(root)["revision"])
            result = subprocess.run(
                [sys.executable, "-B", str(SCRIPT), "--root", str(root),
                 "validate", str(root / "bootstrap.lock")],
                text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
