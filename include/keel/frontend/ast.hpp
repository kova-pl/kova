#pragma once

#include "keel/common/arena.hpp"
#include "keel/common/source.hpp"
#include "keel/frontend/token.hpp"

#include <ostream>
#include <optional>
#include <string>
#include <variant>
#include <map>
#include <vector>

namespace keel {

struct TypeTag {};
struct ExprTag {};
struct StmtTag {};
struct DeclTag {};
struct PatternTag {};

using TypeId = Handle<TypeTag>;
using ExprId = Handle<ExprTag>;
using StmtId = Handle<StmtTag>;
using DeclId = Handle<DeclTag>;
using PatternId = Handle<PatternTag>;

struct AnnotationArgument {
    std::string name;
    ExprId value{};
};

struct Annotation {
    Span span{};
    std::string name;
    std::vector<std::string> args;
    std::vector<AnnotationArgument> arguments{};
};

struct TypeParam {
    Span span{};
    std::string name;
    std::vector<TypeId> bounds;
    TypeId const_type{};
};

struct Param {
    Span span{};
    bool is_mut = false;
    bool is_own = false;
    bool is_move = false;
    std::string name;
    TypeId type{};
};

// ---------------- Types ----------------
struct NamedType {
    std::vector<std::string> path;
    std::vector<TypeId> type_args;
};
struct SliceType {
    bool is_mut = false;
    TypeId elem{};
};
struct FixedArrayType { ExprId length{}; TypeId element{}; };
struct ConstArgumentType { ExprId value{}; };
struct AssociatedArgumentType { std::string name; TypeId value{}; };
struct DynType {
    TypeId trait_type{};
    bool is_own = false;
};
enum class RefCap : uint8_t { Any, Mut, Frozen, TempRo };

inline std::string_view ref_prefix(RefCap cap) {
    switch (cap) {
        case RefCap::Mut: return "ref mut ";
        case RefCap::Frozen: return "ref frozen ";
        default: return "ref ";
    }
}

struct RefType {
    TypeId inner{};
    RefCap cap = RefCap::Any;
};

enum Effect : uint8_t {
    NoSuspend = 0x01,
    NoAlloc = 0x02,
    Pure = 0x04,
};

inline uint8_t effect_annotation(std::string_view name) {
    if (name == "no_suspend") return NoSuspend;
    if (name == "no_alloc") return NoAlloc;
    if (name == "pure") return Pure;
    return 0;
}

inline uint8_t effect_mask(const std::vector<Annotation>& annotations) {
    uint8_t mask = 0;
    for (const auto& annotation : annotations) mask |= effect_annotation(annotation.name);
    return mask;
}

struct FnType {
    uint8_t effects = 0;
    std::vector<TypeId> params;
    TypeId ret{};
};
struct UnionType {
    std::vector<TypeId> members;
};
struct VoidType {};
struct ErrorType {};

struct TypeNode {
    Span span{};
    std::variant<NamedType, SliceType, FixedArrayType, ConstArgumentType, AssociatedArgumentType, DynType, RefType, FnType, UnionType, VoidType, ErrorType> kind;
};

// ---------------- Match Patterns ----------------
struct WildcardPat {};
struct IntPat { std::string literal; bool negative = false; bool character = false; };
struct BoolPat { bool value = false; };
enum class BindingMode { Read, Mut, Move };
struct BindPat { std::string name; BindingMode mode = BindingMode::Read; };
struct VariantPat {
    std::string enum_name;
    std::string variant;
    std::vector<PatternId> payload;
    bool explicit_variant = false;
};
struct StructPat {
    std::string name;
    std::vector<std::pair<std::string, PatternId>> fields;
    bool has_rest = false;
};
struct SlicePat {
    struct Segment {
        PatternId pattern;
        std::string width;
        bool is_rest = false;
    };
    std::vector<Segment> elements;
};
struct OrPat { std::vector<PatternId> alternatives; };

struct MatchPattern {
    Span span{};
    std::variant<WildcardPat, IntPat, BoolPat, BindPat, VariantPat, StructPat, SlicePat, OrPat> kind;
};

// ---------------- Expressions ----------------
struct IntExpr { std::string text; };
struct FloatExpr { std::string text; };
struct StringExpr { std::string text; };
struct CharExpr { std::string text; };
enum class TemplateTag { Format, Sql, Command, Log };
struct TemplateHole {
    ExprId expr;
    std::string spec;
    Span span;
};
struct TemplateExpr {
    TemplateTag tag;
    std::vector<std::string> parts;
    std::vector<TemplateHole> holes;
    bool error_recipe = false;
};
struct BoolExpr { bool value = false; };
struct VoidExpr {};
struct ContextExpr {};
struct InvariantExpr { ExprId condition; };
struct BranchHintExpr { ExprId condition; bool likely; };
struct ComptimeExpr { ExprId operand; };
using ConstantValue = std::variant<std::monostate, int64_t, bool, double, std::string>;
struct ConstantExpr { ConstantValue value; };
struct InferredVariantExpr { std::string name; };
struct IdentExpr {
    std::vector<std::string> path;
    std::vector<TypeId> type_args;
    std::vector<std::string> imported_path{};
};
struct UnaryExpr {
    TokenKind op = TokenKind::Invalid;
    ExprId operand{};
};
struct NewExpr {
    ExprId operand{};
    ExprId manager{};
};
struct BinaryExpr {
    TokenKind op = TokenKind::Invalid;
    ExprId lhs{};
    ExprId rhs{};
};
struct CastExpr {
    ExprId expr{};
    TypeId target{};
};
struct CallExpr {
    ExprId callee{};
    std::vector<ExprId> args;
    std::vector<bool> mut_args{};
};
struct IndexExpr {
    ExprId base{};
    ExprId index{};
    std::vector<TypeId> type_args{};
};
struct FieldExpr {
    ExprId base{};
    std::string field;
    std::vector<TypeId> type_args;
};
struct StructLitField {
    std::string name;
    ExprId value{};
};
struct StructLitExpr {
    std::vector<std::string> path;
    std::vector<TypeId> type_args;
    std::vector<StructLitField> fields;
    ExprId spread_base{};  // optional `..base`
};
struct ArrayLitExpr {
    std::vector<ExprId> elems;
    bool reflected_fields = false;
};
struct ClosureExpr {
    std::vector<std::string> params;
    ExprId body{};
    std::vector<TypeId> param_types;
    TypeId ret{};
    uint8_t effects = 0;
};
struct CatchExpr {
    ExprId lhs{};
    std::string err_binding;  // "_" or ident
    ExprId handler{};
};
struct BlockExpr {
    bool is_unsafe = false;
    std::vector<StmtId> stmts;
    ExprId tail{};
};
struct IfExpr {
    ExprId cond{};
    ExprId then_branch{};
    ExprId else_branch{};
};
struct MatchArm {
    Span span{};
    PatternId pat;
    ExprId guard{};
    ExprId body{};
};
struct MatchExpr {
    ExprId scrutinee{};
    std::vector<MatchArm> arms;
    bool from_if_let = false;
};
enum class SelectArmKind { Recv, Send, Tick, Canceled };
struct SelectArm {
    Span span{};
    SelectArmKind kind = SelectArmKind::Canceled;
    ExprId operand{};
    ExprId payload{};
    std::string binder;
    ExprId body{};
};
struct SelectExpr { std::vector<SelectArm> arms; };
struct WithBinding {
    std::string name;  // built-in slot or named key, empty for memory-manager shorthand
    ExprId value{};
};
struct WithExpr {
    std::vector<WithBinding> bindings;
    ExprId body{};
};
struct ErrorExpr {};

struct ExprNode {
    Span span{};
    std::variant<
        IntExpr, FloatExpr, StringExpr, CharExpr, BoolExpr, VoidExpr, ContextExpr, InferredVariantExpr,
        IdentExpr, UnaryExpr, NewExpr, BinaryExpr, CastExpr, CallExpr, IndexExpr, FieldExpr,
        StructLitExpr, ArrayLitExpr, ClosureExpr, CatchExpr, BlockExpr, IfExpr,
        MatchExpr, SelectExpr, WithExpr, ComptimeExpr, ConstantExpr, BranchHintExpr, TemplateExpr, InvariantExpr, ErrorExpr>
        kind;
    size_t import_scope = 0;  // One-based source import index, when lazy imports are present.
};

// ---------------- Statements ----------------
struct LetStmt {
    bool is_mut = false;
    std::string name;
    std::vector<std::string> tuple_bindings;
    TypeId type{};
    ExprId init{};
    PatternId pattern{};
    bool is_using = false;
};
struct AssignStmt {
    TokenKind op = TokenKind::Eq;
    ExprId target{};
    ExprId value{};
};
struct ReturnStmt {
    ExprId value{};
};
struct DeferStmt {
    ExprId expr{};
    bool error_only = false;
};
struct WhileStmt {
    ExprId cond{};
    ExprId body{};
};
struct ForStmt {
    std::string binding;
    ExprId iter{};
    ExprId body{};
};
struct BreakStmt {};
struct ContinueStmt {};
struct ExprStmt {
    ExprId expr{};
};

struct StmtNode {
    Span span{};
    std::variant<
        LetStmt, AssignStmt, ReturnStmt, DeferStmt,
        WhileStmt, ForStmt, BreakStmt, ContinueStmt, ExprStmt>
        kind;
    std::vector<Annotation> annotations{};
};

// ---------------- Declarations ----------------
struct FieldDecl {
    Span span{};
    bool is_pub = false;
    std::vector<Annotation> annotations;
    std::string name;
    TypeId type{};
    ExprId default_value{};
    std::string default_source{};
};

struct StructDecl {
    bool is_pub = false;
    std::vector<Annotation> annotations;
    std::string name;
    std::vector<TypeParam> type_params;
    std::vector<FieldDecl> fields;
};

struct EnumVariant {
    Span span{};
    std::string name;
    std::vector<TypeId> tuple_fields;
    std::vector<FieldDecl> struct_fields;
    std::vector<Annotation> annotations;
};

struct EnumDecl {
    bool is_pub = false;
    std::vector<Annotation> annotations;
    std::string name;
    std::vector<TypeParam> type_params;
    std::vector<EnumVariant> variants;
};

struct FnDecl {
    // Build hook validation still reads this flag. The lexer rejects generators.
    static constexpr bool is_generator = false;

