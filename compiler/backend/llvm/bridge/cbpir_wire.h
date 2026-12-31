#ifndef KOVA_CBPIR_WIRE_CONTRACT_H
#define KOVA_CBPIR_WIRE_CONTRACT_H
// CBPIR v1 — Compact Binary PIR Wire Format Contract Header (C++20 POD Mirror)
// Byte-identical to compiler/pir/cbpir_format.kova (@repr(.c) tables).
// Little-endian, 8-byte aligned sections, zero-copy mmap/reinterpret_cast safe.

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string_view>

namespace kova::cbpir {

inline constexpr uint32_t CBPIR_MAGIC = 0x52504243u; // "CBPR" little-endian
inline constexpr uint16_t CBPIR_VERSION = 1u;
inline constexpr uint16_t CBPIR_HEADER_SIZE = 64u;
inline constexpr uint32_t CBPIR_SECTION_COUNT = 14u;
inline constexpr uint32_t CBPIR_DIR_ENTRY_SIZE = 24u;
inline constexpr uint32_t CBPIR_PAYLOAD_OFFSET =
    CBPIR_HEADER_SIZE + CBPIR_SECTION_COUNT * CBPIR_DIR_ENTRY_SIZE; // 400
inline constexpr uint32_t CBPIR_NONE = 0xFFFFFFFFu;

// ---------------------------------------------------------------------------
// Section Directory Kinds (1..14)
// ---------------------------------------------------------------------------
enum CbpirSectionKind : uint32_t {
    CBPIR_SEC_STRTAB      = 1u,  // stride 1  (UTF-8 NUL-terminated string pool)
    CBPIR_SEC_SYMTAB      = 2u,  // stride 16 (CbpirSym)
    CBPIR_SEC_TYPETAB     = 3u,  // stride 32 (CbpirType)
    CBPIR_SEC_FIELDTAB    = 4u,  // stride 16 (CbpirField)
    CBPIR_SEC_VARIANTTAB  = 5u,  // stride 16 (CbpirVariant)
    CBPIR_SEC_GLOBALTAB   = 6u,  // stride 32 (CbpirGlobal)
    CBPIR_SEC_FUNCDECLTAB = 7u,  // stride 48 (CbpirFuncDecl)
    CBPIR_SEC_PODTAB      = 8u,  // stride 48 (CbpirPod)
    CBPIR_SEC_BLOCKTAB    = 9u,  // stride 24 (CbpirBlock)
    CBPIR_SEC_INSTTAB     = 10u, // stride 32 (CbpirInst)
    CBPIR_SEC_EXTRAU32TAB = 11u, // stride 4  (uint32_t)
    CBPIR_SEC_CONSTTAB    = 12u, // stride 16 (CbpirConst)
    CBPIR_SEC_SPAN_SCOPE  = 13u, // stride 8  (CbpirSpan[0..S) + CbpirScope[S..S+C))
    CBPIR_SEC_FILETAB     = 14u, // stride 8  (CbpirFile)
};

inline constexpr uint32_t CBPIR_SECTION_STRIDES[CBPIR_SECTION_COUNT] = {
    1u, 16u, 32u, 16u, 16u, 32u, 48u, 48u, 24u, 32u, 4u, 16u, 8u, 8u
};

// ---------------------------------------------------------------------------
// Module Flags (CbpirHeader::module_flags)
// ---------------------------------------------------------------------------
inline constexpr uint32_t CBPIR_MOD_HAS_TLS             = 1u << 1;
inline constexpr uint32_t CBPIR_MOD_HAS_CORO            = 1u << 2;
inline constexpr uint32_t CBPIR_MOD_HAS_BLAKE3          = 1u << 3;
inline constexpr uint32_t CBPIR_MOD_CORO_SPLIT_DONE     = 1u << 4;

// ---------------------------------------------------------------------------
// Type Kinds & Flags (CbpirType::kind, CbpirType::flags)
// ---------------------------------------------------------------------------
enum CbpirTypeKind : uint8_t {
    CBPIR_TY_INVALID        = 0u,
    CBPIR_TY_VOID           = 1u,
    CBPIR_TY_BOOL           = 2u,
    CBPIR_TY_I8             = 3u,
    CBPIR_TY_I16            = 4u,
    CBPIR_TY_I32            = 5u,
    CBPIR_TY_I64            = 6u,
    CBPIR_TY_I128           = 7u,
    CBPIR_TY_U8             = 8u,
    CBPIR_TY_U16            = 9u,
    CBPIR_TY_U32            = 10u,
    CBPIR_TY_U64            = 11u,
    CBPIR_TY_U128           = 12u,
    CBPIR_TY_ISIZE          = 13u,
    CBPIR_TY_USIZE          = 14u,
    CBPIR_TY_F32            = 15u,
    CBPIR_TY_F64            = 16u,
    CBPIR_TY_CHAR           = 17u,
    CBPIR_TY_STRING         = 18u,
    CBPIR_TY_BYTES          = 19u,
    CBPIR_TY_MEM            = 20u,
    CBPIR_TY_INTERNAL_ERROR = 21u,
    CBPIR_TY_UNKNOWN        = 22u,
    CBPIR_TY_STRUCT         = 23u,
    CBPIR_TY_ENUM           = 24u,
    CBPIR_TY_OPT            = 25u,
    CBPIR_TY_RES            = 26u,
    CBPIR_TY_ERRUNION       = 27u,
    CBPIR_TY_ARRAY          = 28u,
    CBPIR_TY_SLICE          = 29u,
    CBPIR_TY_SLICE_MUT      = 30u,
    CBPIR_TY_PTR            = 31u,
    CBPIR_TY_PTR_MUT        = 32u,
    CBPIR_TY_REF            = 33u,
    CBPIR_TY_FNPTR          = 34u,
    CBPIR_TY_CLOSURE        = 35u,
    CBPIR_TY_DYN            = 36u,
    CBPIR_TY_TRAIT          = 37u,
    CBPIR_TY_COUNT          = 38u,
};

inline constexpr uint8_t CBPIR_TYF_PACKED        = 1u << 0;
inline constexpr uint8_t CBPIR_TYF_STRUCT_C      = 1u << 1;
inline constexpr uint8_t CBPIR_TYF_TRANSPARENT   = 1u << 2;
inline constexpr uint8_t CBPIR_TYF_THREAD_BOUND  = 1u << 3;
inline constexpr uint8_t CBPIR_TYF_PRIVATE_TRAIT = 1u << 4;
inline constexpr uint8_t CBPIR_TYF_C_ARRAY       = 1u << 5;
inline constexpr uint8_t CBPIR_TYF_EXPLICIT_TAG  = 1u << 6;
inline constexpr uint8_t CBPIR_TYF_C_ABI         = 1u << 7;

// ---------------------------------------------------------------------------
// Field Flags (CbpirField::flags)
// ---------------------------------------------------------------------------
inline constexpr uint32_t CBPIR_FIELDF_SCOPED_MUT      = 1u << 0;
inline constexpr uint32_t CBPIR_FIELDF_BORROW_MUT_SELF = 1u << 1;
inline constexpr uint32_t CBPIR_FIELDF_RUNTIME         = 1u << 2;
// Function parameters only. Trait signatures use bit 3 for no_suspend.
inline constexpr uint32_t CBPIR_FIELDF_BORROW_REF      = 1u << 3;
inline constexpr uint32_t CBPIR_FIELDF_BORROW_LARGE      = 1u << 4;

// ---------------------------------------------------------------------------
// Global Kinds & Flags (CbpirGlobal::kind, CbpirGlobal::flags)
// ---------------------------------------------------------------------------
enum CbpirGlobalKind : uint8_t {
    CBPIR_GLOBAL_VTABLE   = 1u,
    CBPIR_GLOBAL_CTX_SLOT = 2u,
    CBPIR_GLOBAL_TLS      = 3u,
    CBPIR_GLOBAL_CTX_KEY  = 4u,
    CBPIR_GLOBAL_MV_CACHE = 5u,
    CBPIR_GLOBAL_RODATA   = 6u,
};

inline constexpr uint8_t CBPIR_GLOBALF_PRIVATE_TRAIT = 1u << 0;
inline constexpr uint8_t CBPIR_GLOBALF_HAS_DTOR      = 1u << 1;
inline constexpr uint8_t CBPIR_GLOBALF_SUSPEND_VTABLE = 1u << 2;

// ---------------------------------------------------------------------------
// Function Declaration Flags (CbpirFuncDecl::flags)
// ---------------------------------------------------------------------------
inline constexpr uint32_t CBPIR_FN_EXTERN          = 1u << 0;
inline constexpr uint32_t CBPIR_FN_IMPORTED        = 1u << 1;
inline constexpr uint32_t CBPIR_FN_BORROW_MUT_SELF = 1u << 2;
inline constexpr uint32_t CBPIR_FN_MAY_SUSPEND     = 1u << 3;
inline constexpr uint32_t CBPIR_FN_NO_SUSPEND      = 1u << 4;
inline constexpr uint32_t CBPIR_FN_HAS_DEFER       = 1u << 5;
inline constexpr uint32_t CBPIR_FN_PINNED          = 1u << 6;
inline constexpr uint32_t CBPIR_FN_PACKAGE_ABI     = 1u << 7;
inline constexpr uint32_t CBPIR_FN_WASM_MATH       = 1u << 8;
inline constexpr uint32_t CBPIR_FN_NO_SANITIZE     = 1u << 9;
inline constexpr uint32_t CBPIR_FN_WEAK_ODR        = 1u << 10;
inline constexpr uint32_t CBPIR_FN_HOT             = 1u << 11;
inline constexpr uint32_t CBPIR_FN_COLD            = 1u << 12;
inline constexpr uint32_t CBPIR_FN_ALWAYSINLINE    = 1u << 13;
inline constexpr uint32_t CBPIR_FN_NOINLINE        = 1u << 14;
inline constexpr uint32_t CBPIR_FN_INLINEHINT      = 1u << 15;
inline constexpr uint32_t CBPIR_FN_RUNTIME         = 1u << 16;
inline constexpr uint32_t CBPIR_FN_IS_PUB          = 1u << 17;
inline constexpr uint32_t CBPIR_FN_TLS_CELL        = 1u << 18;
inline constexpr uint32_t CBPIR_FN_DPS_SRET        = 1u << 19;
inline constexpr uint32_t CBPIR_FN_COMPACT_RESULT  = 1u << 20;
inline constexpr uint32_t CBPIR_FN_SL_ENTRY        = 1u << 21;
inline constexpr uint32_t CBPIR_FN_MULTIVERSION      = 1u << 31;
inline constexpr uint32_t CBPIR_FN_MV_X86_V2         = 1u << 24;
inline constexpr uint32_t CBPIR_FN_MV_X86_V3         = 1u << 25;
inline constexpr uint32_t CBPIR_FN_MV_X86_V4         = 1u << 26;
inline constexpr uint32_t CBPIR_FN_MV_ARM64_NEON     = 1u << 27;
inline constexpr uint32_t CBPIR_FN_MV_ARM64_DOTPROD  = 1u << 28;
inline constexpr uint32_t CBPIR_FN_MV_ARM64_CRC32    = 1u << 29;
inline constexpr uint32_t CBPIR_FN_MV_ARM64_SVE      = 1u << 30;
inline constexpr uint32_t CBPIR_FN_MV_TARGET_MASK    = 127u << 24;
inline constexpr uint32_t CBPIR_FN_FAST_MATH       = 1u << 22;
inline constexpr uint32_t CBPIR_FN_OPTSIZE         = 1u << 23;
// Authoritative metadata packed in CbpirFuncDecl::effect_mask high bits.
inline constexpr uint64_t CBPIR_WIRE_SHARED_MONO = 1ull << 63, CBPIR_WIRE_NORETURN = 1ull << 59;
inline constexpr uint64_t CBPIR_SL_ROLE_SHIFT = 60u, CBPIR_SL_ROLE_MASK = 7ull << 60;
enum CbpirSlRole : uint8_t {
    CBPIR_SL_ROLE_NONE = 0u, CBPIR_SL_ROLE_INIT = 1u, CBPIR_SL_ROLE_INIT_IN_PLACE = 2u,
    CBPIR_SL_ROLE_RAW_INIT = 3u, CBPIR_SL_ROLE_VINIT = 4u, CBPIR_SL_ROLE_SYNC_THUNK = 5u,
    CBPIR_SL_ROLE_RESUME = 6u, CBPIR_SL_ROLE_DESTROY = 7u,
};
inline constexpr uint8_t cbpir_fn_sl_role(uint64_t m) noexcept { return uint8_t((m & CBPIR_SL_ROLE_MASK) >> CBPIR_SL_ROLE_SHIFT); }
inline constexpr bool cbpir_fn_is_noreturn(uint64_t m) noexcept { return (m & CBPIR_WIRE_NORETURN) != 0u; }
inline constexpr bool cbpir_is_canonical_trap_name(std::string_view n) noexcept {
    return n == "keel_trap" || n == "keel_trap_with_kind" || n == "keel_rt_fatal_trap";
}
inline constexpr std::string_view cbpir_sl_parent_name(std::string_view n, uint64_t m) noexcept {
    static constexpr size_t kL[8] = {0, 8, 17, 12, 9, 14, 10, 11};
    static constexpr std::string_view kS[7] = {"$sl_init", "$sl_init_in_place", "$sl_raw_init", "$sl_vinit", "$sl_sync_thunk", "$sl_resume", "$sl_destroy"};
    if (uint8_t r = cbpir_fn_sl_role(m)) return (r < 8 && n.size() > kL[r]) ? n.substr(0, n.size() - kL[r]) : std::string_view{};
    for (size_t i = 0; i < 7; ++i)
        if (n.size() > kS[i].size() && n.substr(n.size() - kS[i].size()) == kS[i]) return n.substr(0, n.size() - kS[i].size());
    return {};
}

// ---------------------------------------------------------------------------
// Block Flags (CbpirBlock::flags)
// ---------------------------------------------------------------------------
inline constexpr uint32_t CBPIR_BLKF_ENTRY    = 1u << 0;
inline constexpr uint32_t CBPIR_BLKF_DEFERRED = 1u << 1;
inline constexpr uint32_t CBPIR_BLKF_LOOP     = 1u << 2;

// ---------------------------------------------------------------------------
// Dense Numeric Opcodes (0..116 — ZERO string opcodes)
// ---------------------------------------------------------------------------
enum CbpirOpcode : uint16_t {
    // Group A: Core SSA / Control / Memory (0..26, aligned with PIR core)
    CBPIR_OP_NOP             = 0u,
    CBPIR_OP_BLOCK           = 1u,
    CBPIR_OP_PARAM           = 2u,
    CBPIR_OP_CONST           = 3u,
    CBPIR_OP_COPY            = 4u,
    CBPIR_OP_LOAD            = 5u,
    CBPIR_OP_STORE           = 6u,
    CBPIR_OP_ADD             = 7u,
    CBPIR_OP_SUB             = 8u,
    CBPIR_OP_MUL             = 9u,
    CBPIR_OP_DIV             = 10u,
    CBPIR_OP_EQ              = 11u,
    CBPIR_OP_LT              = 12u,
    CBPIR_OP_CALL            = 13u,
    CBPIR_OP_SWITCH          = 14u,
    CBPIR_OP_AGGREGATE       = 15u,
    CBPIR_OP_EXTRACT         = 16u,
    CBPIR_OP_INSERT          = 17u,
    CBPIR_OP_JUMP            = 18u,
    CBPIR_OP_BRANCH          = 19u,
    CBPIR_OP_RETURN          = 20u,
    CBPIR_OP_UNREACHABLE     = 21u,
    CBPIR_OP_PHI             = 22u,
    CBPIR_OP_ALLOCA          = 23u,
    CBPIR_OP_CAST            = 24u,
    CBPIR_OP_ADDRESS_OF      = 25u,
    CBPIR_OP_CALL_RESOLVED   = 26u,

