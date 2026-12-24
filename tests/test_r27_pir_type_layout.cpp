#include "pir_lower_internal.h"

#include <llvm/IR/DataLayout.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>

#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <limits>
#include <string>
#include <string_view>
#include <vector>

namespace {

using namespace kova::cbpir;
using namespace kova::pir;

constexpr const char* kX86_64DataLayout =
    "e-m:e-p270:32:32-p271:32:32-p272:64:64-i64:64-i128:128-f80:128-n8:16:32:64-S128";

int g_failures = 0;

void fail_msg(const std::string& msg) {
    std::cerr << "FAIL: " << msg << "\n";
    ++g_failures;
}

#define CHECK(cond, msg)                                                                           \
    do {                                                                                           \
        if (!(cond)) {                                                                             \
            fail_msg(std::string(__func__) + ":" + std::to_string(__LINE__) + ": " + (msg));      \
            return;                                                                                \
        }                                                                                          \
    } while (0)

struct TestCbpirBuilder {
    CbpirHeader header{};
    std::string strtab;
    std::vector<CbpirSym> syms;
    std::vector<CbpirType> types;
    std::vector<CbpirField> fields;
    std::vector<CbpirConst> consts;

    uint32_t add_sym(std::string_view s) {
        const uint32_t off = static_cast<uint32_t>(strtab.size());
        strtab.append(s.data(), s.size());
        strtab.push_back('\0');
        CbpirSym sym{};
        sym.str_off = off;
        sym.str_len = static_cast<uint32_t>(s.size());
        sym.hash = 0u;
        syms.push_back(sym);
        return static_cast<uint32_t>(syms.size() - 1u);
    }

    uint32_t add_prim(CbpirTypeKind kind) {
        CbpirType t{};
        t.kind = static_cast<uint8_t>(kind);
        t.name_sym = CBPIR_NONE;
        t.pkg_fp_sym = CBPIR_NONE;
        t.first = CBPIR_NONE;
        t.second = CBPIR_NONE;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }

    uint32_t add_u64_const(uint64_t val, uint32_t i64_tid) {
        CbpirConst c{};
        c.bits_or_off = val;
        c.len_or_hi = CBPIR_CONST_INT;
        c.type_id = i64_tid;
        consts.push_back(c);
        return static_cast<uint32_t>(consts.size() - 1u);
    }

    uint32_t add_array(uint32_t elem_tid, uint32_t len_cid) {
        CbpirType t{};
        t.kind = CBPIR_TY_ARRAY;
        t.name_sym = CBPIR_NONE;
        t.pkg_fp_sym = CBPIR_NONE;
        t.first = elem_tid;
        t.second = len_cid;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }

    uint32_t add_opt(uint32_t inner_tid) {
        CbpirType t{};
        t.kind = CBPIR_TY_OPT;
        t.name_sym = CBPIR_NONE;
        t.pkg_fp_sym = CBPIR_NONE;
        t.first = inner_tid;
        t.second = CBPIR_NONE;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }

    uint32_t add_res(uint32_t ok_tid, uint32_t err_tid) {
        CbpirType t{};
        t.kind = CBPIR_TY_RES;
        t.name_sym = CBPIR_NONE;
        t.pkg_fp_sym = CBPIR_NONE;
        t.first = ok_tid;
        t.second = err_tid;
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }

    struct FieldSpec {
        std::string_view name;
        uint32_t type_id;
        uint32_t align = 0u;
    };

    uint32_t add_struct(std::string_view name, const std::vector<FieldSpec>& fspecs,
                        uint8_t flags = 0u, uint32_t align = 0u) {
        const uint32_t start = static_cast<uint32_t>(fields.size());
        for (const auto& fs : fspecs) {
            CbpirField f{};
            f.name_sym = add_sym(fs.name);
            f.type_id = fs.type_id;
            f.align = fs.align;
            f.flags = 0u;
            fields.push_back(f);
        }
        CbpirType t{};
        t.kind = CBPIR_TY_STRUCT;
        t.flags = flags;
        t.align = align;
        t.name_sym = add_sym(name);
        t.pkg_fp_sym = CBPIR_NONE;
        t.first = CBPIR_NONE;
        t.second = CBPIR_NONE;
        t.extra_start = start;
        t.extra_len = static_cast<uint32_t>(fspecs.size());
        types.push_back(t);
        return static_cast<uint32_t>(types.size() - 1u);
    }

