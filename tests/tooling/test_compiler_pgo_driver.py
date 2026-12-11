from __future__ import annotations

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import compiler_pgo_driver as driver


class CompilerPgoDriverTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pgo test ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.make_file("compiler.ll")
        self.train_a = self.make_file("a train.kova")
        self.train_b = self.make_file("b train.kova")
        self.holdout = self.make_file("holdout.kova")
        self.output = self.root / "100% profiled" / "compiler"
        self.clang = self.executable("bin/clang")
        self.profdata = self.executable("bin/llvm-profdata")
        runner = patch.object(driver.subprocess, "run", side_effect=self.fake_run)
        self.run = runner.start()
        self.addCleanup(runner.stop)

    def make_file(self, relative):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("fixture")
        return path

    def executable(self, relative):
        path = self.make_file(relative)
        path.chmod(0o755)
        return path

    def fake_run(self, cmd, *, check, env=None):
        self.assertTrue(check)
        if env is not None:
            pattern = env["LLVM_PROFILE_FILE"]
            for pid in ("200", "100"):
                raw = Path(pattern.replace("%m", "sig").replace("%p", pid))
                raw.write_bytes(b"raw")
        elif cmd[0] == str(self.profdata):
            self.assertTrue(all(Path(raw).is_file() for raw in cmd[4:]))
            Path(cmd[3]).write_bytes(b"profile")
        else:
            self.assertEqual(cmd[0], str(self.clang))
            for arg in cmd:
                if arg.startswith("-fprofile-instr-use="):
                    self.assertEqual(Path(arg.split("=", 1)[1]).read_bytes(), b"profile")
            Path(cmd[-1]).write_bytes(b"executable")

    def build(self, **options):
        return driver.build_compiler(
            [self.source], self.output, [self.train_b, self.train_a, self.train_a],
            [self.holdout], clang=str(self.clang), flags=["-g"],
            **options,
        )

    def test_build_trains_in_sorted_order_and_passes_indexed_profile_to_final_link(self):
        with patch.dict(os.environ, {"LLVM_PROFILE_FILE": "user.profraw"}):
            self.assertTrue(self.build(linker="lld-elf", train_args=("--check", "flag with space")))
            self.assertEqual(os.environ["LLVM_PROFILE_FILE"], "user.profraw")

        stage1, train_a, train_b, merge, stage2 = self.run.call_args_list
        instrumented = stage1.args[0]
        self.assertEqual(instrumented[1:-2], [
            str(self.source), "-g", "-fuse-ld=lld", "-O2", "-fprofile-instr-generate",
        ])
        self.assertEqual(train_a.args[0], [
            instrumented[-1], "--check", "flag with space", str(self.train_a),
        ])
        self.assertEqual(train_b.args[0][-1], str(self.train_b))
        work = Path(instrumented[-1]).parent
        raw_names = [f"train-{n}-sig-{pid}.profraw" for n in (0, 1) for pid in (100, 200)]
        self.assertEqual(merge.args[0], [
            str(self.profdata), "merge", "-o", str(work / "train.profdata"),
            *[str(work / raw) for raw in raw_names],
        ])
        self.assertEqual(stage2.args[0][1:-2], [
            str(self.source), "-g", "-fuse-ld=lld", "-O3", "-flto=thin",
            f"-fprofile-instr-use={work / 'train.profdata'}",
            "-Wno-profile-instr-unprofiled", "-ffunction-sections",
            "-Wl,--mllvm=-enable-ext-tsp-block-placement=1",
        ])
        self.assertFalse(work.exists())
        self.assertEqual(self.output.read_bytes(), b"executable")

    def test_cli_reports_plain_thinlto_when_profdata_is_unavailable(self):
        self.profdata.unlink()
        stdout = io.StringIO()
        with patch.dict(os.environ, {"PATH": str(self.clang.parent)}), redirect_stdout(stdout):
            status = driver.main([
                str(self.source), "-o", str(self.output), "--clang", str(self.clang),
                "--train", str(self.train_a), "--holdout", str(self.holdout),
                "--linker", "gold",
            ])
        self.assertEqual(status, 0)
        self.assertIn("plain ThinLTO (llvm-profdata unavailable)", stdout.getvalue())
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0][1:-2], [
            str(self.source), "-fuse-ld=gold", "-O3", "-flto=thin",
        ])
        self.assertEqual(self.output.read_bytes(), b"executable")

    def test_explicit_profdata_and_linker_variants(self):
        other = self.executable("tools/llvm-profdata-explicit")
        self.assertEqual(driver._find_profdata(str(self.clang), str(other)), str(other))
        for linker, flag in (
            ("lld-macho", "-Wl,-mllvm,-enable-ext-tsp-block-placement=1"),
            ("gold", "-Wl,-plugin-opt=-enable-ext-tsp-block-placement=1"),
        ):
            with self.subTest(linker=linker):
                self.assertTrue(self.build(profdata=str(self.profdata), linker=linker))
                self.assertIn(flag, self.run.call_args.args[0])

    def test_rejects_symlink_and_hardlink_overlap_before_build(self):
        symlink = self.root / "symlink.kova"
        symlink.symlink_to(self.train_a)
        hardlink = self.root / "hardlink.kova"
        os.link(self.train_a, hardlink)
        for alias in (symlink, hardlink):
            with self.subTest(alias=alias), self.assertRaisesRegex(ValueError, "holdout overlap"):
                driver.build_compiler([self.source], self.output, [alias], [self.train_a],
                                      clang=str(self.clang))
        self.run.assert_not_called()

    def test_empty_splits_and_output_aliases_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "nonempty"):
            driver.build_compiler([self.source], self.output, [self.train_a], [],
                                  clang=str(self.clang))
        self.output = self.holdout
        with self.assertRaisesRegex(ValueError, "overwrite"):
            self.build()
        self.run.assert_not_called()

    def test_missing_profile_stops_before_merge_or_release(self):
        def without_profile(cmd, *, check, env=None):
            if env is None:
                self.fake_run(cmd, check=check)

        self.run.side_effect = without_profile
        with self.assertRaisesRegex(ValueError, "no LLVM profile"):
            self.build()
        self.assertEqual(self.run.call_count, 2)
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.output.parent.iterdir()), [])

    def test_failed_merge_or_link_preserves_existing_output(self):
        self.output.parent.mkdir()
        self.output.write_bytes(b"previous")
        for stage in ("merge", "release"):
            def fail(cmd, *, check, env=None):
                if (stage == "merge" and cmd[0] == str(self.profdata)) or (
                    stage == "release" and "-flto=thin" in cmd
                ):
                    raise subprocess.CalledProcessError(1, cmd)
                self.fake_run(cmd, check=check, env=env)

            with self.subTest(stage=stage):
                self.run.side_effect = fail
                with self.assertRaises(subprocess.CalledProcessError):
                    self.build()
                self.assertEqual(self.output.read_bytes(), b"previous")
                self.assertEqual(list(self.output.parent.iterdir()), [self.output])


if __name__ == "__main__":
    unittest.main()