    // Group B: Remaining Binary, Unary, IntOps & Queries (27..49)
    CBPIR_OP_REM             = 27u,
    CBPIR_OP_NE              = 28u,
    CBPIR_OP_LE              = 29u,
    CBPIR_OP_GT              = 30u,
    CBPIR_OP_GE              = 31u,
    CBPIR_OP_BIT_AND         = 32u,
    CBPIR_OP_BIT_OR          = 33u,
    CBPIR_OP_BIT_XOR         = 34u,
    CBPIR_OP_SHL             = 35u,
    CBPIR_OP_SHR             = 36u,
    CBPIR_OP_LOG_AND         = 37u,
    CBPIR_OP_LOG_OR          = 38u,
    CBPIR_OP_STR_CONCAT      = 39u,
    CBPIR_OP_NEG             = 40u,
    CBPIR_OP_NOT             = 41u,
    CBPIR_OP_BIT_NOT         = 42u,
    CBPIR_OP_DEREF           = 43u,
    CBPIR_OP_ADDR_LOCAL      = 44u,
    CBPIR_OP_INTOP           = 45u,
    CBPIR_OP_BITCAST         = 46u,
    CBPIR_OP_WIDEN           = 47u,
    CBPIR_OP_SIZEOF          = 48u,
    CBPIR_OP_ALIGNOF         = 49u,

