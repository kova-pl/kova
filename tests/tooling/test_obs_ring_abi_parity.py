# verify_cmd: python3 -B -m unittest -v tests/tooling/test_obs_ring_abi_parity.py tests/tooling/test_obs_zero_cost_asm_gate.py && python3 -B scripts/ci_obs_zero_cost_asm_gate.py && git diff --check

import subprocess
import tempfile
import unittest
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
HEADER = ROOT / "runtime/abi/include/kova/runtime/kova_obs_ring.h"
RING_CORE = ROOT / "runtime/obs/ring_core.kova"


class ObservationRingAbiParityTests(unittest.TestCase):
    def compile_c11(self, source, includes=("runtime/abi/include",)):
        with tempfile.TemporaryDirectory() as directory:
            source_path = Path(directory) / "layout.c"
            binary_path = Path(directory) / "layout"
            source_path.write_text(source)
            include_args = [item for include in includes for item in ("-I", str(ROOT / include))]
            subprocess.run(
                ["cc", "-std=c11", "-Wall", "-Werror", *include_args,
                 str(source_path), "-o", str(binary_path)],
                check=True,
                cwd=ROOT,
            )

    def test_slot_layout_compiles_with_c11(self):
        self.compile_c11("#include <kova/runtime/kova_obs_ring.h>\nint main(void) { return 0; }\n")

    def test_site_ids_preserve_rt_obs_stub_numbering(self):
        source = """
        #include <kova/runtime/kova_obs_ring.h>
        #include <kova/runtime/rt_obs_stub.h>
        _Static_assert((int)KOVA_OBS_SITE_ISLAND_CREATE == (int)KEEL_OBS_ISLAND_CREATE, "site 1");
        _Static_assert((int)KOVA_OBS_SITE_TASK_PARK == (int)KEEL_OBS_TASK_PARK, "site 11");
        _Static_assert((int)KOVA_OBS_SITE_IO_ORPHAN_CQE == (int)KEEL_OBS_IO_ORPHAN_CQE, "site 28");
        _Static_assert(KOVA_OBS_SITE_TASK_UNPARK == 29, "site 29");
        _Static_assert(KOVA_OBS_SITE_ARENA_BLOAT_RETIRE == 36, "site 36");
        int main(void) { return 0; }
        """
        self.compile_c11(source)

    def test_legacy_kova_obs_record_remains_a_32_byte_compatibility_record(self):
        source = """
        #include <kova/runtime/kova_obs.h>
        _Static_assert(sizeof(kova_obs_record_t) == 32, "legacy record size");
        _Static_assert(_Alignof(kova_obs_record_t) == 8, "legacy record alignment");
        _Static_assert(sizeof(kova_obs_ring_header_t) == 128, "legacy header size");
        int main(void) { return 0; }
        """
        self.compile_c11(source)

    def test_pure_kova_ring_dimensions_match_v1_contract(self):
        source = RING_CORE.read_text()
        self.assertEqual(re.search(r"pub const RECORD_BYTES: u32 = (\d+)", source).group(1), "32")
        self.assertEqual(re.search(r"pub const HEADER_BYTES: u32 = (\d+)", source).group(1), "128")
        self.assertEqual(re.search(r"pub const DEFAULT_SLOTS: u32 = (\d+)", source).group(1), "4096")
        self.assertEqual(re.search(r"pub const MAX_SLOTS: u32 = (\d+)", source).group(1), "16384")
        self.assertEqual(re.search(r"pub const MAX_TOTAL_BYTES: u32 = (\d+)", source).group(1), "4194304")
        fields = re.search(r"pub struct SlotV1 \{(.*?)\n\}", source, re.DOTALL).group(1)
        self.assertEqual(re.findall(r"pub (\w+): (\w+)", fields), [
            ("mono_ns", "u64"), ("task_id", "u64"), ("arg0", "u64"),
            ("arg1", "u32"), ("site_id", "u16"), ("kind", "u8"), ("aux", "u8"),
        ])


if __name__ == "__main__":
    unittest.main()
