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
        self.assertEqual(caps["MEM_OP"], ("Expand", "Expand", "Fallback"))

        # Unified x86-64 has no MEM_OP handler, matching Capability.Fallback above.
        unified_body = (COMPILER / "direct_x86_64/x64_lower_body.kova").read_text()
        unified_ops = (COMPILER / "direct_x86_64/x64_lower_ops.kova").read_text()
        self.assertNotIn("CBPIR_OP_MEM_OP", unified_body)
        self.assertNotIn("CBPIR_OP_MEM_OP", unified_ops)

    def test_legacy_win64_caps_exclude_missing_opcodes(self):
        wire = (COMPILER / "pir/cbpir_format.kova").read_text()
        op_ids = {
            name: int(i)
            for name, i in re.findall(r"^pub const CBPIR_OP_(\w+): u16 = (\d+)$", wire, re.M)
            if name != "COUNT"
        }
        legacy_src = (COMPILER / "direct_x86_64/win64_body.kova").read_text()
        legacy_ops = set(re.findall(r"CBPIR_OP_([A-Z0-9_]+)", legacy_src))
        unified_src = (
            (COMPILER / "direct_x86_64/x64_lower_body.kova").read_text()
            + (COMPILER / "direct_x86_64/x64_lower_ops.kova").read_text()
        )
        unified_ops = set(re.findall(r"CBPIR_OP_([A-Z0-9_]+)", unified_src))
        missing_in_legacy = {op_ids[n] for n in (unified_ops - legacy_ops) if n in op_ids}

        caps_src = (COMPILER / "direct_common/direct_caps.kova").read_text()
        legacy_fn = caps_src.split("pub fn direct_legacy_win64_capability(", 1)[1].split("\n}", 1)[0]
        blocked = {int(x) for x in re.findall(r"\b(\d+)\b", legacy_fn.split("=> Capability.Fallback", 1)[0])}

        for name in ("FOR", "BREAK", "CONTINUE", "DEFER"):
            self.assertIn(op_ids[name], blocked, name)
        self.assertTrue(
            missing_in_legacy.issubset(blocked),
            f"missing legacy Win64 fallback opcodes: {sorted(missing_in_legacy - blocked)}",
        )

    def test_preflight_precedes_body_lowering(self):
        for path, driver, guard, body in (
            ("direct_aarch64/arm64_lower", "lower_unit", "direct_check_unit_capabilities(", "lower_pod"),
            ("direct_x86_64/x64_lower", "x64_lower_unit_with_abi", "direct_check_unit_capabilities(", "x64_lower_func_body_full"),
            ("direct_x86_64/x64_lower", "x64_emit_unit", "direct_check_legacy_win64_capabilities(", "win64_lower"),
        ):
            source = (COMPILER / (path + ".kova")).read_text()
            code = source.split(f"fn {driver}(", 1)[1]
            self.assertLess(code.index(guard), code.index(body + "("))


if __name__ == "__main__":
    unittest.main()