    // Group C: Bindings, Structured Control, Errors & Regions (50..72)
    CBPIR_OP_VAR             = 50u,
    CBPIR_OP_LET             = 51u,
    CBPIR_OP_SET             = 52u,
    CBPIR_OP_UPDATE          = 53u,
    CBPIR_OP_WHILE           = 54u,
    CBPIR_OP_FOR             = 55u,
    CBPIR_OP_BREAK           = 56u,
    CBPIR_OP_CONTINUE        = 57u,
    CBPIR_OP_IF_EXPR         = 58u,
    CBPIR_OP_MATCH           = 59u,
    CBPIR_OP_MATCH_ARM       = 60u,
    CBPIR_OP_TRY             = 61u,
    CBPIR_OP_ORELSE          = 62u,
    CBPIR_OP_CATCH           = 63u,
    CBPIR_OP_DEFER           = 64u,
    CBPIR_OP_WITH_MEM        = 65u,
    CBPIR_OP_WITH_CTX        = 66u,
    CBPIR_OP_WITH_EXPR       = 67u,
    CBPIR_OP_MUST_TAIL_CALL  = 68u,
    CBPIR_OP_WRAP            = 69u,
    CBPIR_OP_ENUM_CTOR       = 70u,
    CBPIR_OP_FIELD           = 71u,
    CBPIR_OP_STRUCT_SPREAD   = 72u,

