#include <cstdint>
#include <algorithm>
#include <cassert>
#include <iostream>
#include <string>
#include <thread>
#include <vector>

#include "keel/ir/generic_coalesce.hpp"
#include "../src/codegen/llvm_generic_icf.inc"

#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Support/raw_ostream.h>

namespace {

using namespace keel::ir::coalesce;
using namespace keel::codegen::icf;

AbiTypeLayoutDesc make_ptr_layout(AbiRegClass cls, bool nonnull_niche = false) {
    AbiTypeLayoutDesc d{};
    d.byte_size = 8;
    d.byte_align = 8;
    d.reg_class = cls;
    d.has_niche_zero = nonnull_niche;
    return d;
}

AbiTypeLayoutDesc make_int_layout(uint32_t bytes) {
    AbiTypeLayoutDesc d{};
    d.byte_size = bytes;
    d.byte_align = bytes;
    d.reg_class = AbiRegClass::IntScalar;
    return d;
}

void test_generic_equivalence_and_niche_reflection_safety() {
    std::vector<GenericKirFunctionInput> fns;

    // 1. `Vec[*User]::len` and `Vec[*Order]::len`: identical ABI layout & normalized body -> MUST coalesce!
    GenericKirFunctionInput vec_user{};
    vec_user.symbol = "keel_gen_Vec_PtrUser_len";
    vec_user.is_generic_instantiation = true;
    vec_user.return_layout = make_int_layout(8);
    vec_user.param_layouts = {make_ptr_layout(AbiRegClass::OpaquePtrReadOnly)};
    vec_user.normalized_body_ops = "gep.field1 %0; load.i64 %1; ret %2";

    GenericKirFunctionInput vec_order = vec_user;
    vec_order.symbol = "keel_gen_Vec_PtrOrder_len";

    // 2. `Option[NonNullPtr]` vs `Option[RawUsize]`: same 8B size, DIFFERENT `has_niche_zero` -> MUST NOT coalesce!
    GenericKirFunctionInput opt_nonnull{};
    opt_nonnull.symbol = "keel_gen_Option_NonNullUser_is_some";
    opt_nonnull.is_generic_instantiation = true;
    opt_nonnull.return_layout = make_int_layout(1);
    opt_nonnull.param_layouts = {make_ptr_layout(AbiRegClass::OpaquePtrReadOnly, /*nonnull_niche=*/true)};
    opt_nonnull.normalized_body_ops = "icmp.ne.zero %0; ret %1";

    GenericKirFunctionInput opt_raw = opt_nonnull;
    opt_raw.symbol = "keel_gen_Option_RawPtr_is_some";
    opt_raw.param_layouts = {make_ptr_layout(AbiRegClass::OpaquePtrReadOnly, /*nonnull_niche=*/false)};

    // 3. `type_name[*User]()` vs `type_name[*Order]()`: carries surface reflection constant -> MUST NOT coalesce!
    GenericKirFunctionInput refl_user = vec_user;
    refl_user.symbol = "keel_gen_debug_name_PtrUser";
    refl_user.surface_type_constants = {"*app::User"};

    GenericKirFunctionInput refl_order = vec_user;
    refl_order.symbol = "keel_gen_debug_name_PtrOrder";
    refl_order.surface_type_constants = {"*app::Order"};

    fns = {vec_user, vec_order, opt_nonnull, opt_raw, refl_user, refl_order};
    const auto decisions = run_generic_equivalence_coalescer(fns);
    assert(decisions.size() == 6);

    // Vec[*User] and Vec[*Order] share one `__keel_coalesced_*` representative!
    assert(decisions[0].target_representative == decisions[1].target_representative);
    assert(decisions[0].target_representative.starts_with("__keel_coalesced_"));
    assert(decisions[0].action == CoalesceActionKind::EmitRepresentative ||
           decisions[1].action == CoalesceActionKind::EmitRepresentative);
    assert(decisions[0].action == CoalesceActionKind::RewriteDirectToRep ||
           decisions[1].action == CoalesceActionKind::RewriteDirectToRep);

    // Niche mismatch & reflection constants stay strictly isolated!
    assert(decisions[2].fingerprint_blake3_128 != decisions[3].fingerprint_blake3_128);
    assert(decisions[2].action == CoalesceActionKind::KeepStandalone);
    assert(decisions[4].fingerprint_blake3_128 != decisions[5].fingerprint_blake3_128);
    assert(decisions[4].action == CoalesceActionKind::KeepStandalone);
}

void test_tarjan_scc_mutual_recursion_and_musttail_thunk() {
    // Mutually recursive generic pair: `visit_a[*T] <-> visit_b[*T]` instantiated for `*User` and `*Order`
    // where `visit_a[*Order]` has its address taken (`fn_ptr_a != fn_ptr_b`).
    GenericKirFunctionInput ua{};
    ua.symbol = "visit_a_PtrUser";
    ua.is_generic_instantiation = true;
    ua.return_layout = make_int_layout(8);
    ua.param_layouts = {make_ptr_layout(AbiRegClass::OpaquePtrReadOnly)};
    ua.normalized_body_ops = "branch.zero %0; call @0; ret";
    ua.direct_callees = {"visit_b_PtrUser"};

    GenericKirFunctionInput ub = ua;
    ub.symbol = "visit_b_PtrUser";
    ub.direct_callees = {"visit_a_PtrUser"};

    GenericKirFunctionInput oa = ua;
    oa.symbol = "visit_a_PtrOrder";
    oa.address_taken = true;
    oa.direct_callees = {"visit_b_PtrOrder"};

    GenericKirFunctionInput ob = ub;
    ob.symbol = "visit_b_PtrOrder";
    ob.direct_callees = {"visit_a_PtrOrder"};

    const auto decisions = run_generic_equivalence_coalescer({ua, ub, oa, ob});
    // `visit_a_PtrUser` and `visit_a_PtrOrder` converge to identical SCC fixed-point fingerprint!
    assert(decisions[0].fingerprint_blake3_128 == decisions[2].fingerprint_blake3_128);
    assert(decisions[1].fingerprint_blake3_128 == decisions[3].fingerprint_blake3_128);
    // Because `visit_a_PtrOrder` is `address_taken` and sorts lexicographically before `visit_a_PtrUser`:
    // check that an address-taken duplicate emits a `musttail` thunk rather than losing symbol identity!
    GenericKirFunctionInput oc = oa;
    oc.symbol = "visit_a_PtrZeta"; // Lexicographically after `PtrUser`, with `address_taken = true`
    oc.direct_callees = {"visit_b_PtrOrder"};
    const auto decisions2 = run_generic_equivalence_coalescer({ua, ub, oc, ob});
    assert(decisions2[2].action == CoalesceActionKind::EmitMustTailThunk);
    assert(!decisions2[2].mark_unnamed_addr);

    // Emit actual LLVM 23 IR for representative + `musttail` thunk and verify via `llvm::verifyModule`.
    llvm::LLVMContext ctx;
    llvm::Module mod("gec_musttail_ir", ctx);
    llvm::Type* ptr_ty = llvm::PointerType::get(ctx, 0);
    llvm::Type* i64_ty = llvm::Type::getInt64Ty(ctx);
    auto* rep_fn = llvm::Function::Create(
        llvm::FunctionType::get(i64_ty, {ptr_ty}, false),
        llvm::Function::InternalLinkage,
        decisions2[0].target_representative,
        mod);
    mark_unnamed_addr_if_safe(*rep_fn, /*address_taken=*/false);
    {
        llvm::BasicBlock* entry = llvm::BasicBlock::Create(ctx, "entry", rep_fn);
        llvm::IRBuilder<> b(entry);
        b.CreateRet(b.CreatePtrToInt(rep_fn->getArg(0), i64_ty));
    }

    llvm::Function* thunk_fn = emit_musttail_generic_thunk(mod, "visit_a_PtrZeta", *rep_fn);
    assert(thunk_fn != nullptr);
    assert(!llvm::verifyModule(mod, &llvm::errs()));
    assert(rep_fn->hasGlobalUnnamedAddr());
    assert(!thunk_fn->hasGlobalUnnamedAddr());

    std::string ir;
    llvm::raw_string_ostream os(ir);
    thunk_fn->print(os);
    assert(ir.find("musttail call i64 @__keel_coalesced_") != std::string::npos);
}

void test_icf_flags_and_crash_symbol_disambiguation() {
    std::vector<std::string> elf_flags, macho_flags, coff_flags, wasm_flags;
    append_safe_icf_lld_flags(LinkerFlavor::ELF, true, elf_flags);
    append_safe_icf_lld_flags(LinkerFlavor::MachO, true, macho_flags);
    append_safe_icf_lld_flags(LinkerFlavor::COFF, true, coff_flags);
    append_safe_icf_lld_flags(LinkerFlavor::Wasm, true, wasm_flags);
    assert(elf_flags.size() == 1 && elf_flags[0] == "--icf=safe");
    assert(macho_flags.size() == 1 && macho_flags[0] == "-icf=safe");
    assert(coff_flags.size() == 1 && coff_flags[0] == "/OPT:ICF");
    assert(wasm_flags.size() == 1 && wasm_flags[0] == "--icf=safe");

    // Crash Packet v2 static call-edge disambiguation test.
    std::vector<MergedSymbolRangeEntry> ranges = {
        {0x401000, 0x401048, "__keel_coalesced_vec_push",
         {"Vec[*User]::push", "Vec[*Order]::push", "Vec[*Invoice]::push"}}
    };
    std::unordered_map<std::string, std::vector<std::string>> call_edges = {
        {"OrderService::submit", {"Arena::alloc", "Vec[*Order]::push"}},
        {"UserService::signup", {"Vec[*User]::push"}}
    };
    assert(disambiguate_merged_symbol(0x401018, "OrderService::submit", ranges, call_edges) ==
           "Vec[*Order]::push");
    assert(disambiguate_merged_symbol(0x401018, "UserService::signup", ranges, call_edges) ==
           "Vec[*User]::push");

    // Coroutine `-O0` debug-info fast path check.
    assert(select_coro_helper_debug_emission(true, 0, true, false) ==
           llvm::DICompileUnit::LineTablesOnly);
    assert(select_coro_helper_debug_emission(true, 0, true, true) ==
           llvm::DICompileUnit::FullDebug);
}

std::string run_parallel_cgu_build_simulation(
    const std::vector<GenericKirFunctionInput>& mod_fns,
    uint32_t jobs) {
    const auto plans = partition_module_cgus(mod_fns, "x86_64-linux-gnu-abi1", 2, /*threshold=*/4000);
    assert(plans.size() >= 2 && plans.size() <= 16);

    std::vector<std::string> cgu_object_digests(plans.size());
    RssBudgetSemaphore sem(/*total_rss_budget_bytes=*/2ULL * 1024 * 1024 * 1024,
                           /*per_worker_estimate_bytes=*/256ULL * 1024 * 1024,
                           jobs);

    std::vector<std::thread> workers;
    workers.reserve(plans.size());
    for (size_t i = 0; i < plans.size(); ++i) {
        workers.emplace_back([&, i]() {
            sem.acquire();
            // Each CGU compiles inside its own isolated `llvm::LLVMContext` with deterministic IR output!
            llvm::LLVMContext isolated_ctx;
            llvm::Module cgu_mod("cgu_" + std::to_string(i), isolated_ctx);
            auto* i64_ty = llvm::Type::getInt64Ty(isolated_ctx);
            for (const auto& sym : plans[i].ordered_symbols) {
                auto* f = llvm::Function::Create(
                    llvm::FunctionType::get(i64_ty, {i64_ty}, false),
                    llvm::Function::ExternalLinkage, sym, cgu_mod);
                llvm::BasicBlock* bb = llvm::BasicBlock::Create(isolated_ctx, "entry", f);
                llvm::IRBuilder<> b(bb);
                b.CreateRet(b.CreateAdd(f->getArg(0), b.getInt64(static_cast<uint64_t>(i) + 1), "", true, true));
            }
            std::string ir_bytes;
            llvm::raw_string_ostream os(ir_bytes);
            cgu_mod.print(os, nullptr);
            os.flush();
            cgu_object_digests[i] = keel::build::blake3_hex(plans[i].cgu_cas_key_blake3 + "|" + ir_bytes);
            sem.release();
        });
    }
    for (auto& t : workers) {
        t.join();
    }

    std::string combined;
    for (const auto& d : cgu_object_digests) {
        combined += d + "\n";
    }
    return keel::build::blake3_hex(combined);
}

void test_parallel_cgu_determinism_across_jobs() {
    std::vector<GenericKirFunctionInput> big_pkg;
    big_pkg.reserve(40);
    for (int i = 0; i < 40; ++i) {
        GenericKirFunctionInput fn{};
        fn.symbol = "keel_parser_rule_" + std::to_string(100 + i);
        fn.kir_instruction_count = 350; // 40 * 350 = 14,000 KIR instructions (> 4,000 threshold)
        if (i > 0) {
            fn.direct_callees.push_back("keel_parser_rule_" + std::to_string(100 + (i - 1)));
        }
        big_pkg.push_back(std::move(fn));
    }

    const std::string baseline_digest = run_parallel_cgu_build_simulation(big_pkg, 1);
    for (uint32_t jobs : {1u, 4u, 16u}) {
        for (int round = 0; round < 5; ++round) {
            const std::string d = run_parallel_cgu_build_simulation(big_pkg, jobs);
            assert(d == baseline_digest);
        }
    }
}

} // namespace

int main() {
    test_generic_equivalence_and_niche_reflection_safety();
    test_tarjan_scc_mutual_recursion_and_musttail_thunk();
    test_icf_flags_and_crash_symbol_disambiguation();
    test_parallel_cgu_determinism_across_jobs();
    std::cout << "[RFC-0015] all GEC, safe-thunk ICF, symbol disambiguation, and parallel CGU tests passed.\n";
    return 0;
}
