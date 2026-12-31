"""Check native KPGO consumption across lowering, optimization and linking."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build/kova")).resolve()


class Consumption(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="kpgo s3 ")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.env = dict(os.environ, KOVA_CGU_COUNT="1")

    def invoke(self, *args):
        result = subprocess.run(args, cwd=self.work, env=self.env, capture_output=True,
                                text=True, timeout=270)
        self.assertEqual(result.returncode, 0, (args, result.stderr[-3000:]))
        return result.stdout

    def build(self, source, output, *flags):
        self.invoke(KOVA, "build", source, "--cpu=generic", "--global-cache-dir",
                    self.work / "cache", "-o", output, *flags)
        return self.work / output

    def train(self, source, *flags):
        self.invoke(self.build(source, "train", "--obs=train", "--pgo-profile=test.kpgo", *flags))
        self.assertEqual((self.work / "test.kpgo").read_bytes()[:6], b"KPGO\x02\x00")

    def test_link_order_and_cache(self):
        source = ROOT / "tests/pgo/use.kova"
        self.train(source)
        cache = self.work / "cache"

        def link(mode):
            app = self.build(source, "app", "--pgo-use=test.kpgo", "--pgo-layout=" + mode)
            self.invoke(app)
            records = list((cache / "m22-link").glob("*.fp"))
            self.assertEqual(len(records), 1)
            # Compare only the link key, excluding the installed file identity.
            return records[0].read_text().split("|idv1|")[0]

        plain = link("off")
        objects = set((cache / "m22-obj").rglob("*.o"))
        self.assertTrue(objects)
        ordered = link("auto")
        self.assertNotEqual(plain, ordered)
        self.assertEqual(objects, set((cache / "m22-obj").rglob("*.o")))
        self.assertEqual(ordered, link("auto"))
        order, = (cache / "kpgo-layout").glob("*.order")
        prefix = "_" if sys.platform == "darwin" else ""
        names = [prefix + "kova_fn_" + name for name in ("mix", "choose", "refill", "Report")]
        desired = [name for name in order.read_text().splitlines() if name in names]
        self.assertCountEqual(desired[:2], names[:2])
        self.assertEqual(desired[2:], names[2:])
        symbols = self.invoke("nm", "-n", self.work / "app")
        addresses = {name: int(pc, 16) for pc, name in
                     re.findall(r"^([0-9a-fA-F]+) [Tt] (\S+)$", symbols, re.M)}
        pcs = [addresses[name] for name in desired]
        self.assertEqual(pcs, sorted(set(pcs)))


if __name__ == "__main__":
    unittest.main()
