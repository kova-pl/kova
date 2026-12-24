"""Exercise SDK extraction from the setup-kova archive cache."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import call, patch

from scripts import prepare_ci_kova


class PrepareCiKovaTests(unittest.TestCase):
    def test_extracts_stable_and_prerelease_sdks(self):
        for version in ("0.4.3", "0.4.5-nightly.20261208", "0.4.5-nightly.202612091435"):
            for rt_name in ("libkova_rt.a", "libkeel_rt.a"):
                for target, archive_format, extension, suffix in (
                    ("linux-x86_64", "gztar", "tar.gz", ""),
                    ("windows-x86_64", "zip", "zip", ".exe"),
                ):
                    with self.subTest(version=version, rt_name=rt_name, target=target), tempfile.TemporaryDirectory() as tmp:
                        root = Path(tmp)
                        sdk_name = f"kova-v{version}-{target}"
                        sdk = root / sdk_name
                        compiler = Path("bin") / f"kova{suffix}"
                        for file in (compiler, Path("lib") / rt_name, Path("std/core.kova")):
                            (sdk / file).parent.mkdir(parents=True, exist_ok=True)
                            (sdk / file).touch()
                        archive = Path(shutil.make_archive(str(root / "release"), archive_format, root, sdk_name))
                        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                        cache = root / ".kova-cache/archives"
                        cache.mkdir(parents=True)
                        archive.rename(cache / f"kova-v1-{target}-{version}-{digest}.{extension}")
                        output = root / "github-output"
                        env = {
                            "SETUP_KOVA_PATH": str(root / "setup" / compiler),
                            "SETUP_KOVA_VERSION": version,
                            "SETUP_KOVA_TARGET": target,
                            "SETUP_KOVA_DIGEST": digest,
                            "KOVA_CACHE_DIR": tmp,
                            "RUNNER_TEMP": tmp,
                            "GITHUB_OUTPUT": str(output),
                        }

                        with patch.dict(os.environ, env), patch.object(prepare_ci_kova.subprocess, "run") as run:
                            prepare_ci_kova.main()

                        extracted, = root.glob("kova-sdk-*")
                        kova = extracted / sdk_name / compiler
                        self.assertTrue(kova.is_file())
                        version_call, build_call = run.call_args_list
                        self.assertEqual(version_call, call([kova, "--version"], check=True))
                        command, = build_call.args
                        source = command[2]
                        self.assertEqual(command, [kova, "build", source, "-o", source.with_suffix(suffix)])
                        self.assertTrue(build_call.kwargs["check"])
                        build_env = build_call.kwargs["env"]
                        for key in ("KEEL_STD_DIR", "KOVA_STD_DIR"):
                            self.assertEqual(build_env[key], str(extracted / sdk_name / "std"))
                        for key in ("KOVA_RT_LIB", "KEEL_RT_LIB"):
                            self.assertEqual(build_env[key], str(extracted / sdk_name / "lib" / rt_name))
                        self.assertEqual(build_env["KEEL_NO_CACHE"], "1")
                        self.assertEqual(build_env["KEEL_CGU_CACHE"], "0")
                        self.assertEqual(build_env["KEEL_FRONTEND_CACHE"], "0")
                        self.assertFalse(source.exists())
                        self.assertEqual(output.read_text(encoding="utf-8"), f"kova={kova.as_posix()}\n")

    def test_compile_abort_after_version_does_not_publish_compiler(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Path(tmp)
            for directory in ("bin", "lib", "std"):
                (sdk / directory).mkdir()
            kova = sdk / "bin/kova"
            kova.touch()
            (sdk / "lib/libkova_rt.a").touch()
            output = sdk / "github-output"
            env = {"SETUP_KOVA_PATH": str(kova), "GITHUB_OUTPUT": str(output)}
            failure = subprocess.CalledProcessError(-6, [kova, "build"])
            with patch.dict(os.environ, env), patch.object(subprocess, "run", side_effect=[None, failure]):
                with self.assertRaisesRegex(SystemExit, "cannot compile.*fall back to seed bootstrap"):
                    prepare_ci_kova.main()
            self.assertFalse(output.exists())

    def test_rejects_unsafe_or_malformed_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            for version in ("0.4.5/../evil", r"0.4.5-..\evil", "0.4.5-nightly..20261208", "0.4.5-01"):
                with self.subTest(version=version), patch.dict(os.environ, {
                    "SETUP_KOVA_PATH": str(Path(tmp) / "kova"),
                    "SETUP_KOVA_VERSION": version,
                    "SETUP_KOVA_TARGET": "linux-x86_64",
                    "SETUP_KOVA_DIGEST": "0" * 64,
                }, clear=True):
                    with self.assertRaisesRegex(SystemExit, "Unexpected setup-kova release metadata"):
                        prepare_ci_kova.main()