    bool is_pub = false;
    bool is_comptime = false;
    bool is_extern = false;
    std::string extern_abi;
    std::vector<Annotation> annotations;
    std::string name;
    std::vector<TypeParam> type_params;
    std::vector<Param> params;
    TypeId ret_type{};
    ExprId body{};
    bool from_metadata = false;
    std::string comptime_source{};
};

struct AssociatedType {
    std::string name;
    TypeId value{};
    TypeId bound{};
    Span span{};
};

struct TraitDecl {
    bool is_pub = false;
    std::vector<Annotation> annotations;
    std::string name;
    std::vector<TypeParam> type_params;
    std::vector<DeclId> methods;
    std::vector<AssociatedType> associated_types;
    std::vector<TypeId> supertraits{};
};

struct ImplDecl {
    std::vector<Annotation> annotations;
    std::vector<TypeParam> type_params;
    TypeId trait_type{};
    TypeId target_type{};
    std::vector<DeclId> methods;
    std::vector<AssociatedType> associated_types;
};

struct GlobalDecl {
    bool is_pub = false;
    LetStmt binding;
    std::vector<Annotation> annotations;
    uint64_t context_id = 0;
    bool is_const = false;
};

struct TypeAliasDecl {
    bool is_pub = false;
    std::vector<Annotation> annotations;
    std::string name;
    std::vector<TypeParam> type_params;
    TypeId target{};
};

struct TestDecl {
    TokenKind kind = TokenKind::KwTest;
    std::vector<Annotation> annotations;
    std::string name;
    ExprId body{};
};

struct DeclNode {
    Span span{};
    std::variant<StructDecl, EnumDecl, FnDecl, TraitDecl, ImplDecl, TypeAliasDecl, TestDecl, GlobalDecl> kind;
    std::string doc_comment{};
    std::string package_name{};
    std::optional<Span> generated_from{};
    std::string source_path{};
};

struct ImportDecl {
    Span span{};
    std::vector<std::string> path;
    std::string alias;
    std::vector<std::string> items;
    std::map<std::string, std::string> item_aliases{};
    bool is_lazy = false;
};

struct SourceImports {
    std::string source_path;
    std::vector<std::string> package_path;
    std::vector<ImportDecl> imports;
};

struct AstContext {
    Pool<TypeNode> types;
    Pool<ExprNode> exprs;
    Pool<StmtNode> stmts;
    Pool<DeclNode> decls;
    Pool<MatchPattern> patterns;
    std::vector<SourceImports> source_imports;

    PatternId add_pattern(MatchPattern node) { return PatternId{patterns.emplace(std::move(node))}; }
    TypeId add_type(TypeNode node) { return TypeId{types.emplace(std::move(node))}; }
    ExprId add_expr(ExprNode node) { return ExprId{exprs.emplace(std::move(node))}; }
    StmtId add_stmt(StmtNode node) { return StmtId{stmts.emplace(std::move(node))}; }
    DeclId add_decl(DeclNode node) { return DeclId{decls.emplace(std::move(node))}; }
};

struct ImportedDynContract {
    std::string package;
    TypeId type{};
    std::vector<DeclId> slots;
};

struct FileAst {
    std::vector<std::string> module_docs;
    std::vector<std::string> package_path;
    std::vector<ImportDecl> imports;
    std::vector<DeclId> decls;
    std::vector<Annotation> package_annotations;
    std::map<std::string, std::vector<Annotation>> module_annotations{};
    std::vector<ImportedDynContract> imported_dyn_contracts{};
};

void dump_ast(const AstContext& ctx, const FileAst& file, std::ostream& out);

}  // namespace keel
