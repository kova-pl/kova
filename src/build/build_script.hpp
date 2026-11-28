#pragma once

#include "keel/build/detail/source_imports.hpp"
#include "keel/common/arena.hpp"

#include <variant>

namespace keel::build::detail::build_script {

using ExprId = Handle<struct ExprTag>;
using StmtId = Handle<struct StmtTag>;

// Keep only the syntax needed by the build evaluator. Recognize excluded
// constructs as well so that domain violations retain their source locations.
struct Unsupported {};
struct IntExpr { std::string_view text; };
struct StringExpr { std::string_view text; };
struct BoolExpr { bool value; };
struct VoidExpr {};
struct InferredVariantExpr { std::string name; };
struct IdentExpr { std::string name; bool generic = false; };
struct UnaryExpr { TokenKind op; ExprId operand; };
struct BinaryExpr { TokenKind op; ExprId lhs, rhs; };
struct CallExpr { ExprId callee; std::vector<ExprId> args; };
struct IndexExpr {};
struct ArrayLitExpr { std::vector<ExprId> elems; };
struct IfExpr { ExprId cond, then_branch, else_branch; };
struct BlockExpr { std::vector<StmtId> stmts; ExprId tail; bool is_unsafe = false; };

struct BuildType {
    enum Shape { Other, Named, Void } shape = Other;
    std::vector<std::string> path;
    bool generic = false;
};

struct FieldExpr {
    ExprId base;
    std::string field;
    std::vector<BuildType> type_args;
};

struct Expression {
    Span span;
    std::variant<IntExpr, StringExpr, BoolExpr, VoidExpr, InferredVariantExpr, IdentExpr,
                 UnaryExpr, BinaryExpr, CallExpr, IndexExpr, ArrayLitExpr, IfExpr,
                 BlockExpr, FieldExpr, Unsupported> kind;
};

struct LetStmt { std::string name; ExprId init; bool is_mut = false; bool tuple = false; };
struct AssignStmt { TokenKind op; ExprId target, value; };
struct ExprStmt { ExprId expr; };

struct Statement {
    Span span;
    std::variant<LetStmt, AssignStmt, ExprStmt, Unsupported> kind;
    bool annotated = false;
};

struct Parameter { Span span; std::string name; std::optional<BuildType> type; };
struct EnumVariant { Span span; std::string name; bool payload = false; bool annotated = false; };
struct EnumDecl {
    std::string name;
    std::vector<EnumVariant> variants;
    bool generic = false;
    bool annotated = false;
};
struct FnDecl {
    std::string name;
    std::vector<Parameter> params;
    std::optional<BuildType> ret_type;
    ExprId body;
    bool generic = false;
    bool annotated = false;
    bool is_extern = false;
};

struct Declaration {
    Span span;
    std::variant<EnumDecl, FnDecl, Unsupported> kind;
};

struct BuildScript {
    Pool<Expression> exprs;
    Pool<Statement> stmts;
    std::vector<Declaration> decls;
    std::vector<std::string> package_path;
    std::vector<SourceImport> imports;
    bool package_annotated = false;
};

struct ParseLimit {};

class ScriptReader : private BuildTokenReader {
    using enum TokenKind;

public:
    ScriptReader(std::string_view source, std::span<const Token> tokens, BuildScript& script)
        : BuildTokenReader(source, tokens), script_(script), bracket_suffixes_(bracket_suffixes(tokens)),
          remaining_work_(tokens.size() * 24 + 128) {}

    void read() {
        skip_module_docs();
        if (package_has_annotations()) script_.package_annotated = annotations();
        if (match(KwPackage)) {
            script_.package_path = read_path();
            skip_semis();
        }
        while (at(KwImport) || at(KwLazy)) script_.imports.push_back(read_import());
        while (!at(Eof)) {
            declaration();
            skip_semis();
        }
    }

private:
    // The lexer guards literal delimiter depth. Also bound recursive grammar
    // paths such as chained else-if and reference types, and speculative reads
    // of brackets that can denote either type arguments or indexing.
    struct Recursion {
        explicit Recursion(ScriptReader& parser) : parser(parser) {
            parser.spend_work();
            if (parser.depth_ == kMaxBuildNesting * 4) throw ParseLimit{};
            ++parser.depth_;
        }
        ~Recursion() { --parser.depth_; }
        ScriptReader& parser;
    };

