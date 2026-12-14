"""Run compiler-importing test fixtures in a staged Stage-0 distribution."""

import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile

from stage_stage1_test_harness import ROOT, seed_compiler_source, stage_fixture, stage_whitebox


def main():
    compiler = Path(sys.argv[1]).resolve()
    fixture = Path(sys.argv[2]).resolve()
    with tempfile.TemporaryDirectory(prefix="kova-stage0-whitebox-") as directory:
        root = Path(directory) / "sources"
        staged_compiler, env = stage_whitebox(compiler, root)
        entry = stage_fixture(root, fixture)
        # The bootstrap atomic shim omits the pure model used by observation tests.
        # Copy its definitions from the checkout, keeping production runtime untouched.
        atomic = (ROOT / "runtime" / "atomic.kova").read_text(encoding="utf-8")
        cell = atomic[atomic.index("@repr(.c)\n@align(8)\npub struct AtomicU64"):atomic.index("@repr(.c)\npub struct AtomicUsize")]
        result = atomic[atomic.index("@repr(.c)\npub struct CmpXchgU64Result"):atomic.index("@pure\n@no_alloc\n@no_suspend\npub fn memory_order_code")]
        model = atomic[atomic.index("@pure\n@no_alloc\n@no_suspend\npub fn model_claim_hit_budget"):]
        with (root / "runtime" / "atomic.kova").open("a", encoding="utf-8") as output:
            output.write("\n" + cell + result + model)
        models = root / "tests" / "models"
        shutil.copytree(ROOT / "tests" / "models", models)
        for path in models.rglob("*.kova"):
            path.write_text(seed_compiler_source(path.name, path.read_text(encoding="utf-8")), encoding="utf-8")
        environment = dict(os.environ, **env, KEEL_SOURCE_ROOT=str(root))
        return subprocess.run([str(staged_compiler), "test", str(entry), *sys.argv[3:]],
                              env=environment, cwd=ROOT).returncode


if __name__ == "__main__":
    sys.exit(main())
