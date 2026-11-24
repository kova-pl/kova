#pragma once

#include "keel/frontend/token.hpp"
#include "keel/sema/type.hpp"

#include <memory>
#include <ostream>
#include <string>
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
struct IrVar { std::string name; };
struct IrEnumLit { std::string enum_name; std::string variant; };
struct IrUnary { TokenKind op = TokenKind::Invalid; IrExprPtr operand; };
struct IrBinary { TokenKind op = TokenKind::Invalid; IrExprPtr lhs; IrExprPtr rhs; };
struct IrCall { std::string callee; std::vector<IrExprPtr> args; };
struct IrField { IrExprPtr base; std::string field; };
struct IrStructLit {
    std::string struct_name;
    std::vector<std::pair<std::string, IrExprPtr>> fields;
};
struct IrWrap {
    enum class Kind : uint8_t { Ok, Err, Some, None };
    Kind kind = Kind::Ok;
    IrExprPtr value;  // null for None
};
struct IrTry { IrExprPtr expr; };
struct IrOrelse { IrExprPtr lhs; IrExprPtr fallback; };
struct IrCatch {
    IrExprPtr lhs;
    std::string err_binding;
    std::vector<IrStmtPtr> handler_stmts;
    IrExprPtr handler_tail;
};

struct IrExpr {
    sema::SemTypeId type = sema::kInvalidType;
    std::variant<
        IrIntLit, IrFloatLit, IrStringLit, IrBoolLit, IrVoidLit,
        IrVar, IrEnumLit, IrUnary, IrBinary, IrCall, IrField,
        IrStructLit, IrWrap, IrTry, IrOrelse, IrCatch>
        kind;
};

struct IrLet {
    std::string name;
    sema::SemTypeId type = sema::kInvalidType;
    bool is_mut = false;
    IrExprPtr init;
};
struct IrAssign {
    TokenKind op = TokenKind::Eq;
    IrExprPtr target;
    IrExprPtr value;
};
struct IrReturn {
    IrExprPtr value;  // optional
};
struct IrExprStmt {
    IrExprPtr expr;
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

struct IrStmt {
    std::variant<IrLet, IrAssign, IrReturn, IrExprStmt, IrBlock, IrIf, IrWhile> kind;
};

struct IrParam {
    std::string name;
    sema::SemTypeId type = sema::kInvalidType;
};

struct IrFunction {
    std::string name;
    std::vector<IrParam> params;
    sema::SemTypeId ret_type = sema::kInvalidType;
    std::vector<IrStmtPtr> body;
};

struct IrModule {
    std::string package_name;
    const sema::TypePool* types = nullptr;
    std::vector<sema::SemTypeId> struct_types;
    std::vector<sema::SemTypeId> enum_types;
    std::vector<IrFunction> functions;
};

void dump_ir(const IrModule& mod, std::ostream& out);

}  // namespace keel::ir