    CbpirView view() const {
        CbpirView v{};
        v.header = &header;
        v.strtab = strtab.data();
        v.strtab_len = strtab.size();
        v.syms = syms.data();
        v.sym_count = syms.size();
        v.types = types.data();
        v.type_count = types.size();
        v.fields = fields.data();
        v.field_count = fields.size();
        v.consts = consts.data();
        v.const_count = consts.size();
        return v;
    }
};

PirLowerConfig make_config() {
    PirLowerConfig cfg{};
    cfg.pointer_bits = 64u;
    cfg.data_layout = kX86_64DataLayout;
    return cfg;
}

uint64_t llvm_struct_field_offset(const llvm::DataLayout& dl, llvm::StructType* st,
                                  const PirStructFieldInfo& fi) {
    if (fi.custom_layout) {
        auto* inner = llvm::cast<llvm::StructType>(st->getElementType(0));
        return dl.getStructLayout(inner)->getElementOffset(fi.phys_index);
    }
    return dl.getStructLayout(st)->getElementOffset(fi.phys_index);
}

void assert_matches_datalayout(PirTypeCache& tc, const llvm::DataLayout& dl, uint32_t tid,
                               uint64_t expected_size, uint64_t expected_align,
                               const char* label) {
    std::string err;
    PirTypeLayout layout{};
    CHECK(tc.get_layout(tid, layout, err), std::string(label) + ": get_layout failed: " + err);
    CHECK(layout.size == expected_size,
          std::string(label) + ": expected size " + std::to_string(expected_size) + ", got " +
              std::to_string(layout.size));
    CHECK(layout.align == expected_align,
          std::string(label) + ": expected align " + std::to_string(expected_align) + ", got " +
              std::to_string(layout.align));

    err.clear();
    llvm::Type* lty = tc.get_type(tid, err);
    CHECK(lty != nullptr, std::string(label) + ": get_type failed: " + err);
    const uint64_t dl_size = dl.getTypeAllocSize(lty).getFixedValue();
    const uint64_t dl_align = dl.getABITypeAlign(lty).value();
    CHECK(dl_size == layout.size,
          std::string(label) + ": DataLayout size " + std::to_string(dl_size) +
              " != get_layout size " + std::to_string(layout.size));
    CHECK(dl_align == layout.align,
          std::string(label) + ": DataLayout align " + std::to_string(dl_align) +
              " != get_layout align " + std::to_string(layout.align));
}

void test_void_arrays_and_structs_differential() {
    TestCbpirBuilder b;
    const uint32_t t_void = b.add_prim(CBPIR_TY_VOID);
    const uint32_t t_u8 = b.add_prim(CBPIR_TY_U8);
    const uint32_t t_i16 = b.add_prim(CBPIR_TY_I16);
    const uint32_t t_i32 = b.add_prim(CBPIR_TY_I32);
    const uint32_t t_i64 = b.add_prim(CBPIR_TY_I64);
    const uint32_t t_f64 = b.add_prim(CBPIR_TY_F64);
    const uint32_t t_str = b.add_prim(CBPIR_TY_STRING);

    const uint32_t c0 = b.add_u64_const(0u, t_i64);
    const uint32_t c2 = b.add_u64_const(2u, t_i64);
    const uint32_t c3 = b.add_u64_const(3u, t_i64);
    const uint32_t c4 = b.add_u64_const(4u, t_i64);
    const uint32_t c64 = b.add_u64_const(64u, t_i64);

    // Arrays of void and nested arrays
    const uint32_t a_void_0_none = b.add_array(t_void, CBPIR_NONE);
    const uint32_t a_void_0 = b.add_array(t_void, c0);
    const uint32_t a_void_4 = b.add_array(t_void, c4);
    const uint32_t a_void_64 = b.add_array(t_void, c64);
    const uint32_t a_nested_void = b.add_array(a_void_4, c3);
    const uint32_t a_nested_zero_void = b.add_array(a_void_0, c3);
    const uint32_t a_nested_i64 = b.add_array(b.add_array(t_i64, c3), c2);

    // Ordinary structs with void
    const uint32_t s_void_i64 = b.add_struct("VoidI64", {{"v", t_void}, {"x", t_i64}});
    const uint32_t s_u8_void_u8 =
        b.add_struct("U8VoidU8", {{"a", t_u8}, {"v", t_void}, {"b", t_u8}});
    const uint32_t s_multi_void = b.add_struct(
        "MultiVoid",
        {{"v0", t_void}, {"v1", t_void}, {"i", t_i32}, {"v2", t_void}, {"q", t_i64}});

    // Packed structs
    const uint32_t s_packed_void_i64 =
        b.add_struct("PackedVoidI64", {{"v", t_void}, {"x", t_i64}}, CBPIR_TYF_PACKED);
    const uint32_t s_packed_align8 =
        b.add_struct("PackedAlign8", {{"v", t_void}, {"b", t_u8}}, CBPIR_TYF_PACKED, 8u);

    // Custom field alignment structs with void
    const uint32_t s_custom_void_i64 =
        b.add_struct("CustomVoidI64", {{"v", t_void}, {"x", t_i64, 8u}});
    const uint32_t s_custom_void_a16 =
        b.add_struct("CustomVoidA16", {{"v0", t_void}, {"v1", t_void}, {"b", t_u8, 16u}});
    const uint32_t s_custom_mid_void =
        b.add_struct("CustomMidVoid", {{"a", t_u8}, {"v", t_void, 8u}, {"b", t_u8}});

    // Ordinary non-void struct compatibility
    const uint32_t s_plain =
        b.add_struct("Plain", {{"a", t_u8}, {"b", t_i16}, {"c", t_i32}, {"d", t_f64}});

    // Option/Result with void payload & $isolate.native_trap.message preservation
    const uint32_t opt_void = b.add_opt(t_void);
    const uint32_t res_void_void = b.add_res(t_void, t_void);
    const uint32_t s_native_trap =
        b.add_struct("$isolate.native_trap", {{"code", t_i32}, {"message", t_str}});

    llvm::LLVMContext ctx;
    llvm::Module mod("r27_test", ctx);
    mod.setDataLayout(kX86_64DataLayout);
    const llvm::DataLayout& dl = mod.getDataLayout();
    const PirLowerConfig cfg = make_config();
    const CbpirView view = b.view();
    PirTypeCache tc(view, cfg, ctx, mod);

    std::string err;
    CHECK(tc.define_named_types(err), "define_named_types failed: " + err);

    // 1. Standalone void stays {0, 1} and LLVM void
    {
        PirTypeLayout vlayout{};
        CHECK(tc.get_layout(t_void, vlayout, err), "standalone void get_layout failed: " + err);
        CHECK(vlayout.size == 0u && vlayout.align == 1u, "standalone void must be {0, 1}");
        llvm::Type* vty = tc.get_type(t_void, err);
        CHECK(vty != nullptr && vty->isVoidTy(), "standalone void LLVM type must be void");
    }

    // 2. Void arrays and nested arrays
    assert_matches_datalayout(tc, dl, a_void_0_none, 0u, 1u, "[none]void");
    assert_matches_datalayout(tc, dl, a_void_0, 0u, 1u, "[0]void");
    assert_matches_datalayout(tc, dl, a_void_4, 4u, 1u, "[4]void");
    assert_matches_datalayout(tc, dl, a_void_64, 64u, 1u, "[64]void");
    assert_matches_datalayout(tc, dl, a_nested_void, 12u, 1u, "[3][4]void");
    assert_matches_datalayout(tc, dl, a_nested_zero_void, 0u, 1u, "[3][0]void");
    assert_matches_datalayout(tc, dl, a_nested_i64, 48u, 8u, "[2][3]i64");

    // Verify LLVM physical element representation remains i8
    {
        auto* arr_ty = llvm::dyn_cast<llvm::ArrayType>(tc.get_type(a_void_4, err));
        CHECK(arr_ty != nullptr && arr_ty->getElementType()->isIntegerTy(8),
              "[4]void physical element type must remain i8");
    }

    // 3. Ordinary structs with void
    assert_matches_datalayout(tc, dl, s_void_i64, 16u, 8u, "{void, i64}");
    assert_matches_datalayout(tc, dl, s_u8_void_u8, 3u, 1u, "{u8, void, u8}");
    assert_matches_datalayout(tc, dl, s_multi_void, 24u, 8u, "{void, void, i32, void, i64}");

    {
        const auto* info = tc.get_struct_fields(s_multi_void, err);
        auto* st = llvm::cast<llvm::StructType>(tc.get_type(s_multi_void, err));
        CHECK(info != nullptr && info->fields.size() == 5u, "MultiVoid fields missing");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[0]) == 0u, "MultiVoid.v0 offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[1]) == 1u, "MultiVoid.v1 offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[2]) == 4u, "MultiVoid.i offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[3]) == 8u, "MultiVoid.v2 offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[4]) == 16u, "MultiVoid.q offset");
    }

    // 4. Packed and custom-aligned structs with void
    assert_matches_datalayout(tc, dl, s_packed_void_i64, 9u, 1u, "@packed {void, i64}");
    assert_matches_datalayout(tc, dl, s_packed_align8, 8u, 8u, "@packed @align(8) {void, u8}");
    assert_matches_datalayout(tc, dl, s_custom_void_i64, 16u, 8u, "{void, @align(8) i64}");
    assert_matches_datalayout(tc, dl, s_custom_void_a16, 32u, 16u, "{void, void, @align(16) u8}");
    assert_matches_datalayout(tc, dl, s_custom_mid_void, 16u, 8u, "{u8, @align(8) void, u8}");

    // Verify physical field offsets inside custom-layout structs
    {
        const auto* info = tc.get_struct_fields(s_custom_void_i64, err);
        auto* st = llvm::cast<llvm::StructType>(tc.get_type(s_custom_void_i64, err));
        CHECK(info != nullptr && info->custom && info->fields.size() == 2u,
              "CustomVoidI64 custom layout expected");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[0]) == 0u, "CustomVoidI64.v offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[1]) == 8u, "CustomVoidI64.x offset");
    }
    {
        const auto* info = tc.get_struct_fields(s_custom_void_a16, err);
        auto* st = llvm::cast<llvm::StructType>(tc.get_type(s_custom_void_a16, err));
        CHECK(info != nullptr && info->custom && info->fields.size() == 3u,
              "CustomVoidA16 custom layout expected");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[0]) == 0u, "CustomVoidA16.v0 offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[1]) == 1u, "CustomVoidA16.v1 offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[2]) == 16u, "CustomVoidA16.b offset");
    }
    {
        const auto* info = tc.get_struct_fields(s_custom_mid_void, err);
        auto* st = llvm::cast<llvm::StructType>(tc.get_type(s_custom_mid_void, err));
        CHECK(info != nullptr && info->custom && info->fields.size() == 3u,
              "CustomMidVoid custom layout expected");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[0]) == 0u, "CustomMidVoid.a offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[1]) == 8u, "CustomMidVoid.v offset");
        CHECK(llvm_struct_field_offset(dl, st, info->fields[2]) == 9u, "CustomMidVoid.b offset");
    }

    // 5. Ordinary non-void struct, Option/Result void payload, and $isolate.native_trap
    assert_matches_datalayout(tc, dl, s_plain, 16u, 8u, "Plain {u8, i16, i32, f64}");
    assert_matches_datalayout(tc, dl, opt_void, 2u, 1u, "Option[void]");
    assert_matches_datalayout(tc, dl, res_void_void, 3u, 1u, "Result[void, void]");
    assert_matches_datalayout(tc, dl, s_native_trap, 16u, 8u, "$isolate.native_trap");

    // Re-check standalone void was not polluted by aggregate queries
    {
        PirTypeLayout vlayout{};
        CHECK(tc.get_layout(t_void, vlayout, err), "re-check standalone void failed");
        CHECK(vlayout.size == 0u && vlayout.align == 1u, "standalone void mutated after aggregates");
    }
}

