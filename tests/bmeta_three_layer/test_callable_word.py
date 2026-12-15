"""Run the compiler's pure callable-word operations without bootstrapping Stage-1."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


class CallableWord(unittest.TestCase):
    def test_call_returned_from_local_arena(self):
        program = """import std.mem
fn identity(cb: CALLBACK) -> CALLBACK { return cb }
fn probe(cb: CALLBACK) -> CALLBACK {
    let arena = ArenaMgr.create(ByteSize.b(4096))
    defer arena.destroy()
    with (mem: arena) { return identity(cb) }
}
"""
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory, "escape.kova")
            for abi in ('extern "C" ', ''):
                with self.subTest(abi=abi):
                    source.write_text(program.replace("CALLBACK", abi + "fn() -> i64"))
                    result = subprocess.run([os.environ.get("KOVA_BIN", ROOT / "build/kova"), "check", source],
                                            capture_output=True, text=True, timeout=240)
                    self.assertEqual(result.returncode, 0 if abi else 1, result.stderr)
                    if not abi:
                        self.assertIn("E0707", result.stderr)

    def test_effects_c_and_scoped_mut_are_independent(self):
        fragments = []
        for module, names in {
            "state_core": ("FN_ABI_EXTERN_C", "DECL_NO_BLOCK", "DECL_NO_PANIC",
                           "has_decl_flag", "declared_effect_mask", "effect_flags", "effect_superset"),
            "state_types": ("callable_carries_environment",),
            "aggregates_parse": ("SCOPED_MUT_INFER_RETURN", "scoped_mut_word", "scoped_mut_unpack"),
        }.items():
            source = (ROOT / "compiler" / (module + ".kova")).read_text()
            for name in names:
                pattern = rf"^const {name}:[^\n]+" if name.isupper() else rf"^fn {name}\(.*?^}}"
                fragments.append(re.search(pattern, source, re.M | re.S).group())
        fragments.append("""
fn main() -> i64 {
    assert_eq(FN_ABI_EXTERN_C, 32768)
    for effects in 0..32 {
        // Arena escape classification includes both states of no_block (bit 3).
        assert(callable_carries_environment(effects))
        assert(!callable_carries_environment(effects | FN_ABI_EXTERN_C))
        assert_eq(declared_effect_mask(effect_flags(effects)), effects)
        assert_eq(effects & SCOPED_MUT_INFER_RETURN, 0)
        for slot in 0..55 {
            let mask = 1 << slot
            let word = effects | scoped_mut_word(mask)
            assert_eq(word & FN_ABI_EXTERN_C, 0)
            assert_eq(scoped_mut_unpack(word | FN_ABI_EXTERN_C), mask)
            assert_eq(word & 31, effects)
        }
        for required in 0..32 {
            assert(effect_superset(effects, required) == ((effects & required) == required))
        }
    }
    return 0
}
""")
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, "word.kova")
            source.write_text("\n".join(fragments))
            subprocess.run([os.environ.get("KOVA_BIN", ROOT / "build/kova"), "run", source],
                           check=True, timeout=240)


if __name__ == "__main__":
    unittest.main()
