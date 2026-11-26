#pragma once

#include "keel/frontend/token.hpp"
#include "keel/sema/type.hpp"
#include "keel/sema/pattern.hpp"

#include <memory>
#include <ostream>
#include <string>
#include <unordered_map>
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
struct IrSizeOf { sema::SemTypeId subject = sema::kInvalidType; };
struct IrVar { std::string name; };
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
struct IrCast { IrExprPtr expr; sema::SemTypeId target = sema::kInvalidType; };
struct IrCall { std::string callee; std::vector<IrExprPtr> args; bool must_tail = false; };
struct IrFnAddr { std::string target; };
struct IrIndirectCall { IrExprPtr callee; std::vector<IrExprPtr> args; };
struct IrSpawnClosure {
    bool scoped;
    IrExprPtr handle;
    std::string target;
    std::vector<IrExprPtr> captures;
    IrExprPtr environment;  // KIR2 supplies a trampoline and an existing box.
};
struct IrHeapBox {
    enum class Operation { Allocate, Load, Free };
    Operation operation;
    IrExprPtr operand;
};
struct IrChannelSlot {
    enum class Operation { Pack, Unpack, Discard };
    Operation operation;
    sema::SemTypeId element;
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
    sema::SemTypeId enum_type = sema::kInvalidType;
    std::vector<std::string> bindings;
    std::vector<sema::SemTypeId> binding_types;
    std::vector<IrStmtPtr> body_stmts;
    IrExprPtr body_tail;
    std::optional<sema::PatternPlan> plan{};
    IrExprPtr guard{};
};
struct IrMatch {
    IrExprPtr scrutinee;
    std::vector<IrMatchArm> arms;
};
struct IrSelectArm {
    enum class Kind { Recv, Send, Tick, Canceled };
    Kind kind;
    IrExprPtr operand;
    IrExprPtr payload;
    std::string binder;
    IrExprPtr body;
    sema::SemTypeId element = sema::kInvalidType;
    sema::SemTypeId recv_type = sema::kInvalidType;
};
struct IrSelect {
    std::vector<IrSelectArm> arms;
};
struct IrContextGet {
    uint64_t context_type_id = 0;
    sema::SemTypeId value_type = sema::kInvalidType;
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
    };
    IrExprPtr mem_push;  // optional `with (mem: arena)`
    size_t mem_position = 0;
    std::vector<PushItem> pushes;
    std::vector<IrStmtPtr> body_stmts;
    IrExprPtr body_tail;
};

struct IrExpr {
    sema::SemTypeId type = sema::kInvalidType;
    std::variant<
        IrIntLit, IrFloatLit, IrStringLit, IrBoolLit, IrVoidLit, IrSizeOf,
        IrVar, IrEnumLit, IrWidenError, IrUnary, IrBinary, IrIntOp, IrCast, IrCall, IrFnAddr, IrIndirectCall,
        IrSpawnClosure, IrHeapBox, IrChannelSlot, IrField,
        IrStructLit, IrSliceLit, IrSliceLen, IrSliceByte, IrSliceSub, IrTemplate, IrNew, IrWrap, IrTry, IrOrelse, IrCatch, IrIfExpr, IrMatch, IrSelect, IrContextGet, IrWithExpr, IrMakeDyn, IrDynCall>
        kind;
};

struct IrLet {
    std::string name;
    sema::SemTypeId type = sema::kInvalidType;
    bool is_mut = false;
    IrExprPtr init;
};
struct IrLetPattern { sema::PatternPlan plan; IrExprPtr init; };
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
struct IrDeferCapture { std::string name; };
struct IrBlock {
    std::vector<IrStmtPtr> stmts;
    std::string defer_capture{};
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
struct IrForGenerator {
    std::string target;
    std::string frame;
    std::string binding;
    sema::SemTypeId item = sema::kInvalidType;
    sema::SemTypeId error = sema::kInvalidType;
    std::vector<IrExprPtr> arguments;
    std::vector<IrStmtPtr> body;
    std::vector<IrStmtPtr> cleanup_on_error;
};
struct IrYield {
    IrExprPtr value;
    std::vector<IrStmtPtr> cleanup_on_drop;
};
struct IrGeneratorDrop { std::string frame; };
struct IrBreak {};
struct IrContinue {};
struct IrContextPop {
    uint64_t context_type_id = 0;
};
struct IrMemPop {};

struct IrStmt {
    std::variant<IrLet, IrLetPattern, IrAssign, IrReturn, IrExprStmt, IrDeferCapture, IrBlock, IrIf, IrWhile, IrForRange, IrForGenerator, IrYield, IrGeneratorDrop, IrBreak, IrContinue, IrContextPop, IrMemPop> kind;
};

struct IrParam {
    std::string name;
    sema::SemTypeId type = sema::kInvalidType;
};

struct IrGenerator {
    sema::SemTypeId item = sema::kInvalidType;
    sema::SemTypeId error = sema::kInvalidType;
    std::vector<std::string> dependencies;
};

struct IrFunction {
    std::string name;
    std::vector<IrParam> params;
    sema::SemTypeId ret_type = sema::kInvalidType;
    bool is_extern = false;
    std::vector<IrStmtPtr> body;
    bool from_metadata = false;
    std::string export_symbol{};
    enum class Inline { Default, Hint, Always, Never } inline_mode = Inline::Default;
    bool cold = false;
    bool hot = false;
    std::optional<IrGenerator> generator{};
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
    const sema::TypePool* types = nullptr;
    std::vector<sema::SemTypeId> struct_types;
    std::vector<sema::SemTypeId> enum_types;
    std::vector<IrVtable> vtables;
    std::vector<IrFunction> functions;
    std::unordered_map<std::string, std::vector<std::string>> manager_policies{};
};

void dump_ir(const IrModule& mod, std::ostream& out);

}  // namespace keel::ir
