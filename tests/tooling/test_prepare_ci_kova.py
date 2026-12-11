"""Exercise SDK extraction from the setup-kova archive cache."""

import hashlib
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from scripts import prepare_ci_kova


class PrepareCiKovaTests(unittest.TestCase):
    def test_extracts_stable_and_prerelease_sdks(self):
        for version in ("0.4.3", "0.4.5-nightly.20261208", "0.4.5-nightly.202612091435"):
            for target, archive_format, extension, suffix in (
                ("linux-x86_64", "gztar", "tar.gz", ""),
                ("windows-x86_64", "zip", "zip", ".exe"),
            ):
                with self.subTest(version=version, target=target), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    sdk_name = f"kova-v{version}-{target}"
                    sdk = root / sdk_name
                    compiler = Path("bin") / f"kova{suffix}"
                    for file in (compiler, Path("lib/libkeel_rt.a"), Path("std/core.kova")):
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
                    run.assert_called_once_with([kova, "--version"], check=True)
                    self.assertEqual(output.read_text(encoding="utf-8"), f"kova={kova.as_posix()}\n")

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