    void spend_work() {
        if (remaining_work_ == 0) throw ParseLimit{};
        --remaining_work_;
    }

    Span from(uint32_t start) const { return {start, peek().offset - start}; }
    std::string name(TokenKind kind = Ident) { return std::string(text(expect(kind))); }

    template<class Kind>
    ExprId expression(Span span, Kind kind) {
        return {script_.exprs.emplace(Expression{span, std::move(kind)})};
    }

    template<class Kind>
    StmtId statement(Span span, Kind kind) {
        return {script_.stmts.emplace(Statement{span, std::move(kind)})};
    }

    template<class Read>
    void comma_list(TokenKind end, Read read) {
        while (!at(end)) {
            read();
            if (!match(Comma)) break;
        }
        expect(end);
    }

    bool annotations() {
        bool found = false;
        while (match(At)) {
            found = true;
            auto annotation = name();
            while (at(Dot) && peek(1).kind == Ident) {
                advance();
                annotation += '.';
                annotation += name();
            }
            if (match(LParen)) {
                skip_semis();
                while (!at(RParen)) {
                    if (at(Ident) && (peek(1).kind == Colon || peek(1).kind == Eq)) {
                        advance();
                        advance();
                    }
                    expr();
                    skip_semis();
                    if (!match(Comma)) break;
                    skip_semis();
                }
                expect(RParen);
            }
            if (annotation == "value" || annotation == "context_value" || annotation == "may_suspend")
                throw InvalidBuildSyntax{};
            skip_semis();
        }
        return found;
    }

    bool type_parameters() {
        if (!match(LBracket)) return false;
        bool found = false;
        comma_list(RBracket, [&] {
            found = true;
            const bool scalar = match(KwConst);
            expect(Ident);
            if (scalar) {
                expect(Colon);
                type();
            } else if (match(Colon)) {
                do { type(); } while (match(Plus));
            }
        });
        return found;
    }

    void declaration() {
        while (match(DocComment)) skip_semis();
        const auto start = peek().offset;
        auto annotated = annotations();
        if (match(KwPub)) annotated = annotations() || annotated;
        match(KwComptime);
        const bool external = match(KwExtern);
        if (external) match(StringLit);
        if (at(KwFn)) {
            auto fn = function(annotated, external);
            script_.decls.push_back({from(start), std::move(fn)});
            return;
        }
        if (match(KwEnum)) {
            auto enumeration = enum_decl(annotated);
            script_.decls.push_back({from(start), std::move(enumeration)});
            return;
        }
        switch (peek().kind) {
            case KwLet: case KwConst: binding(); break;
            case KwStruct:
                advance();
                expect(Ident);
                type_parameters();
                if (match(LBrace)) fields(true);
                break;
            case KwTrait: case KwImpl: trait_or_impl(); break;
            case KwType:
                advance();
                expect(Ident);
                type_parameters();
                expect(Eq);
                type();
                break;
            case KwTest: case KwBench: case KwFuzz:
                advance();
                expect(StringLit);
                block();
                break;
            default: throw InvalidBuildSyntax{};
        }
        script_.decls.push_back({from(start), Unsupported{}});
    }

    void trait_or_impl() {
        const bool impl = match(KwImpl);
        if (!impl) {
            expect(KwTrait);
            expect(Ident);
        }
        type_parameters();
        if (impl) {
            type();
            if (match(KwFor)) type();
        } else if (match(Colon)) {
            do { type(); } while (match(Plus));
        }
        expect(LBrace);
        skip_semis();
        while (!at(RBrace)) {
            const bool annotated = annotations();
            match(KwPub);
            match(KwComptime);
            if (match(KwType)) {
                expect(Ident);
                if (impl) {
                    expect(Eq);
                    type();
                } else if (match(Colon)) {
                    type();
                }
            } else {
                function(annotated, false);
            }
            skip_semis();
        }
        expect(RBrace);
    }

