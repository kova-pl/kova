#include <cstdint>
#include <cassert>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <string>
#include <vector>

#include "keel/driver/reduce_tool.hpp"
#include "keel/codegen/llvm_tv_and_lldb.hpp"
#include "../src/codegen/llvm_tv_and_lldb.inc"

#include <llvm/BinaryFormat/Dwarf.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/DIBuilder.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Support/LEB128.h>
#include <llvm/Support/raw_ostream.h>

namespace {

using namespace keel::driver::reduce;
using namespace keel::codegen::tv_lldb;

void test_keelc_structured_reduce_four_packages() {
    // Simulate a 4-package workspace where only 1 specific coroutine/generic interaction in `pkg_net`
    // triggers ICE code E9901, surrounded by 30+ unrelated declarations across 4 modules.
    std::vector<ReduceModuleUnit> ws;

    ReduceModuleUnit root{};
    root.module_path = "app/main.keel";
    root.is_entry_root = true;
    root.imports = {"pkg/auth.keel", "pkg/metrics.keel", "pkg/net.keel"};
    for (int i = 0; i < 8; ++i) {
        root.semantic_items.push_back(
            "fn helper_root_" + std::to_string(i) + "() -> i64 { let x = 1; let y = 2; return x + y }");
    }
    root.semantic_items.push_back("pub fn main() -> i64 { return trigger_coro_bug() }");

    ReduceModuleUnit auth{"pkg/auth.keel", false, {}, {}};
    for (int i = 0; i < 8; ++i) {
        auth.semantic_items.push_back("fn auth_noise_" + std::to_string(i) + "() -> i64 { return 42 }");
    }

    ReduceModuleUnit metrics{"pkg/metrics.keel", false, {}, {}};
    for (int i = 0; i < 8; ++i) {
        metrics.semantic_items.push_back("fn metrics_noise_" + std::to_string(i) + "() -> i64 { return 7 }");
    }

    ReduceModuleUnit net{"pkg/net.keel", false, {}, {}};
    for (int i = 0; i < 8; ++i) {
        net.semantic_items.push_back("fn net_noise_" + std::to_string(i) + "() -> i64 { return 99 }");
    }
    net.semantic_items.push_back("pub fn trigger_coro_bug() -> i64 { ICE_SEED_E9901() }");

    ws = {root, auth, metrics, net};

    const auto stats = run_keelc_structured_reduce(ws, [](const std::vector<ReduceModuleUnit>& cand) {
        bool has_main_call = false;
        bool has_bug_seed = false;
        for (const auto& m : cand) {
            for (const auto& it : m.semantic_items) {
                if (it.find("trigger_coro_bug()") != std::string::npos && it.find("main") != std::string::npos) {
                    has_main_call = true;
                }
                if (it.find("ICE_SEED_E9901") != std::string::npos) {
                    has_bug_seed = true;
                }
            }
        }
        return has_main_call && has_bug_seed;
    });

    assert(stats.initial_modules == 4);
    assert(stats.surviving_modules == 2); // Pruned `pkg/auth.keel` & `pkg/metrics.keel` completely!
    assert(stats.surviving_items == 2);   // Shrunk from 34 items down to 2 (`< 25` lines)!

    size_t line_count = 0;
    for (const char ch : stats.flattened_reproducer) {
        if (ch == '\n') ++line_count;
    }
    assert(line_count < 25);

    const auto args = build_llvm_reduce_23_args("llvm-reduce-23", "./check.sh", "cgu.bc", "min.ll");
    assert(args.size() == 5 && args[0] == "llvm-reduce-23");
}

void test_alive2_snapshot_and_dwarf5_variant_part() {
    llvm::LLVMContext ctx;
    llvm::Module mod("tv_and_dil_mod", ctx);
    mod.addModuleFlag(llvm::Module::Warning, "Dwarf Version", 5);
    mod.addModuleFlag(llvm::Module::Warning, "Debug Info Version", llvm::DEBUG_METADATA_VERSION);

    llvm::DIBuilder dib(mod);
    llvm::DIFile* di_file = dib.createFile("src/http.keel", ".");
    llvm::DICompileUnit* cu = dib.createCompileUnit(
        llvm::dwarf::DW_LANG_C99, di_file, "keelc-0.3", false, "", 0);

    llvm::DIType* i64_di = dib.createBasicType("i64", 64, llvm::dwarf::DW_ATE_signed);
    llvm::DICompositeType* res_di = create_dil_friendly_result_dwarf_type(
        dib, cu, di_file, 12, "keel::Result<i64, i64>", i64_di, i64_di, 128, 64);
    assert(res_di != nullptr);

    // Emit `.lldbformatters` section global and verify v2 binary header!
    llvm::GlobalVariable* fmt_gv = emit_lldb_formatters_section_global(mod, "x86_64-unknown-linux-gnu");
    assert(fmt_gv != nullptr && fmt_gv->getSection() == ".lldbformatters");

    const auto blob = build_keel_lldb_formatters_v2_blob();
    assert(!blob.empty() && blob[0] == 0x02); // Version 2 magic
    unsigned uleb_len = 0;
    const uint64_t first_rec_len = llvm::decodeULEB128(blob.data() + 1, &uleb_len);
    assert(first_rec_len > 0 && 1 + uleb_len + first_rec_len <= blob.size());

    // Emit a function, transform it, and dump Alive2 before/after snapshots.
    auto* i32_ty = llvm::Type::getInt32Ty(ctx);
    auto* fn = llvm::Function::Create(
        llvm::FunctionType::get(i32_ty, {i32_ty}, false),
        llvm::Function::ExternalLinkage, "prove_int_demo", mod);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", fn);
        llvm::IRBuilder<> b(entry);
        b.CreateRet(b.CreateAdd(fn->getArg(0), b.getInt32(0)));
    }
    const std::string pre_ir = capture_single_function_ir(*fn);
    // Simulate pass simplifying `x + 0` -> `x`
    fn->getEntryBlock().front().replaceAllUsesWith(fn->getArg(0));
    fn->getEntryBlock().front().eraseFromParent();

