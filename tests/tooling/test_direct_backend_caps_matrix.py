"""Check the CBPIR wire numbering and all three backend classifications."""
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]
COMPILER = ROOT / "compiler"


class DirectCapabilities(unittest.TestCase):
    def test_matrix(self):
        wire = (COMPILER / "pir/cbpir_format.kova").read_text()
        constants = re.findall(r"^pub const CBPIR_OP_(\w+): u16 = (\d+)$", wire, re.M)
        count = int(dict(constants)["COUNT"])
        names = {int(i): name for name, i in constants if name != "COUNT"}
        self.assertEqual(len(constants), count + 1)
        self.assertEqual(set(names), set(range(count)))

        source = (COMPILER / "direct_common/direct_caps.kova").read_text()
        cell = r"Capability\.(Lower|Expand|Fallback|Reject)"
        rows = re.findall(
            rf"^\s*(\d+) => caps\({cell}, {cell}, {cell}\), // (\w+)$", source, re.M
        )
        self.assertEqual(len(rows), count)
        self.assertEqual({int(i): name for i, *_, name in rows}, names)
        caps = {name: (llvm, arm, x64) for _, llvm, arm, x64, name in rows}
        self.assertEqual(caps["SIMD"], ("Lower", "Fallback", "Fallback"))
        self.assertEqual(caps["ADD"], ("Lower", "Lower", "Lower"))

    def test_preflight_precedes_body_lowering(self):
        for path, driver, body in (
            ("direct_aarch64/arm64_lower", "lower_unit", "lower_pod"),
            ("direct_x86_64/x64_lower", "x64_lower_unit_with_abi", "x64_lower_func_body_full"),
            ("direct_x86_64/x64_lower", "x64_emit_unit", "win64_lower"),
        ):
            source = (COMPILER / (path + ".kova")).read_text()
            code = source.split(f"fn {driver}(", 1)[1]
            self.assertLess(code.index("direct_check_unit_capabilities("), code.index(body + "("))


if __name__ == "__main__":
    unittest.main()