    // The opening brace has already been consumed.
    bool fields(bool structure) {
        bool any = false;
        skip_semis();
        while (!at(RBrace)) {
            any = true;
            annotations();
            if (structure) match(KwPub);
            if (!structure || !match(KwContext)) expect(Ident);
            expect(Colon);
            type();
            if (structure && match(Eq)) expr();
            match(Comma);
            skip_semis();
        }
        expect(RBrace);
        return any;
    }

    EnumDecl enum_decl(bool annotated) {
        EnumDecl result;
        result.name = name();
        result.generic = type_parameters();
        result.annotated = annotated;
        expect(LBrace);
        skip_semis();
        while (!at(RBrace)) {
            const auto start = peek().offset;
            EnumVariant tag;
            tag.annotated = annotations();
            tag.name = name();
            if (match(LParen)) {
                comma_list(RParen, [&] { tag.payload = true; type(); });
            } else if (match(LBrace)) {
                tag.payload = fields(false);
            }
            tag.span = from(start);
            result.variants.push_back(std::move(tag));
            match(Comma);
            skip_semis();
        }
        expect(RBrace);
        return result;
    }

    FnDecl function(bool annotated, bool external) {
        expect(KwFn);
        FnDecl fn;
        fn.annotated = annotated;
        fn.is_extern = external;
        fn.name = at(KwNew) || at(KwContext) ? std::string(text(advance())) : name();
        fn.generic = type_parameters();
        expect(LParen);
        comma_list(RParen, [&] {
            const auto start = peek().offset;
            const bool mut = match(KwMut);
            match(KwOwn);
            match(KwMove);
            if (!mut) match(KwMut);
            auto parameter = name();
            std::optional<BuildType> param_type;
            if (match(Colon)) param_type = type();
            fn.params.push_back({from(start), std::move(parameter), std::move(param_type)});
        });
        fn.ret_type = return_type();
        if (!external && at(LBrace)) fn.body = block();
        else match(Semi);
        return fn;
    }

    std::optional<BuildType> return_type() {
        if (match(Arrow)) return type();
        switch (peek().kind) {
            case Ident: case KwVoid: case LBracket: case LParen: case KwDyn:
            case KwOwn: case KwRef: case KwFn: case At: throw InvalidBuildSyntax{};
            default: return std::nullopt;
        }
    }

    BuildType type() {
        auto first = primary_type();
        if (!match(Pipe)) return first;
        do { primary_type(); } while (match(Pipe));
        return {};
    }

    BuildType primary_type() {
        const Recursion guard(*this);
        if (match(LParen)) {
            auto inner = type();
            expect(RParen);
            return inner;
        }
        if (match(KwVoid)) return {BuildType::Void, {}};
        if (match(LBracket)) {
            if (!match(RBracket)) {
                expr();
                expect(RBracket);
            } else {
                match(KwMut);
            }
            primary_type();
            return {};
        }
        if (match(KwRef)) {
            if (!match(KwMut) && at(Ident) && text(peek()) == "frozen") {
                const auto& next = peek(1);
                switch (next.kind) {
                    case Ident: case KwVoid: case KwRef: case KwDyn: case KwOwn:
                    case KwFn: case At: case LParen: advance(); break;
                    case LBracket:
                        if (next.offset > peek().span().end()) advance();
                        break;
                    default: break;
                }
            }
            primary_type();
            return {};
        }
        if (at(KwOwn) && peek(1).kind == KwDyn) advance();
        if (match(KwDyn)) {
            primary_type();
            return {};
        }
        const auto annotated = annotations();
        if (match(KwFn)) {
            expect(LParen);
            comma_list(RParen, [&] {
                match(KwMut);
                match(KwOwn);
                match(KwMut);
                type();
            });
            return_type();
            return {};
        }
        if (annotated) throw InvalidBuildSyntax{};
        auto path = read_path();
        const bool generic = at(LBracket) && !type_arguments().empty();
        return {BuildType::Named, std::move(path), generic};
    }