    dib.finalize();
    assert(!llvm::verifyModule(mod, &llvm::errs()));

    std::string full_ir;
    llvm::raw_string_ostream os(full_ir);
    mod.print(os, nullptr);
    assert(full_ir.find("DW_TAG_variant_part") != std::string::npos);

    const auto tmp_dir = std::filesystem::temp_directory_path() / "keel_rfc0017_tv_test";
    const auto snap = dump_alive2_pass_snapshot(tmp_dir, "ProveIntegerChecksPass", *fn, pre_ir);
    assert(snap.has_value());
    assert(std::filesystem::exists(snap->before_ll_path));
    assert(std::filesystem::exists(snap->after_ll_path));
    assert(snap->alive_tv_command[0] == "alive-tv");
    std::filesystem::remove_all(tmp_dir);

    assert(virtualize_split_dwarf_dwo_path("/work/repo", "/work/repo/build/cgu_0.dwo") ==
           "build/cgu_0.dwo");
}

void test_german_string_and_mcp_sensitive_redaction() {
    // 1. Short 5-byte inline SSO string (`len == 5 <= 15`, byte 15 `< KEEL_STR_TAG_STATIC`).
    keel_str_t short_s{};
    std::memcpy(short_s.u.sso.buf, "hello", 5);
    reinterpret_cast<uint8_t*>(&short_s)[15] = 5; // SSO tag = 0x00 | len 5
    assert(format_keel_german_string_preview(short_s) == "\"hello\" (len=5, inline)");

    // 2. Long 64-byte heap/static string (`len == 64`, byte 15 = `KEEL_STR_TAG_ISLAND`).
    const std::string long_payload(64, 'k');
    keel_str_t heap_s{};
    heap_s.u.view.ptr = reinterpret_cast<const uint8_t*>(long_payload.data());
    heap_s.u.view.len = 64;
    reinterpret_cast<uint8_t*>(&heap_s)[15] = KEEL_STR_TAG_ISLAND;
    assert(format_keel_german_string_preview(heap_s, 16) ==
           "\"kkkkkkkkkkkkkkkk...\" (len=64, heap)");

    // 3. Option (`OPT_REF`), Result, and SlotMap previews.
    assert(format_keel_option_ref_preview(0, "") == "None");
    assert(format_keel_option_ref_preview(0x7fff1000ULL, "Order#42") == "Some(Order#42)");
    assert(format_keel_result_preview(0, "200", 0, "") == "Result::Ok(200)");
    assert(format_keel_result_preview(1, "", 503, "overload") ==
           "Result::Err(code=503, msg=\"overload\")");
    assert(format_keel_slotmap_entry_preview(4, 3, true, "Conn") == "[4 @ gen=3]: Conn");

    // 4. Read-only LLDB MCP command whitelist & `@sensitive` automatic redaction.
    assert(is_allowed_readonly_lldb_mcp_command("frame variable req"));
    assert(!is_allowed_readonly_lldb_mcp_command("memory write 0x1000 0x00"));
    assert(!is_allowed_readonly_lldb_mcp_command("process launch --shell"));

    FailureInspectionFrame frame{};
    frame.function_symbol = "auth::verify_token";
    frame.virtual_file_line = "src/auth.keel:48";
    frame.arena_watermark_bytes = 4096;
    frame.mut_island_live_objects = 3;
    frame.locals = {
        {"user_id", "i64", "1001", false},
        {"api_key", "SecretBytes", "sk-live-secret-999", false},
        {"password_hash", "@sensitive String", "argon2id$xyz", true}
    };
    const std::string json = render_sanitized_failure_inspection_json("auth_test", frame);
    assert(json.find("1001") != std::string::npos);
    assert(json.find("sk-live-secret-999") == std::string::npos);
    assert(json.find("argon2id$xyz") == std::string::npos);
    assert(json.find("<redacted:@sensitive>") != std::string::npos);
}

} // namespace

int main() {
    test_keelc_structured_reduce_four_packages();
    test_alive2_snapshot_and_dwarf5_variant_part();
    test_german_string_and_mcp_sensitive_redaction();
    std::cout << "[RFC-0017] all keelc reduce, Alive2 TV, DWARF 5 DIL, and LLDB formatter/MCP tests passed.\n";
    return 0;
}
