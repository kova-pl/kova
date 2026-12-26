from pathlib import Path
import unittest


PIR = Path(__file__).resolve().parents[2] / 'compiler' / 'pir'


class StorageContract(unittest.TestCase):
    def test_dead_only_after_temporary_cleanup(self):
        lines = (PIR / 'hir_to_cbpir_stmt.kova').read_text(encoding='utf8').splitlines()
        markers = [index for index, line in enumerate(lines)
                   if 'emit_stmt(CBPIR_OP_NOP, CBPIR_IF_AUX_A' in line]
        self.assertTrue(markers)
        for index in markers:
            self.assertIn('h2c_emit_drop_insts(mut ctx, pb, tmp_val,', lines[index - 1])
            self.assertIn('tmp_val, CBPIR_NONE, CBPIR_NONE', lines[index])


if __name__ == '__main__':
    unittest.main()