void test_struct_size_overflow_and_no_error_cache() {
    constexpr uint64_t kMax = std::numeric_limits<uint64_t>::max();

    TestCbpirBuilder b;
    const uint32_t t_void = b.add_prim(CBPIR_TY_VOID);
    const uint32_t t_u8 = b.add_prim(CBPIR_TY_U8);
    const uint32_t t_i64 = b.add_prim(CBPIR_TY_I64);

    const uint32_t c_max = b.add_u64_const(kMax, t_i64);
    const uint32_t c_max_m3 = b.add_u64_const(kMax - 3u, t_i64);
    const uint32_t c_max_m10 = b.add_u64_const(kMax - 10u, t_i64);

    const uint32_t arr_max_u8 = b.add_array(t_u8, c_max);
    const uint32_t arr_max_void = b.add_array(t_void, c_max);
    const uint32_t arr_max_m3_u8 = b.add_array(t_u8, c_max_m3);
    const uint32_t arr_max_m10_u8 = b.add_array(t_u8, c_max_m10);

    // 1. Field size accumulation overflow
    const uint32_t s_add_overflow =
        b.add_struct("AddOverflow", {{"a", arr_max_u8}, {"b", t_u8}});
    const uint32_t s_add_void_overflow =
        b.add_struct("AddVoidOverflow", {{"a", arr_max_void}, {"b", t_void}});

    // 2. Field start alignment overflow: offset = kMax - 3, align to 8 overflows u64
    const uint32_t s_start_align_overflow =
        b.add_struct("StartAlignOverflow", {{"a", arr_max_m3_u8}, {"b", t_i64}});

    // 3. Tail alignment overflow: i64 (8) + (kMax - 10) = kMax - 2, align to 8 overflows u64
    const uint32_t s_tail_align_overflow =
        b.add_struct("TailAlignOverflow", {{"a", t_i64}, {"b", arr_max_m10_u8}});

    llvm::LLVMContext ctx;
    llvm::Module mod("r27_overflow_test", ctx);
    mod.setDataLayout(kX86_64DataLayout);
    const PirLowerConfig cfg = make_config();
    const CbpirView view = b.view();
    PirTypeCache tc(view, cfg, ctx, mod);

    auto check_overflow_twice = [&](uint32_t tid, const char* label) {
        for (int attempt = 1; attempt <= 2; ++attempt) {
            PirTypeLayout out{123u, 456u};
            std::string err;
            const bool ok = tc.get_layout(tid, out, err);
            CHECK(!ok, std::string(label) + " attempt " + std::to_string(attempt) +
                           ": expected layout failure");
            CHECK(err.rfind("cbpir:", 0) == 0,
                  std::string(label) + " attempt " + std::to_string(attempt) +
                      ": expected cbpir error, got: " + err);
        }
    };

    check_overflow_twice(s_add_overflow, "field size add overflow (u8)");
    check_overflow_twice(s_add_void_overflow, "field size add overflow (void)");
    check_overflow_twice(s_start_align_overflow, "field start alignment overflow");
    check_overflow_twice(s_tail_align_overflow, "tail alignment overflow");
}

