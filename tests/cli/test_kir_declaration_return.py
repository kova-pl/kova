"""The scanner returns both declaration fields without a caller-owned output slot."""

from test_direct_x86_64_pir_diff import CompilerTest


class KirDeclarationReturn(CompilerTest):
    def test_default_explicit_and_repeated_package(self):
        source = self.directory / "module.kova"
        source.write_text(r"""package test_kir_scope
import stage1.llvm_kir_parse.{lkp_parse_kir, lkp_free_module}

fn main() -> i64 {
    let defaulted = lkp_parse_kir("KIR 2\n") catch { return 1 }
    defer lkp_free_module(defaulted)
    if defaulted.package_name != "stage1_kir" { return 2 }
    let parsed = lkp_parse_kir("KIR 2\nPACKAGE \"sample\"\nFN main i64\nRET (int 42)\nENDFN\n") catch { return 3 }
    defer lkp_free_module(parsed)
    if parsed.package_name != "sample" || parsed.global_text == "" { return 4 }
    if let Ok(repeated) = lkp_parse_kir("KIR 2\nPACKAGE \"a\"\nPACKAGE \"b\"\n") {
        lkp_free_module(repeated)
        return 5
    }
    return 0
}
""", encoding="utf-8")
        self.command(self.compiler, "run", source, "--verify-llvm")