    // Group D: Arrays, Slices, Strings, Pointers, Boxes & Channels (73..90)
    CBPIR_OP_ARRAY_LIT       = 73u,
    CBPIR_OP_ARRAY_REPEAT    = 74u,
    CBPIR_OP_ARRAY_GET       = 75u,
    CBPIR_OP_ARRAY_SET       = 76u,
    CBPIR_OP_ARRAY_WITH      = 77u,
    CBPIR_OP_ARRAY_SUB       = 78u,
    CBPIR_OP_SLICE_LIT       = 79u,
    CBPIR_OP_SLICE_LEN       = 80u,
    CBPIR_OP_SLICE_INDEX     = 81u,
    CBPIR_OP_SLICE_SUB       = 82u,
    CBPIR_OP_STRING_SUB      = 83u,
    CBPIR_OP_PTR_LOAD        = 84u,
    CBPIR_OP_PTR_STORE       = 85u,
    CBPIR_OP_NEW             = 86u,
    CBPIR_OP_TYPED_ALLOC     = 87u,
    CBPIR_OP_BOX_OP          = 88u,
    CBPIR_OP_CHANNEL_OP      = 89u,
    CBPIR_OP_SELECT_WAIT     = 90u,

    // Group E: Closures, $poly VTables, Context, Hints & Formatting (91..103)
    CBPIR_OP_CLOSURE         = 91u,
    CBPIR_OP_FN_ADDR         = 92u,
    CBPIR_OP_INVOKE          = 93u,
    CBPIR_OP_SPAWN_CLOSURE   = 94u,
    CBPIR_OP_MAKE_DYN        = 95u,
    CBPIR_OP_DYN_CALL        = 96u,
    CBPIR_OP_CTX_ID          = 97u,
    CBPIR_OP_CTX_GET         = 98u,
    CBPIR_OP_EVIDENCE_GET    = 99u,
    CBPIR_OP_ASSERT          = 100u,
    CBPIR_OP_BRANCH_HINT     = 101u,
    CBPIR_OP_FMT_SPEC        = 102u,
    CBPIR_OP_MEM_OP          = 103u,

    // Group F: Atomics (104..109)
    CBPIR_OP_ATOMIC_LOAD     = 104u,
    CBPIR_OP_ATOMIC_STORE    = 105u,
    CBPIR_OP_ATOMIC_RMW      = 106u,
    CBPIR_OP_ATOMIC_CMPXCHG  = 107u,
    CBPIR_OP_ATOMIC_FENCE    = 108u,
    CBPIR_OP_ATOMIC_SPIN_HINT= 109u,

    // Group G: Stackless Coroutine Suspend Primitives (110..114)
    CBPIR_OP_SUSPEND_YIELD   = 110u,
    CBPIR_OP_SUSPEND_SLEEP   = 111u,
    CBPIR_OP_SUSPEND_RECV    = 112u,
    CBPIR_OP_SUSPEND_SEND    = 113u,
    CBPIR_OP_SUSPEND_CHUNK   = 114u,

    // Group H: Statement Wrapper & Void Value (115..116)
    CBPIR_OP_EXPR_STMT       = 115u,
    CBPIR_OP_VOID_VAL        = 116u,

