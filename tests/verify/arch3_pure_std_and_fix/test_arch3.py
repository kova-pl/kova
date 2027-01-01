"""Exercise production std contracts and migrations with the stage-1 CLI."""

import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[3]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()
CORES = {
    "collections/ring_core.kova": {"physical", "advance", "retreat", "pushed", "popped", "remaining"},
    "collections/slot_core.kova": {"successor", "after_insert"},
    "mem/region_core.kova": {"growth", "chunk", "activate", "padding", "advance"},
    "mem/handle_core.kova": {"occupied", "recycle"},
    "sync/queue_core.kova": {"reserve", "release", "oldest", "bucket", "publish"},
    "compress/zip_core.kova": {"fits"},
    "http/hpack/integer_core.kova": {"accumulate", "continuation"},
}


def is_static_elf(path):
    try:
        with path.open("rb") as stream:
            header = stream.read(64)
            if len(header) < 64 or header[:4] != b"\x7fELF" or header[4:6] != b"\x02\x01":
                return False
            offset = struct.unpack_from("<Q", header, 32)[0]
            size, count = struct.unpack_from("<HH", header, 54)
            stream.seek(offset)
            for _ in range(count):
                entry = stream.read(size)
                if len(entry) < 4 or struct.unpack_from("<I", entry)[0] == 3:
                    return False
            return True
    except OSError:
        return False