    std::vector<BuildType> type_arguments() {
        expect(LBracket);
        std::vector<BuildType> args;
        comma_list(RBracket, [&] {
            if (at(Ident) && peek(1).kind == Eq) {
                advance();
                advance();
                type();
                args.emplace_back();
                return;
            }
            const auto start = position_;
            try {
                auto candidate = type();
                if (at(Comma) || at(RBracket)) {
                    args.push_back(std::move(candidate));
                    return;
                }
            } catch (const InvalidBuildSyntax&) {
            }
            position_ = start;
            expr();
            args.emplace_back();
        });
        return args;
    }

    ExprId block(bool is_unsafe = false) {
        const Recursion guard(*this);
        const auto start = expect(LBrace).offset;
        BlockExpr result;
        result.is_unsafe = is_unsafe;
        skip_semis();
        while (!at(RBrace)) {
            const auto item = read_statement();
            const auto& node = script_.stmts.get(item.index);
            const auto terminated = match(Semi);
            skip_semis();
            if (!terminated && at(RBrace) && !node.annotated) {
                if (const auto* tail = std::get_if<ExprStmt>(&node.kind)) {
                    result.tail = tail->expr;
                    break;
                }
            }
            result.stmts.push_back(item);
        }
        expect(RBrace);
        return expression(from(start), std::move(result));
    }

    static bool effect_annotation(std::string_view name) {
        return name == "no_suspend" || name == "no_alloc" || name == "pure";
    }

    StmtId read_statement() {
        const auto annotation = at(At) ? text(peek(1)) : std::string_view{};
        if (at(At) && annotation != "likely" && annotation != "unlikely" && !effect_annotation(annotation)) {
            const Recursion guard(*this);
            annotations();
            auto result = read_statement();
            script_.stmts.get(result.index).annotated = true;
            return result;
        }
        const auto start = peek().offset;
        switch (peek().kind) {
            case KwLet: case KwConst: case KwUsing: {
                auto let = binding();
                return statement(from(start), std::move(let));
            }
            case KwBreak: case KwContinue: return statement(advance().span(), Unsupported{});
            case KwReturn:
                advance();
                if (!at(Semi) && !at(RBrace) && !at(Eof)) expr();
                break;
            case KwDefer: case KwErrdefer:
                advance();
                body_expr();
                break;
            case KwWhile:
                advance();
                expr(0, false);
                block();
                break;
            case KwFor:
                advance();
                if (!match(Underscore)) expect(Ident);
                expect(KwIn);
                expr(0, false);
                block();
                break;
            default: {
                const auto target = expr();
                if (at(Eq) || (peek().kind >= PlusEq && peek().kind <= ShrEq)) {
                    const auto op = advance().kind;
                    const auto value = expr();
                    return statement(from(start), AssignStmt{op, target, value});
                }
                return statement(from(start), ExprStmt{target});
            }
        }
        return statement(from(start), Unsupported{});
    }

    LetStmt binding() {
        const bool using_binding = advance().kind == KwUsing;
        if (using_binding) expect(KwLet);
        LetStmt let;
        let.is_mut = match(KwMut);
        const auto suffix = peek(1).kind;
        if (at(LBracket) || at(Dot) || at(KwMove) ||
            (at(Ident) && (suffix == LBrace || suffix == LParen || suffix == Dot || suffix == Pipe))) {
            pattern();
        } else if (match(LParen)) {
            let.name = "_tuple";
            comma_list(RParen, [&] {
                if (match(Underscore) || match(Ident)) let.tuple = true;
                else if (!at(Comma)) throw InvalidBuildSyntax{};
            });
        } else {
            let.name = at(Underscore) ? name(Underscore) : name();
        }
        if (using_binding && (let.name.empty() || let.name == "_" || let.tuple)) throw InvalidBuildSyntax{};
        if (match(Colon)) type();
        expect(Eq);
        let.init = expr();
        return let;
    }

    static unsigned precedence(TokenKind kind) {
        switch (kind) {
            case KwOrelse: case KwCatch: return 20;
            case PipePipe: return 30;
            case AmpAmp: return 40;
            case EqEq: case BangEq: case Lt: case Le: case Gt: case Ge: return 50;
            case DotDot: case DotDotEq: return 60;
            case Pipe: return 70;
            case Caret: return 80;
            case Amp: return 90;
            case Shl: case Shr: return 100;
            case Plus: case Minus: case PlusPlus: return 110;
            case Star: case Slash: case Percent: return 120;
            default: return 0;
        }
    }

