"""Verify object reuse through the native release build command."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = Path(os.environ.get("KEELC_BIN", ROOT / "build/kova")).resolve()


@unittest.skipIf(os.name == "nt", "release CGUs are disabled for COFF")
class LiveReleaseCguCache(unittest.TestCase):
    def test_release_cold_warm_private_edit(self):
        for opt in ("--opt=2", "--release"):
            with self.subTest(opt=opt), tempfile.TemporaryDirectory() as tmp:
                work = Path(tmp)
                src = work / "src"
                src.mkdir()
                (work / "keel.mod").write_text('{ name: "release_cgus", paths: ["src"] }\n')
                main = []
                for package in ("alpha", "beta", "gamma", "delta"):
                    directory = src / package
                    directory.mkdir()
                    source = directory / f"{package}.keel"
                    helpers = [f"fn {package}_{i}() -> i64 {{ return {i} }}" for i in range(8)]
                    total = " + ".join(f"{package}_{i}()" for i in range(8))
                    source.write_text(f"package release_cgus.{package}\n" + "\n".join(helpers) +
                                      f"\npub fn {package}_total() -> i64 {{ return {total} }}\n")
                    main.append(f"import {package}")
                (src / "main.keel").write_text("\n".join(main) + "\nfn main() {\n" +
                                               "let total = alpha_total() + beta_total() + "
                                               "gamma_total() + delta_total()\n"
                                               'println(f"{total}")\n}\n')
                output = work / "program"
                env = {**os.environ, "KEEL_NOOP_FASTPATH": "0", "KEEL_CGU_CACHE": "1",
                       "KEEL_CGU_COUNT": "4", "KEEL_CACHE_DIR": str(work / "local-cache")}

                def build(**override):
                    result = subprocess.run(
                        [str(COMPILER), "build", ".", opt, "--timings", "--format=json",
                         "--global-cache-dir", str(work / "cache"), "-o", str(output)],
                        cwd=work, env={**env, **override}, capture_output=True, text=True, timeout=300,
                    )
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    return json.loads(result.stdout.splitlines()[-1])

                cold = build()
                self.assertEqual(cold["cgu_misses"], 4, cold)
                self.assertEqual(subprocess.check_output([output], text=True).strip(), "112")
                warm = build()
                self.assertEqual(warm["cgu_hits"], 4, warm)
                self.assertEqual(warm["cgu_misses"], 0, warm)

                edited = src / "alpha" / "alpha.keel"
                edited.write_text(edited.read_text().replace("return 0 }", "return 10 }"))
                incremental = build()
                self.assertEqual(incremental["cgu_hits"], 3, incremental)
                self.assertEqual(incremental["cgu_misses"], 1, incremental)
                self.assertEqual(incremental["frontend_patch_hits"], 1, incremental)
                self.assertEqual(subprocess.check_output([output], text=True).strip(), "122")
                expected = output.read_bytes()
                output.unlink()
                rebuild = build(KEEL_CGU_CACHE="0", KEEL_FRONTEND_CACHE="0")
                self.assertEqual(rebuild["cgu_misses"], 4, rebuild)
                self.assertEqual(output.read_bytes(), expected)


if __name__ == "__main__":
    unittest.main()