void test_custom_struct_body_overflow_rejected() {
    constexpr uint64_t kMax = std::numeric_limits<uint64_t>::max();

    auto run_case = [&](bool test_tail) {
        TestCbpirBuilder b;
        const uint32_t t_u8 = b.add_prim(CBPIR_TY_U8);
        const uint32_t t_i64 = b.add_prim(CBPIR_TY_I64);
        const uint32_t c_len = b.add_u64_const(test_tail ? (kMax - 5u) : (kMax - 3u), t_i64);
        const uint32_t arr_big = b.add_array(t_u8, c_len);
        if (test_tail) {
            b.add_struct("CustomTailOverflow", {{"a", arr_big}}, CBPIR_TYF_PACKED, 16u);
        } else {
            b.add_struct("CustomStartOverflow", {{"a", arr_big}, {"b", t_u8, 16u}});
        }

        llvm::LLVMContext ctx;
        llvm::Module mod("r27_custom_overflow", ctx);
        mod.setDataLayout(kX86_64DataLayout);
        const PirLowerConfig cfg = make_config();
        const CbpirView view = b.view();
        PirTypeCache tc(view, cfg, ctx, mod);

        std::string err;
        CHECK(!tc.define_named_types(err),
              test_tail ? "expected custom tail overflow in define_named_types"
                        : "expected custom start align overflow in define_named_types");
        CHECK(err.rfind("cbpir:", 0) == 0, "expected cbpir error prefix, got: " + err);
    };

    run_case(false);
    run_case(true);
}

} // namespace

int main() {
    test_void_arrays_and_structs_differential();
    test_struct_size_overflow_and_no_error_cache();
    test_custom_struct_body_overflow_rejected();

    if (g_failures != 0) {
        std::cerr << g_failures << " test failure(s)\n";
        return 1;
    }
    std::cout << "test_r27_pir_type_layout: ALL PASSED\n";
    return 0;
}