    CBPIR_OP_SIMD            = 117u,
    CBPIR_OP_COUNT           = 118u,
};

// op0/op1 describe tagged value operands in extra_u32. op2 selects the operation.
enum CbpirSimdOp : uint16_t {
    CBPIR_SIMD_SPLAT = 1u,
    CBPIR_SIMD_LOAD = 2u,
    CBPIR_SIMD_STORE = 3u,
    CBPIR_SIMD_ADD = 4u,
    CBPIR_SIMD_SUB = 5u,
    CBPIR_SIMD_MUL = 6u,
    CBPIR_SIMD_FMA = 7u,
    CBPIR_SIMD_AND = 8u,
    CBPIR_SIMD_OR = 9u,
    CBPIR_SIMD_XOR = 10u,
    CBPIR_SIMD_SHL = 11u,
    CBPIR_SIMD_LSHR = 12u,
    CBPIR_SIMD_ROTR = 13u,
    CBPIR_SIMD_ROTL = 14u,
    CBPIR_SIMD_EQ = 15u,
    CBPIR_SIMD_LT = 16u,
    CBPIR_SIMD_GT = 17u,
    CBPIR_SIMD_REDUCE_SUM = 18u,
    CBPIR_SIMD_SHUFFLE = 19u,
    CBPIR_SIMD_MOVEMASK = 20u,
    CBPIR_SIMD_EQ_MASK = 21u,
    CBPIR_SIMD_LT_MASK = 22u,
};

// ---------------------------------------------------------------------------
// Instruction Flags (CbpirInst::flags — 16 bits)
// ---------------------------------------------------------------------------
inline constexpr uint16_t CBPIR_IF_NUW              = 1u << 0;
inline constexpr uint16_t CBPIR_IF_NSW              = 1u << 1;
inline constexpr uint16_t CBPIR_IF_VOLATILE         = 1u << 2;
inline constexpr uint16_t CBPIR_IF_ATOMIC_ORD_SHIFT = 3u;
inline constexpr uint16_t CBPIR_IF_ATOMIC_ORD_MASK  = 0x7u << 3;
inline constexpr uint16_t CBPIR_IF_DYN_SYNC         = 1u << 6;
inline constexpr uint16_t CBPIR_IF_LIKELY           = 1u << 7;
inline constexpr uint16_t CBPIR_IF_UNLIKELY         = 1u << 8;
inline constexpr uint16_t CBPIR_FLAG_NO_OVERFLOW    = 1u << 9;
inline constexpr uint16_t CBPIR_FLAG_INBOUNDS       = 1u << 10;
inline constexpr uint16_t CBPIR_IF_VERIFIED         = 1u << 9;
inline constexpr uint16_t CBPIR_IF_FAIR             = 1u << 10;
inline constexpr uint16_t CBPIR_IF_SCOPED           = 1u << 11;
inline constexpr uint16_t CBPIR_IF_UNSIGNED         = 1u << 12;
inline constexpr uint16_t CBPIR_IF_FP               = 1u << 13;
inline constexpr uint16_t CBPIR_IF_AUX_A            = 1u << 14; // INVARIANT/WEAK/MUT/IS_EXPR/IS_BYTE/IS_RANGE/IS_VIEW/SYM_CALLEE
inline constexpr uint16_t CBPIR_IF_HAS_CLEANUPS     = 1u << 15;

// ---------------------------------------------------------------------------
// Sub-Opcode / Modifier Enums
// ---------------------------------------------------------------------------
enum CbpirAtomicOrd : uint16_t {
    CBPIR_ORD_NONE      = 0u,
    CBPIR_ORD_MONOTONIC = 1u,
    CBPIR_ORD_ACQUIRE   = 2u,
    CBPIR_ORD_RELEASE   = 3u,
    CBPIR_ORD_ACQ_REL   = 4u,
    CBPIR_ORD_SEQ_CST   = 5u,
};

enum CbpirAtomicRmwOp : uint32_t {
    CBPIR_RMW_XCHG = 1u,
    CBPIR_RMW_ADD  = 2u,
    CBPIR_RMW_SUB  = 3u,
    CBPIR_RMW_AND  = 4u,
    CBPIR_RMW_OR   = 5u,
    CBPIR_RMW_XOR  = 6u,
    CBPIR_RMW_MIN  = 7u,
    CBPIR_RMW_MAX  = 8u,
};

enum CbpirIntOpKind : uint32_t {
    CBPIR_INTOP_CHECKED_ADD     = 1u,
    CBPIR_INTOP_CHECKED_SUB     = 2u,
    CBPIR_INTOP_CHECKED_MUL     = 3u,
    CBPIR_INTOP_WRAPPING_ADD    = 4u,
    CBPIR_INTOP_WRAPPING_SUB    = 5u,
    CBPIR_INTOP_WRAPPING_MUL    = 6u,
    CBPIR_INTOP_SATURATING_ADD  = 7u,
    CBPIR_INTOP_SATURATING_SUB  = 8u,
    CBPIR_INTOP_SATURATING_MUL  = 9u,
    CBPIR_INTOP_OVERFLOWING_ADD = 10u,
    CBPIR_INTOP_OVERFLOWING_SUB = 11u,
    CBPIR_INTOP_OVERFLOWING_MUL = 12u,
    CBPIR_INTOP_ROTL            = 13u,
    CBPIR_INTOP_ROTR            = 14u,
    CBPIR_INTOP_CTZ             = 15u,
};

enum CbpirUpdateOp : uint32_t {
    CBPIR_UPD_ADD = 1u,
    CBPIR_UPD_SUB = 2u,
    CBPIR_UPD_MUL = 3u,
    CBPIR_UPD_DIV = 4u,
    CBPIR_UPD_REM = 5u,
    CBPIR_UPD_AND = 6u,
    CBPIR_UPD_OR  = 7u,
    CBPIR_UPD_XOR = 8u,
    CBPIR_UPD_SHL = 9u,
    CBPIR_UPD_SHR = 10u,
};

enum CbpirWrapKind : uint32_t {
    CBPIR_WRAP_SOME = 1u,
    CBPIR_WRAP_NONE = 2u,
    CBPIR_WRAP_OK   = 3u,
    CBPIR_WRAP_ERR  = 4u,
};

enum CbpirPatternKind : uint32_t {
    CBPIR_PAT_NONE     = 0u,
    CBPIR_PAT_DEFAULT  = 1u,
    CBPIR_PAT_INT      = 2u,
    CBPIR_PAT_BOOL     = 3u,
    CBPIR_PAT_SOME     = 4u,
    CBPIR_PAT_NONE_OPT = 5u,
    CBPIR_PAT_OK       = 6u,
    CBPIR_PAT_ERR      = 7u,
    CBPIR_PAT_VARIANT  = 8u,
    CBPIR_PAT_ERRUNION = 9u,
};

enum CbpirBoxOp : uint32_t {
    CBPIR_BOX_ALLOC = 1u,
    CBPIR_BOX_FREE  = 2u,
    CBPIR_BOX_LOAD  = 3u,
};

enum CbpirChanOp : uint32_t {
    CBPIR_CHAN_PACK    = 1u,
    CBPIR_CHAN_UNPACK  = 2u,
    CBPIR_CHAN_DISCARD = 3u,
};

enum CbpirMemOp : uint32_t {
    CBPIR_MEM_PUSH     = 1u,
    CBPIR_MEM_POP      = 2u,
    CBPIR_MEM_CTX_PUSH = 3u,
    CBPIR_MEM_CTX_POP  = 4u,
    CBPIR_MEM_PREFETCH_READ = 5u,
    CBPIR_MEM_PREFETCH_WRITE = 6u,
};

enum CbpirConstSubKind : uint32_t {
    CBPIR_CONST_INT  = 0u,
    CBPIR_CONST_F32  = 1u,
    CBPIR_CONST_F64  = 2u,
    CBPIR_CONST_STR  = 3u,
    CBPIR_CONST_BOOL = 4u,
    CBPIR_CONST_CHAR = 5u,
    CBPIR_CONST_UNDEF = 6u,
};

// Tagged generic operand words in ExtraU32Tab (2 words: [tag, payload])
enum CbpirExtraTag : uint32_t {
    CBPIR_XTAG_VALUE   = 1u,
    CBPIR_XTAG_TYPE    = 2u,
    CBPIR_XTAG_BLOCK   = 3u,
    CBPIR_XTAG_SYM     = 4u,
    CBPIR_XTAG_CONST   = 5u,
    CBPIR_XTAG_BINDING = 6u, // 3 words: [XTAG_BINDING, sym_id, type_id]
};

// ---------------------------------------------------------------------------
// Fixed-Stride Wire POD Structs (Byte-Identical to cbpir_format.kova)
// ---------------------------------------------------------------------------
struct CbpirHeader {
    uint32_t magic;
    uint16_t version;
    uint16_t header_size;
    uint64_t total_size;
    uint64_t dir_offset;
    uint32_t section_count;
    uint32_t module_flags;
    uint32_t pkg_name_sym;
    uint32_t entry_fn_id;
    uint8_t  blake3[24];
};
static_assert(sizeof(CbpirHeader) == 64);
static_assert(offsetof(CbpirHeader, magic) == 0);
static_assert(offsetof(CbpirHeader, version) == 4);
static_assert(offsetof(CbpirHeader, header_size) == 6);
static_assert(offsetof(CbpirHeader, total_size) == 8);
static_assert(offsetof(CbpirHeader, dir_offset) == 16);
static_assert(offsetof(CbpirHeader, section_count) == 24);
static_assert(offsetof(CbpirHeader, module_flags) == 28);
static_assert(offsetof(CbpirHeader, pkg_name_sym) == 32);
static_assert(offsetof(CbpirHeader, entry_fn_id) == 36);
static_assert(offsetof(CbpirHeader, blake3) == 40);

struct CbpirSectionDir {
    uint32_t kind;
    uint32_t stride;
    uint64_t offset;
    uint64_t count;
};
static_assert(sizeof(CbpirSectionDir) == 24);
static_assert(offsetof(CbpirSectionDir, kind) == 0);
static_assert(offsetof(CbpirSectionDir, stride) == 4);
static_assert(offsetof(CbpirSectionDir, offset) == 8);
static_assert(offsetof(CbpirSectionDir, count) == 16);

struct CbpirSym {
    uint32_t str_off;
    uint32_t str_len;
    uint64_t hash;
};
static_assert(sizeof(CbpirSym) == 16);
static_assert(offsetof(CbpirSym, str_off) == 0);
static_assert(offsetof(CbpirSym, str_len) == 4);
static_assert(offsetof(CbpirSym, hash) == 8);

struct CbpirType {
    uint8_t  kind;
    uint8_t  flags;
    uint16_t tag_bits;
    uint32_t align;
    uint32_t name_sym;
    uint32_t pkg_fp_sym;
    uint32_t first;
    uint32_t second;
    uint32_t extra_start;
    uint32_t extra_len;
};
static_assert(sizeof(CbpirType) == 32);
static_assert(offsetof(CbpirType, kind) == 0);
static_assert(offsetof(CbpirType, flags) == 1);
static_assert(offsetof(CbpirType, tag_bits) == 2);
static_assert(offsetof(CbpirType, align) == 4);
static_assert(offsetof(CbpirType, name_sym) == 8);
static_assert(offsetof(CbpirType, pkg_fp_sym) == 12);
static_assert(offsetof(CbpirType, first) == 16);
static_assert(offsetof(CbpirType, second) == 20);
static_assert(offsetof(CbpirType, extra_start) == 24);
static_assert(offsetof(CbpirType, extra_len) == 28);

struct CbpirField {
    uint32_t name_sym;
    uint32_t type_id;
    uint32_t align;
    uint32_t flags;
};
static_assert(sizeof(CbpirField) == 16);
static_assert(offsetof(CbpirField, name_sym) == 0);
static_assert(offsetof(CbpirField, type_id) == 4);
static_assert(offsetof(CbpirField, align) == 8);
static_assert(offsetof(CbpirField, flags) == 12);

struct CbpirVariant {
    uint32_t name_sym;
    uint32_t params_start;
    uint32_t params_len;
    uint32_t tag;
};
static_assert(sizeof(CbpirVariant) == 16);
static_assert(offsetof(CbpirVariant, name_sym) == 0);
static_assert(offsetof(CbpirVariant, params_start) == 4);
static_assert(offsetof(CbpirVariant, params_len) == 8);
static_assert(offsetof(CbpirVariant, tag) == 12);

struct CbpirGlobal {
    uint8_t  kind;
    uint8_t  flags;
    uint16_t pad;
    uint32_t name_sym;
    uint32_t target_sym;
    uint32_t type_id;
    uint32_t extra_start;
    uint32_t extra_len;
    uint64_t context_id;
};
static_assert(sizeof(CbpirGlobal) == 32);
static_assert(offsetof(CbpirGlobal, kind) == 0);
static_assert(offsetof(CbpirGlobal, flags) == 1);
static_assert(offsetof(CbpirGlobal, pad) == 2);
static_assert(offsetof(CbpirGlobal, name_sym) == 4);
static_assert(offsetof(CbpirGlobal, target_sym) == 8);
static_assert(offsetof(CbpirGlobal, type_id) == 12);
static_assert(offsetof(CbpirGlobal, extra_start) == 16);
static_assert(offsetof(CbpirGlobal, extra_len) == 20);
static_assert(offsetof(CbpirGlobal, context_id) == 24);

struct CbpirFuncDecl {
    uint32_t name_sym;
    uint32_t link_sym;
    uint32_t export_sym;
    uint32_t ret_type;
    uint32_t params_start;
    uint32_t params_len;
    uint32_t decl_span;
    uint32_t tls_dtor_fn;
    uint32_t flags;
    uint32_t pod_index;
    uint64_t effect_mask;
};
static_assert(sizeof(CbpirFuncDecl) == 48);
static_assert(offsetof(CbpirFuncDecl, name_sym) == 0);
static_assert(offsetof(CbpirFuncDecl, link_sym) == 4);
static_assert(offsetof(CbpirFuncDecl, export_sym) == 8);
static_assert(offsetof(CbpirFuncDecl, ret_type) == 12);
static_assert(offsetof(CbpirFuncDecl, params_start) == 16);
static_assert(offsetof(CbpirFuncDecl, params_len) == 20);
static_assert(offsetof(CbpirFuncDecl, decl_span) == 24);
static_assert(offsetof(CbpirFuncDecl, tls_dtor_fn) == 28);
static_assert(offsetof(CbpirFuncDecl, flags) == 32);
static_assert(offsetof(CbpirFuncDecl, pod_index) == 36);
static_assert(offsetof(CbpirFuncDecl, effect_mask) == 40);

struct CbpirPod {
    uint32_t fn_id;
    uint32_t blocks_start;
    uint32_t blocks_len;
    uint32_t insts_start;
    uint32_t insts_len;
    uint32_t spans_start;
    uint32_t spans_len;
    uint32_t scopes_start;
    uint32_t scopes_len;
    uint32_t decl_span_id;
    uint32_t entry_block;
    uint32_t reserved;
};
static_assert(sizeof(CbpirPod) == 48);
static_assert(offsetof(CbpirPod, fn_id) == 0);
static_assert(offsetof(CbpirPod, blocks_start) == 4);
static_assert(offsetof(CbpirPod, blocks_len) == 8);
static_assert(offsetof(CbpirPod, insts_start) == 12);
static_assert(offsetof(CbpirPod, insts_len) == 16);
static_assert(offsetof(CbpirPod, spans_start) == 20);
static_assert(offsetof(CbpirPod, spans_len) == 24);
static_assert(offsetof(CbpirPod, scopes_start) == 28);
static_assert(offsetof(CbpirPod, scopes_len) == 32);
static_assert(offsetof(CbpirPod, decl_span_id) == 36);
static_assert(offsetof(CbpirPod, entry_block) == 40);
static_assert(offsetof(CbpirPod, reserved) == 44);

struct CbpirBlock {
    uint32_t insts_start;
    uint32_t insts_len;
    uint32_t tail_inst;
    uint32_t cleanups_start;
    uint32_t cleanups_len;
    uint32_t flags;
};
static_assert(sizeof(CbpirBlock) == 24);
static_assert(offsetof(CbpirBlock, insts_start) == 0);
static_assert(offsetof(CbpirBlock, insts_len) == 4);
static_assert(offsetof(CbpirBlock, tail_inst) == 8);
static_assert(offsetof(CbpirBlock, cleanups_start) == 12);
static_assert(offsetof(CbpirBlock, cleanups_len) == 16);
static_assert(offsetof(CbpirBlock, flags) == 20);

struct CbpirInst {
    uint16_t opcode;
    uint16_t flags;
    uint32_t result_id;
    uint32_t type_id;
    uint32_t op0;
    uint32_t op1;
    uint32_t op2;
    uint32_t span_id;
    uint32_t scope_id;
};
static_assert(sizeof(CbpirInst) == 32);
static_assert(offsetof(CbpirInst, opcode) == 0);
static_assert(offsetof(CbpirInst, flags) == 2);
static_assert(offsetof(CbpirInst, result_id) == 4);
static_assert(offsetof(CbpirInst, type_id) == 8);
static_assert(offsetof(CbpirInst, op0) == 12);
static_assert(offsetof(CbpirInst, op1) == 16);
static_assert(offsetof(CbpirInst, op2) == 20);
static_assert(offsetof(CbpirInst, span_id) == 24);
static_assert(offsetof(CbpirInst, scope_id) == 28);

struct CbpirConst {
    uint64_t bits_or_off;
    uint32_t len_or_hi;
    uint32_t type_id;
};
static_assert(sizeof(CbpirConst) == 16);
static_assert(offsetof(CbpirConst, bits_or_off) == 0);
static_assert(offsetof(CbpirConst, len_or_hi) == 8);
static_assert(offsetof(CbpirConst, type_id) == 12);

struct CbpirSpan {
    uint32_t line;
    uint16_t col;
    uint16_t file_id;
};
static_assert(sizeof(CbpirSpan) == 8);
static_assert(offsetof(CbpirSpan, line) == 0);
static_assert(offsetof(CbpirSpan, col) == 4);
static_assert(offsetof(CbpirSpan, file_id) == 6);

struct CbpirScope {
    uint32_t parent_id;
    uint32_t span_id;
};
static_assert(sizeof(CbpirScope) == 8);
static_assert(offsetof(CbpirScope, parent_id) == 0);
static_assert(offsetof(CbpirScope, span_id) == 4);

union CbpirSpanScopeSlot {
    CbpirSpan  span;
    CbpirScope scope;
};
static_assert(sizeof(CbpirSpanScopeSlot) == 8);

struct CbpirFile {
    uint32_t path_sym;
    uint32_t flags;
};
static_assert(sizeof(CbpirFile) == 8);
static_assert(offsetof(CbpirFile, path_sym) == 0);
static_assert(offsetof(CbpirFile, flags) == 4);

// ---------------------------------------------------------------------------
// Zero-Copy Read-Only View & O(1) Layout Validator
// ---------------------------------------------------------------------------
struct CbpirView {
    const CbpirHeader *header = nullptr;
    const char *strtab = nullptr;
    size_t strtab_len = 0;