    // A bracket is a generic suffix candidate only if its matching close
    // appears before a statement or block boundary.
    static std::vector<TokenKind> bracket_suffixes(std::span<const Token> tokens) {
        std::vector<TokenKind> suffixes(tokens.size(), Eof);
        std::vector<size_t> openings;
        for (size_t i = 0; i + 1 < tokens.size(); ++i) {
            switch (tokens[i].kind) {
                case LBracket: openings.push_back(i); break;
                case RBracket:
                    if (!openings.empty()) {
                        suffixes[openings.back()] = tokens[i + 1].kind;
                        openings.pop_back();
                    }
                    break;
                case Semi: case LBrace: case RBrace: openings.clear(); break;
                default: break;
            }
        }
        return suffixes;
    }

    ExprId expr(unsigned min = 0, bool allow_struct = true) {
        const Recursion guard(*this);
        auto lhs = prefix(allow_struct);
        for (;;) {
            spend_work();
            const auto start = script_.exprs.get(lhs.index).span.offset;
            if (match(Dot) || match(ColonColon)) {
                const auto kind = peek().kind;
                if (kind != Ident && kind != IntLit && kind != KwNew && kind != KwContext && kind != KwImport)
                    throw InvalidBuildSyntax{};
                auto field = std::string(text(advance()));
                auto args = bracket_suffixes_[position_] == LParen ? type_arguments() : std::vector<BuildType>{};
                lhs = expression(from(start), FieldExpr{lhs, std::move(field), std::move(args)});
                continue;
            }
            if (at(LParen) && !peek().after_newline) {
                lhs = call(lhs, start);
                continue;
            }
            if (at(LBracket) && !peek().after_newline) {
                advance();
                expr();
                expect(RBracket);
                lhs = expression(from(start), IndexExpr{});
                continue;
            }
            if (match(KwAs)) {
                primary_type();
                lhs = expression(from(start), Unsupported{});
                continue;
            }

            const auto bp = precedence(peek().kind);
            if (bp == 0 || bp < min) return lhs;
            const auto op = advance().kind;
            if (op == KwCatch) {
                if (match(Pipe)) {
                    if (!match(Underscore)) match(Ident);
                    expect(Pipe);
                }
                if (at(LBrace)) block();
                else expr(bp + 1, allow_struct);
                lhs = expression(from(start), Unsupported{});
            } else {
                const auto rhs = expr(bp + 1, allow_struct);
                lhs = expression(from(start), BinaryExpr{op, lhs, rhs});
            }
        }
    }

    ExprId call(ExprId lhs, uint32_t start) {
        expect(LParen);
        CallExpr result{lhs, {}};
        const auto* ident = std::get_if<IdentExpr>(&script_.exprs.get(lhs.index).kind);
        if (ident && ident->name == "sizeof" &&
            (at(KwRef) || at(KwFn) || at(At) ||
             (at(Ident) && peek(1).kind == LBracket &&
              (text(peek()) == "Option" || text(peek()) == "Result" || text(peek()) == "Key")))) {
            type();
            expect(RParen);
        } else {
            comma_list(RParen, [&] {
                if (at(Ident) && peek(1).kind == Colon) {
                    advance();
                    advance();
                }
                match(KwMut);
                result.args.push_back(expr());
            });
        }
        return expression(from(start), std::move(result));
    }