class Arch3Tests(unittest.TestCase):
    def kova(self, *args, status=0):
        result = subprocess.run(
            [KOVA, *args], cwd=ROOT, capture_output=True, encoding="utf-8", timeout=240
        )
        self.assertEqual(result.returncode, status, result.stderr + result.stdout)
        return result.stdout

    def test_production_cores(self):
        for core, functions in CORES.items():
            with self.subTest(core=core):
                source = ROOT / "std" / core
                report = json.loads(self.kova("verify", "--json", "--timeout-ms", "30000", source))
                # NO_GOALS and PREMISED also exit successfully.
                self.assertEqual(report["verdict"], "PROVED")
                summary = report["summary"]
                self.assertGreater(summary["goals_total"], 0)
                self.assertEqual(summary["goals_proved"], summary["goals_total"])
                self.assertEqual(summary["skipped_targets"], 0)
                proved = {
                    goal["function"]
                    for goal in report["results"]
                    if goal["kind"] == "ensures"
                    and goal["goal_verdict"] == "proved"
                    and Path(goal["file"]).resolve() == source
                }
                self.assertLessEqual(functions, proved)

    def test_contracts_reject_incorrect_transitions(self):
        # These implementations satisfy the old bounds. Require a failed
        # postcondition for each mutation, not just a nonzero verifier exit.
        mutations = {
            "collections/ring_core.kova": {
                "physical": ("index - tail", "0"),
                "advance": ("head + 1", "head"),
                "retreat": ("head - 1", "head"),
                "pushed": ("length + 1", "cap"),
                "popped": ("length - 1", "0"),
                "remaining": ("cap - length", "if length == cap { 0 } else { cap }"),
            },
            "sync/queue_core.kova": {
                "reserve": ("held + charge", "held"),
                "bucket": ("sequence % width", "0"),
                "publish": ("head + 1", "9223372036854775807"),
            },
            "http/hpack/integer_core.kova": {
                "accumulate": ("value + addend", "value"),
                "continuation": ("weight * 128", "-1"),
            },
            "mem/region_core.kova": {
                "growth": ("262144", "remaining"),
                "chunk": ("size", "remaining"),
                "activate": ("active + size", "active"),
            },
        }
        dependent_failures = {
            "collections/ring_core.kova": {"popped_head", "pop_preserves_order", "push_preserves_prefix"},
        }
        for core, changes in mutations.items():
            with self.subTest(core=core), tempfile.TemporaryDirectory() as directory:
                source = (ROOT / "std" / core).read_text(encoding="utf-8")
                for old, new in changes.values():
                    self.assertEqual(source.count("return " + old), 1)
                    source = source.replace("return " + old, "return " + new)
                mutant = Path(directory) / Path(core).name
                # Scratch files cannot claim a trusted SDK package identity.
                source = source.replace("package std.", "package mutant.", 1)
                mutant.write_text(source, encoding="utf-8", newline="\n")
                report = json.loads(self.kova("verify", "--json", mutant, status=10))
                failed = {
                    goal["function"]
                    for goal in report["results"]
                    if goal["kind"] == "ensures" and goal["goal_verdict"] == "failed"
                }
                self.assertEqual(failed, set(changes) | dependent_failures.get(core, set()))

    def test_collection_transitions(self):
        self.kova("run", Path(__file__).with_name("collection_transitions.kova"))

    def check_migration(self, code, source, old_line, new_line, replacement):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory).resolve() / "sample.kova"
            path.write_text(source, encoding="utf-8", newline="\n")
            original = source.encode("utf-8")
            expected = source.replace(old_line, new_line).encode("utf-8")

            before = json.loads(self.kova("check", "--format=json", path, status=1))
            [diagnostic] = before["targets"][0]["diagnostics"]
            self.assertEqual(diagnostic["severity"], "error")
            self.assertEqual(diagnostic["code"], code)

            preview = self.kova("fix", "--dry-run", path)
            self.assertIn("-" + old_line, preview.splitlines())
            self.assertIn("+" + new_line, preview.splitlines())
            self.assertEqual(path.read_bytes(), original)

            [edit] = json.loads(self.kova("fix", "--json", path))
            self.assertEqual(path.read_bytes(), original)
            for key in ("code", "file", "line", "col", "message"):
                self.assertEqual(edit[key], diagnostic[key], key)
            self.assertEqual(Path(edit["file"]), path)
            flags = []
            if code in ("E0202", "E0713"):
                self.assertEqual(edit["applicability"], "SemanticOptIn")
                self.assertEqual(edit["requires"], "--allow-semantic")
                self.assertIn("--allow-semantic", preview)
                inode = path.stat().st_ino
                self.assertIn("--allow-semantic", self.kova("fix", "--apply", path))
                self.assertEqual(json.loads(self.kova("fix", "--apply", "--json", path)), [edit])
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(path.stat().st_ino, inode)
                flags = ["--allow-semantic"]
                preview = self.kova("fix", "--dry-run", *flags, path)
            else:
                self.assertEqual(edit["applicability"], "MachineApplicable")
            self.assertEqual(edit["replacement"], replacement)
            start, end = edit["start_byte"], edit["end_byte"]
            self.assertTrue(0 <= start <= end <= len(original))
            self.assertEqual(
                original[:start] + replacement.encode("utf-8") + original[end:], expected
            )

            self.assertEqual(self.kova("fix", "--apply", *flags, path), preview)
            self.assertEqual(path.read_bytes(), expected)
            after = json.loads(self.kova("check", "--format=json", path))
            self.assertEqual(after["targets"][0]["diagnostics"], [])

            self.assertEqual(self.kova("fix", "--dry-run", path), "")
            self.assertEqual(json.loads(self.kova("fix", "--json", path)), [])
            self.assertEqual(self.kova("fix", "--apply", *flags, path), "")
            self.assertEqual(path.read_bytes(), expected)

    def test_e0203_shadow_scalar_parameter(self):
        self.check_migration(
            "E0203",
            """pub fn add_one(n: i64) -> i64 {
    n = n + 1
    return n
}
""",
            "pub fn add_one(n: i64) -> i64 {",
            "pub fn add_one(n: i64) -> i64 { let mut n = n;",
            " let mut n = n;",
        )

    def test_e0202_narrow_conversion_at_utf8_byte_offset(self):
        self.check_migration(
            "E0202",
            """// Preserve π and the nested expression.
pub fn narrow(n: i64) -> u8 {
    return builtin.to[u8](n + 1)
}
""",
            "    return builtin.to[u8](n + 1)",
            "    return builtin.lossy_to[u8](n + 1)",
            "lossy_to",
        )

    def test_e0713_clone_indexed_element(self):
        self.check_migration(
            "E0713",
            """@unique
struct Item { id: i64 }

impl Item {
    fn clone(self) -> Item { return Item { id: self.id } }
}

fn first(items: []Item) -> Item {
    return items[0]
}
""",
            "    return items[0]",
            "    return items[0].clone()",
            ".clone()",
        )

    def fault_env(self, root):
        shim = root / "fault.so"
        mac = sys.platform == "darwin"
        if not mac and is_static_elf(KOVA):
            self.skipTest("static kova binary does not support LD_PRELOAD interposition")
        subprocess.run(["cc", "-dynamiclib" if mac else "-shared", "-fPIC",
                        Path(__file__).with_name("fix_fault.c"), "-o", shim,
                        *([] if mac else ["-ldl"])], check=True, timeout=240)
        env = os.environ.copy()
        env["DYLD_INSERT_LIBRARIES" if mac else "LD_PRELOAD"] = str(shim)
        env["FIX_TEST_DIR"] = str(root)
        return env

    @unittest.skipUnless(sys.platform == "darwin", "interposes renameatx_np")
    def test_racing_save_at_exchange(self):
        for swap in (1, 2):
            with self.subTest(swap=swap), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                path = root / "sample.kova"
                path.write_text("pub fn add(n: i64) -> i64 { n = n + 1; return n }\n",
                                encoding="utf-8", newline="\n")
                editor = root / "editor-save"
                editor.write_text("// concurrent save\n", encoding="utf-8", newline="\n")
                saved = editor.stat()
                args = [KOVA, "fix", "--apply", path]
                if swap == 2:
                    bad = root / "uncertain.kova"
                    bad.write_text("pub fn local() -> i64 { let n = 0; n = 1; return n }\n",
                                   encoding="utf-8", newline="\n")
                    args.append(bad)
                env = self.fault_env(root)
                env["FIX_TEST_SWAP"] = str(swap)
                result = subprocess.run(args, cwd=ROOT, env=env, capture_output=True,
                                        encoding="utf-8", timeout=240)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("concurrent change", result.stderr)
                self.assertEqual(path.read_bytes(), b"// concurrent save\n")
                self.assertEqual(path.stat().st_ino, saved.st_ino)
                self.assertEqual(list(root.glob(".keel-*")), [])

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "POSIX fault injection")
    def test_parent_sync_failure_restores_current_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            path = root / "sample.kova"
            path.write_text("pub fn add(n: i64) -> i64 { n = n + 1; return n }\n",
                            encoding="utf-8", newline="\n")
            original = path.read_bytes()
            env = self.fault_env(root)
            result = subprocess.run([KOVA, "fix", "--apply", path], cwd=ROOT, env=env,
                                    capture_output=True, encoding="utf-8", timeout=240)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertTrue((root / "injected").exists(), result.stderr)
            self.assertEqual(path.read_bytes(), original)

    def test_mixed_batch_applies_only_mechanical_edits(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            first, second = root / "add.kova", root / "convert.kova"
            first.write_text("pub fn add(n: i64) -> i64 { n = n + 1; return n }\n",
                             encoding="utf-8", newline="\n")
            second.write_text("pub fn narrow(n: i64) -> u8 { return builtin.to[u8](n) }\n",
                              encoding="utf-8", newline="\n")
            original = second.read_bytes()
            self.assertIn("--allow-semantic", self.kova("fix", "--apply", first, second))
            self.assertIn(b"let mut n = n;", first.read_bytes())
            self.assertEqual(second.read_bytes(), original)

    @unittest.skipUnless(os.name == "posix", "POSIX mode bits")
    def test_modes_survive_apply_and_failed_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            modes = {root / "readable.kova": 0o644, root / "executable.kova": 0o755}
            original = "pub fn add(n: i64) -> i64 { n = n + 1; return n }\n"
            for path, mode in modes.items():
                path.write_text(original, encoding="utf-8", newline="\n")
                path.chmod(mode)
            bad = root / "uncertain.kova"
            bad.write_text("pub fn local() -> i64 { let n = 0; n = 1; return n }\n",
                           encoding="utf-8", newline="\n")
            self.kova("fix", "--apply", *modes, bad, status=1)
            for path, mode in modes.items():
                self.assertEqual(path.read_bytes(), original.encode("utf-8"))
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)
            self.kova("fix", "--apply", *modes)
            for path, mode in modes.items():
                self.assertIn(b"let mut n = n;", path.read_bytes())
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_apply_rolls_back_batch_with_uncertain_local_edit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            first = root / "convert.kova"
            second = root / "local.kova"
            first.write_text(
                "pub fn narrow(n: i64) -> u8 { return builtin.to[u8](n) }\n",
                encoding="utf-8", newline="\n",
            )
            second.write_text(
                "pub fn local() -> i64 {\n    let n = 0\n    n = 1\n    return n\n}\n",
                encoding="utf-8", newline="\n",
            )
            original = (first.read_bytes(), second.read_bytes())
            edits = json.loads(self.kova("fix", "--json", first, second))
            self.assertEqual(
                [(Path(e["file"]), e["code"], e["applicability"]) for e in edits],
                [(first, "E0202", "SemanticOptIn"), (second, "E0203", "MaybeIncorrect")],
            )
            self.kova("fix", "--apply", "--allow-semantic", first, second, status=1)
            self.assertEqual((first.read_bytes(), second.read_bytes()), original)
