#pragma once

#include "keel/common/source.hpp"
#include "keel/common/token_kind.hpp"
#include "keel/kir/pattern.hpp"
#include "keel/kir/type.hpp"

#include <cstdint>
#include <memory>
#include <optional>
#include <ostream>
#include <string>
#include <unordered_map>
#include <utility>
#include <variant>
#include <vector>

namespace keel::ir {

struct IrExpr;
struct IrStmt;
using IrExprPtr = std::unique_ptr<IrExpr>;
using IrStmtPtr = std::unique_ptr<IrStmt>;

struct IrIntLit { int64_t value = 0; };
struct IrFloatLit { double value = 0.0; };
struct IrStringLit { std::string value; };
struct IrBoolLit { bool value = false; };
struct IrVoidLit {};
struct IrSizeOf { kir::SemTypeId subject = kir::kInvalidType; };
struct IrVar { std::string name; };
struct IrDisarm { IrExprPtr value; std::string cleanup; };
struct IrEnumLit {
    std::string enum_name;
    std::string variant;
    int32_t tag = 0;
    std::vector<IrExprPtr> payload;
};
struct IrWidenError {
    int32_t member_index = 0;
    IrExprPtr inner;
};
struct IrUnary { TokenKind op = TokenKind::Invalid; IrExprPtr operand; };
struct IrBinary { TokenKind op = TokenKind::Invalid; IrExprPtr lhs; IrExprPtr rhs; };
struct IrIntOp {
    std::string op_name;  // wrapping_add, checked_add, saturating_add, ...
    IrExprPtr lhs;
    IrExprPtr rhs;
};
struct IrCast { IrExprPtr expr; kir::SemTypeId target = kir::kInvalidType; };
struct IrCall {
    std::string callee;
    std::vector<IrExprPtr> args;
    bool must_tail = false;
    std::vector<bool> borrow_args{};
    bool lazy_import = false;
};
struct IrFnAddr { std::string target; };
struct IrIndirectCall { IrExprPtr callee; std::vector<IrExprPtr> args; };
struct IrSpawnClosure {
    bool scoped;
    IrExprPtr handle;
    std::string target;
    std::vector<IrExprPtr> captures;
    IrExprPtr environment;  // KIR2 supplies a trampoline and an existing box.
};
struct IrIsolate {
    std::string target;
    std::vector<IrExprPtr> captures;
};
struct IrHeapBox {
    enum class Operation { Allocate, Load, Free };
    Operation operation;
    IrExprPtr operand;
};
struct IrChannelSlot {
    enum class Operation { Pack, Unpack, Discard };
    Operation operation;
    kir::SemTypeId element;
    IrExprPtr operand;
};
struct IrField { IrExprPtr base; std::string field; uint32_t field_index = 0; };
struct IrStructLit {
    std::string struct_name;
    std::vector<std::pair<std::string, IrExprPtr>> fields;
    IrExprPtr spread_base;  // optional `..base`
};
struct IrSliceLit { std::vector<IrExprPtr> elements; };
struct IrSliceLen { IrExprPtr base; };
struct IrSliceByte { IrExprPtr base; IrExprPtr index; };
struct IrSliceSub { IrExprPtr base; IrExprPtr start; IrExprPtr end; };
struct IrTemplate {
    std::vector<std::string> parts;
    std::vector<IrExprPtr> values;
    std::vector<std::string> specs;
    bool log = false;
};
struct IrNew {
    IrExprPtr init;
    IrExprPtr manager;  // absent for the current context manager
};
struct IrEvacuate {
    IrExprPtr value;
    bool use_outer_manager;
};
struct IrWrap {
    enum class Kind : uint8_t { Ok, Err, Some, None };
    Kind kind = Kind::Ok;
    IrExprPtr value;
};
struct IrTry {
    IrExprPtr expr;
    std::vector<IrStmtPtr> cleanup_on_err;
};
struct IrOrelse { IrExprPtr lhs; std::vector<IrStmtPtr> fallback_stmts; IrExprPtr fallback; };
struct IrCatch {
    IrExprPtr lhs;
    std::string err_binding;
    std::vector<IrStmtPtr> handler_stmts;
    IrExprPtr handler_tail;
};
struct IrIfExpr {
    IrExprPtr cond;
    std::vector<IrStmtPtr> then_stmts;
    IrExprPtr then_tail;
    std::vector<IrStmtPtr> else_stmts;
    IrExprPtr else_tail;
};
struct IrMatchArm {
    enum class PatKind : uint8_t { Wildcard, Int, Bool, Some, None, Ok, Err, EnumVariant, ErrorUnionVariant };
    PatKind pat_kind = PatKind::Wildcard;
    int64_t int_val = 0;
    int32_t union_member_idx = -1;
    kir::SemTypeId enum_type = kir::kInvalidType;
    std::vector<std::string> bindings;
    std::vector<kir::SemTypeId> binding_types;
    std::vector<IrStmtPtr> body_stmts;
    IrExprPtr body_tail;
    std::optional<kir::PatternPlan> plan{};
    IrExprPtr guard{};
};
struct IrMatch {
    IrExprPtr scrutinee;
    std::vector<IrMatchArm> arms;
    bool snapshot_enum = false;
};
struct IrSelectArm {
    enum class Kind { Recv, Send, Tick, Canceled };
    Kind kind;
    IrExprPtr operand;
    IrExprPtr payload;
    std::string binder;
    IrExprPtr body;
    kir::SemTypeId element = kir::kInvalidType;
    kir::SemTypeId recv_type = kir::kInvalidType;
};
struct IrSelect {
    std::vector<IrSelectArm> arms;
};
struct IrContextGet {
    uint64_t context_type_id = 0;
    kir::SemTypeId value_type = kir::kInvalidType;
    IrExprPtr key;  // absent for an immediate KIR2 key ID
};
struct IrMakeDyn {
    std::string trait_name;
    std::string concrete_struct;
    IrExprPtr value;
};
struct IrDynCall {
    std::string trait_name;
    uint32_t method_index = 0;
    IrExprPtr receiver;
    std::vector<IrExprPtr> args;
};
struct IrWithExpr {
    struct PushItem {
        uint64_t context_type_id = 0;
        IrExprPtr value;
        enum class Slot { Context, Task, Error } slot = Slot::Context;
        std::string decision{};
        kir::SemTypeId decision_type = kir::kInvalidType;
        kir::SemTypeId trap_info = kir::kInvalidType;
        std::string trap_observer{};
    };
    IrExprPtr mem_push;  // optional `with (mem: arena)`
    size_t mem_position = 0;
    std::vector<PushItem> pushes;
    std::vector<IrStmtPtr> body_stmts;
    IrExprPtr body_tail;
    struct Island {
        std::string binder;
        kir::SemTypeId root_type = kir::kInvalidType;
        bool pin = false;
        bool push_manager = false;
    };
    Island island{};
    IrExprPtr island_handle{};
    bool save_evacuation_destination = false;
};

struct IrExpr {
    kir::SemTypeId type = kir::kInvalidType;
    std::variant<
        IrIntLit, IrFloatLit, IrStringLit, IrBoolLit, IrVoidLit, IrSizeOf,
        IrVar, IrDisarm, IrEnumLit, IrWidenError, IrUnary, IrBinary, IrIntOp, IrCast, IrCall, IrFnAddr, IrIndirectCall,
        IrSpawnClosure, IrIsolate, IrHeapBox, IrChannelSlot, IrField,
        IrStructLit, IrSliceLit, IrSliceLen, IrSliceByte, IrSliceSub, IrTemplate, IrNew, IrEvacuate, IrWrap, IrTry, IrOrelse, IrCatch, IrIfExpr, IrMatch, IrSelect, IrContextGet, IrWithExpr, IrMakeDyn, IrDynCall>
        kind;
};

struct IrLet {
    std::string name;
    kir::SemTypeId type = kir::kInvalidType;
    bool is_mut = false;
    IrExprPtr init;
};
struct IrLetPattern { kir::PatternPlan plan; IrExprPtr init; };
struct IrAssign {
    TokenKind op = TokenKind::Eq;
    IrExprPtr target;
    IrExprPtr value;
    Span span{};
};
struct IrReturn {
    IrExprPtr value;
};
struct IrExprStmt {
    IrExprPtr expr;
};
struct IrCleanupPush {
    enum class Kind { Defer, Errdefer, Using };
    std::string name;
    Kind kind;
    IrExprPtr body;
};
struct IrCleanupRun {
    std::string name;
    bool error = false;
    std::string result{};
    bool error_only = false;
};
struct IrBlock {
    std::vector<IrStmtPtr> stmts;
};
struct IrIf {
    IrExprPtr cond;
    std::vector<IrStmtPtr> then_stmts;
    std::vector<IrStmtPtr> else_stmts;
};
struct IrWhile {
    IrExprPtr cond;
    std::vector<IrStmtPtr> body;
};
struct IrForRange {
    std::string binding;
    IrExprPtr start;
    IrExprPtr end;
    bool inclusive = false;
    std::vector<IrStmtPtr> body;
};
struct IrBreak {};
struct IrContinue {};
struct IrContextPop {
    uint64_t context_type_id = 0;
};
struct IrMemPop {};

struct IrStmt {
    std::variant<IrLet, IrLetPattern, IrAssign, IrReturn, IrExprStmt, IrCleanupPush, IrCleanupRun, IrBlock, IrIf, IrWhile, IrForRange, IrBreak, IrContinue, IrContextPop, IrMemPop> kind;
};

struct IrParam {
    std::string name;
    kir::SemTypeId type = kir::kInvalidType;
    bool borrowed = false;
};

struct IrFunction {
    std::string name;
    std::vector<IrParam> params;
    kir::SemTypeId ret_type = kir::kInvalidType;
    bool is_extern = false;
    std::vector<IrStmtPtr> body;
    bool from_metadata = false;
    bool wasm_math_intrinsic = false;
    std::string export_symbol{};
    enum class Inline { Default, Hint, Always, Never } inline_mode = Inline::Default;
    bool cold = false;
    bool hot = false;
    bool borrow_mut_self = false;
    std::string package_name{};
};

struct IrVtable {
    std::string global_name;
    std::string trait_name;
    std::string concrete_struct;
    std::vector<std::string> method_fns;
};

struct IrModule {
    std::string package_name;
    const kir::TypePool* types = nullptr;
    std::vector<kir::SemTypeId> struct_types;
    std::vector<kir::SemTypeId> enum_types;
    std::vector<IrVtable> vtables;
    std::vector<IrFunction> functions;
    std::unordered_map<std::string, std::vector<std::string>> manager_policies{};
};

void dump_ir(const IrModule& mod, std::ostream& out);

}  // namespace keel::ir