    ExprId prefix(bool allow_struct) {
        const Recursion guard(*this);
        const auto start = peek().offset;
        switch (peek().kind) {
            case IntLit: {
                const auto token = advance();
                return expression(token.span(), IntExpr{text(token)});
            }
            case StringLit: {
                const auto token = advance();
                return expression(token.span(), StringExpr{text(token)});
            }
            case KwTrue: case KwFalse: {
                const auto token = advance();
                return expression(token.span(), BoolExpr{token.kind == KwTrue});
            }
            case KwVoid: return expression(advance().span(), VoidExpr{});
            case FloatLit: case CharLit: case KwContext:
                return expression(advance().span(), Unsupported{});
            case Dot: {
                advance();
                switch (peek().kind) {
                    case Ident: case KwStruct: case KwEnum: case KwFn: case KwImpl:
                    case KwTrait: case KwReturn: case KwPackage: break;
                    default: throw InvalidBuildSyntax{};
                }
                auto variant = std::string(text(advance()));
                return expression(from(start), InferredVariantExpr{std::move(variant)});
            }
            case Minus: case Bang: case Tilde: case Amp: case Star: case KwTry: case KwMove: {
                const auto op = advance().kind;
                const auto operand = expr(130, allow_struct);
                return expression(from(start), UnaryExpr{op, operand});
            }
            case LParen: {
                advance();
                const auto inner = expr();
                expect(RParen);
                return inner;
            }
            case LBracket: {
                advance();
                ArrayLitExpr array;
                comma_list(RBracket, [&] { array.elems.push_back(expr()); });
                return expression(from(start), std::move(array));
            }
            case KwUnsafe: advance(); return block(true);
            case LBrace: return block();
            case KwIf: return if_expr();
            case Ident: return identifier(allow_struct);
            case KwComptime:
                advance();
                if (at(LBrace)) block();
                else expr(0, allow_struct);
                break;
            case KwNew:
                advance();
                if (match(LParen)) {
                    expr();
                    expect(RParen);
                }
                prefix(true);
                break;
            case TemplateStart: {
                advance();
                while (match(TemplateHole)) {
                    expr();
                    match(TemplateSpec);
                    expect(TemplateClose);
                }
                const auto end = expect(TemplateEnd).span().end();
                return expression({start, end - start}, Unsupported{});
            }
            case KwMatch: match_expr(); break;
            case KwSelect: select_expr(); break;
            case KwWith: with_expr(); break;
            case Pipe: case PipePipe: closure(); break;
            case At: annotated_expr(); break;
            default:
                // Preserve the error node when a speculative expression
                // fails and the bracket contents are later read as types.
                expression(peek().span(), Unsupported{});
                throw InvalidBuildSyntax{};
        }
        return expression(from(start), Unsupported{});
    }

    ExprId identifier(bool allow_struct) {
        const auto start = peek().offset;
        auto ident = name();
        if (allow_struct && at(Dot)) {
            size_t suffix = 0;
            while (peek(suffix).kind == Dot && peek(suffix + 1).kind == Ident) suffix += 2;
            if (suffix && peek(suffix).kind == LBrace) {
                for (size_t i = 0; i < suffix; ++i) advance();
            }
        }

        bool generic = false;
        bool indexing = false;
        if (at(LBracket) && !peek().after_newline) {
            const auto bracket = position_;
            advance();
            bool single_expression = false;
            try {
                expr();
                single_expression = at(RBracket);
            } catch (const InvalidBuildSyntax&) {
            }

            const bool intrinsic = ident == "sizeof" || ident == "alignof" ||
                ident == "ptr_load" || ident == "ptr_store";
            if (single_expression && !intrinsic) {
                // The evaluator doesn't read the alternative type
                // interpretation of an index. Reuse the expression scan.
                expect(RBracket);
                indexing = true;
            } else {
                position_ = bracket;
                const auto following = bracket_suffixes_[bracket];
                if (single_expression || following == LParen || following == Dot ||
                    following == ColonColon || (allow_struct && following == LBrace)) {
                    generic = !type_arguments().empty();
                }
            }
        }
        if (allow_struct && match(LBrace)) {
            skip_semis();
            while (!at(RBrace)) {
                if (match(DotDot)) {
                    expr();
                } else {
                    if (!match(KwContext)) expect(Ident);
                    if (match(Colon)) expr();
                }
                match(Comma);
                skip_semis();
            }
            expect(RBrace);
            return expression(from(start), Unsupported{});
        }
        if (indexing) return expression(from(start), IndexExpr{});
        return expression(from(start), IdentExpr{std::move(ident), generic});
    }

    ExprId body_expr() { return at(LBrace) ? block() : expr(); }

    ExprId if_expr() {
        const Recursion guard(*this);
        const auto start = expect(KwIf).offset;
        const bool destructures = match(KwLet);
        if (destructures) {
            pattern();
            expect(Eq);
        }
        const auto cond = expr(0, false);
        const auto yes = block();
        ExprId no;
        if (match(KwElse)) no = at(KwIf) ? if_expr() : block();
        if (destructures) return expression(from(start), Unsupported{});
        return expression(from(start), IfExpr{cond, yes, no});
    }