    const CbpirSym *syms = nullptr;
    size_t sym_count = 0;

    const CbpirType *types = nullptr;
    size_t type_count = 0;

    const CbpirField *fields = nullptr;
    size_t field_count = 0;

    const CbpirVariant *variants = nullptr;
    size_t variant_count = 0;

    const CbpirGlobal *globals = nullptr;
    size_t global_count = 0;

    const CbpirFuncDecl *funcs = nullptr;
    size_t func_count = 0;

    const CbpirPod *pods = nullptr;
    size_t pod_count = 0;

    const CbpirBlock *blocks = nullptr;
    size_t block_count = 0;

    const CbpirInst *insts = nullptr;
    size_t inst_count = 0;

    const uint32_t *extra_u32 = nullptr;
    size_t extra_u32_count = 0;

    const CbpirConst *consts = nullptr;
    size_t const_count = 0;

    const CbpirSpanScopeSlot *span_scopes = nullptr;
    size_t span_scope_count = 0;

    const CbpirFile *files = nullptr;
    size_t file_count = 0;

    static constexpr uint64_t align8(uint64_t v) noexcept {
        return (v + 7u) & ~uint64_t{7u};
    }

    static bool parse(const uint8_t *blob, size_t size, CbpirView &out, const char **err = nullptr) noexcept {
        auto fail = [&](const char *msg) -> bool {
            if (err) *err = msg;
            return false;
        };
        if (!blob || size < CBPIR_PAYLOAD_OFFSET || (size & 7u) != 0u) {
            return fail("cbpir: invalid blob pointer, size, or 8-byte alignment");
        }
        if ((reinterpret_cast<uintptr_t>(blob) & 7u) != 0u) {
            return fail("cbpir: blob base pointer must be 8-byte aligned");
        }
        const auto *hdr = reinterpret_cast<const CbpirHeader *>(blob);
        if (hdr->magic != CBPIR_MAGIC) return fail("cbpir: bad magic");
        if (hdr->version != CBPIR_VERSION) return fail("cbpir: unsupported version");
        if (hdr->header_size != CBPIR_HEADER_SIZE) return fail("cbpir: bad header size");
        if (hdr->total_size != static_cast<uint64_t>(size)) return fail("cbpir: total_size mismatch");
        if (hdr->dir_offset != CBPIR_HEADER_SIZE) return fail("cbpir: bad dir_offset");
        if (hdr->section_count != CBPIR_SECTION_COUNT) return fail("cbpir: bad section_count");

        const auto *dirs = reinterpret_cast<const CbpirSectionDir *>(blob + hdr->dir_offset);
        uint64_t expected_off = CBPIR_PAYLOAD_OFFSET;
        for (uint32_t i = 0; i < CBPIR_SECTION_COUNT; ++i) {
            const auto &d = dirs[i];
            const uint32_t stride = CBPIR_SECTION_STRIDES[i];
            if (d.kind != i + 1u || d.stride != stride || d.offset != expected_off) {
                return fail("cbpir: invalid section directory entry");
            }
            if (d.count > (static_cast<uint64_t>(size) - expected_off) / stride) {
                return fail("cbpir: section overflows blob");
            }
            const uint64_t end = expected_off + d.count * stride;
            const uint64_t next = align8(end);
            if (next > static_cast<uint64_t>(size)) return fail("cbpir: section alignment overflows blob");
            for (uint64_t p = end; p < next; ++p) {
                if (blob[p] != 0u) return fail("cbpir: non-zero alignment padding");
            }
            expected_off = next;
        }
        if (expected_off != static_cast<uint64_t>(size)) {
            return fail("cbpir: trailing bytes after final section");
        }

        out.header = hdr;
        out.strtab = reinterpret_cast<const char *>(blob + dirs[0].offset);
        out.strtab_len = static_cast<size_t>(dirs[0].count);
        out.syms = reinterpret_cast<const CbpirSym *>(blob + dirs[1].offset);
        out.sym_count = static_cast<size_t>(dirs[1].count);
        out.types = reinterpret_cast<const CbpirType *>(blob + dirs[2].offset);
        out.type_count = static_cast<size_t>(dirs[2].count);
        out.fields = reinterpret_cast<const CbpirField *>(blob + dirs[3].offset);
        out.field_count = static_cast<size_t>(dirs[3].count);
        out.variants = reinterpret_cast<const CbpirVariant *>(blob + dirs[4].offset);
        out.variant_count = static_cast<size_t>(dirs[4].count);
        out.globals = reinterpret_cast<const CbpirGlobal *>(blob + dirs[5].offset);
        out.global_count = static_cast<size_t>(dirs[5].count);
        out.funcs = reinterpret_cast<const CbpirFuncDecl *>(blob + dirs[6].offset);
        out.func_count = static_cast<size_t>(dirs[6].count);
        out.pods = reinterpret_cast<const CbpirPod *>(blob + dirs[7].offset);
        out.pod_count = static_cast<size_t>(dirs[7].count);
        out.blocks = reinterpret_cast<const CbpirBlock *>(blob + dirs[8].offset);
        out.block_count = static_cast<size_t>(dirs[8].count);
        out.insts = reinterpret_cast<const CbpirInst *>(blob + dirs[9].offset);
        out.inst_count = static_cast<size_t>(dirs[9].count);
        out.extra_u32 = reinterpret_cast<const uint32_t *>(blob + dirs[10].offset);
        out.extra_u32_count = static_cast<size_t>(dirs[10].count);
        out.consts = reinterpret_cast<const CbpirConst *>(blob + dirs[11].offset);
        out.const_count = static_cast<size_t>(dirs[11].count);
        out.span_scopes = reinterpret_cast<const CbpirSpanScopeSlot *>(blob + dirs[12].offset);
        out.span_scope_count = static_cast<size_t>(dirs[12].count);
        out.files = reinterpret_cast<const CbpirFile *>(blob + dirs[13].offset);
        out.file_count = static_cast<size_t>(dirs[13].count);
        return true;
    }

    std::string_view sym_str(uint32_t sym_id) const noexcept {
        if (sym_id >= sym_count) return {};
        const auto &s = syms[sym_id];
        if (static_cast<size_t>(s.str_off) + static_cast<size_t>(s.str_len) > strtab_len) return {};
        return std::string_view(strtab + s.str_off, s.str_len);
    }

    CbpirSpan span_at(uint32_t idx) const noexcept {
        CbpirSpan s{};
        if (idx < span_scope_count) std::memcpy(&s, &span_scopes[idx], sizeof(CbpirSpan));
        return s;
    }

    CbpirScope scope_at(uint32_t idx) const noexcept {
        CbpirScope s{CBPIR_NONE, CBPIR_NONE};
        if (idx < span_scope_count) std::memcpy(&s, &span_scopes[idx], sizeof(CbpirScope));
        return s;
    }
};

} // namespace kova::cbpir

#endif // KOVA_CBPIR_WIRE_CONTRACT_H