    void match_expr() {
        expect(KwMatch);
        expr(0, false);
        expect(LBrace);
        skip_semis();
        while (!at(RBrace)) {
            pattern();
            if (match(KwIf)) expr(0, false);
            expect(FatArrow);
            body_expr();
            match(Comma);
            skip_semis();
        }
        expect(RBrace);
    }

    void select_expr() {
        expect(KwSelect);
        expect(LBrace);
        skip_semis();
        while (!at(RBrace)) {
            const auto head = text(advance());
            if (head != "canceled") {
                if (head != "recv" && head != "send" && head != "tick") throw InvalidBuildSyntax{};
                expect(LParen);
                expr();
                if (head == "send") {
                    expect(Comma);
                    expr();
                }
                expect(RParen);
            }
            expect(FatArrow);
            if (head == "recv" && match(Pipe)) {
                if (!match(Underscore)) expect(Ident);
                expect(Pipe);
            }
            body_expr();
            match(Comma);
            skip_semis();
        }
        expect(RBrace);
    }

    void with_expr() {
        expect(KwWith);
        expect(LParen);
        comma_list(RParen, [&] {
            size_t colon = 1;
            while (peek(colon).kind == Dot && peek(colon + 1).kind == Ident) colon += 2;
            if (at(Ident) && peek(colon).kind == Colon) {
                read_path();
                expect(Colon);
            }
            expr();
        });
        block();
    }

    void annotated_expr() {
        expect(At);
        const auto annotation = text(expect(Ident));
        if (effect_annotation(annotation)) {
            while (at(At) && effect_annotation(text(peek(1)))) {
                advance();
                advance();
            }
            closure();
        } else {
            if (annotation != "likely" && annotation != "unlikely") throw InvalidBuildSyntax{};
            expect(LParen);
            expr();
            expect(RParen);
        }
    }

    void closure() {
        if (!match(PipePipe)) {
            expect(Pipe);
            comma_list(Pipe, [&] {
                if (!match(Underscore)) expect(Ident);
                if (match(Colon)) primary_type();
            });
        }
        if (match(Arrow)) type();
        body_expr();
    }

    void pattern() {
        do { pattern_atom(); } while (match(Pipe));
    }

    void pattern_atom() {
        const Recursion guard(*this);
        if (match(Underscore) || match(KwTrue) || match(KwFalse) || match(CharLit) || match(IntLit)) return;
        if (match(Minus)) {
            expect(IntLit);
            return;
        }
        if (match(LParen)) {
            pattern();
            expect(RParen);
            return;
        }
        if (match(LBracket)) {
            pattern_parts(RBracket);
            return;
        }
        if (match(KwMove) || at(KwMut)) {
            match(KwMut);
            expect(Ident);
            return;
        }
        const bool inferred = match(Dot);
        expect(Ident);
        if (!inferred && match(LBrace)) {
            pattern_parts(RBrace);
            return;
        }
        if (!inferred && match(Dot)) expect(Ident);
        if (match(LParen)) comma_list(RParen, [&] { pattern(); });
    }

    void pattern_parts(TokenKind end) {
        bool seen_rest = false;
        skip_semis();
        while (!at(end)) {
            if (match(DotDot)) {
                if (seen_rest) throw InvalidBuildSyntax{};
                seen_rest = true;
                if (end == RBracket && (at(Ident) || at(Underscore) || at(KwMove) || at(KwMut))) pattern_atom();
            } else if (end == RBrace) {
                if (!match(KwContext)) expect(Ident);
                if (match(Colon)) pattern();
            } else {
                pattern();
                if (match(Colon)) {
                    match(Minus);
                    expect(IntLit);
                }
            }
            if (!match(Comma)) break;
            skip_semis();
        }
        expect(end);
    }

    BuildScript& script_;
    std::vector<TokenKind> bracket_suffixes_;
    size_t remaining_work_;
    size_t depth_ = 0;
};

}  // namespace keel::build::detail::build_script
