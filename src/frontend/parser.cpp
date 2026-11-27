#include "keel/frontend/parser.hpp"
#include "keel/frontend/literals.hpp"

#include <algorithm>
#include <ranges>
#include <sstream>

namespace keel {

const Token& Parser::cur() const noexcept {
    return tokens_[pos_ < tokens_.size() ? pos_ : tokens_.size() - 1];
}

const Token& Parser::peek(size_t ahead) const noexcept {
    const size_t idx = pos_ + ahead;
    return tokens_[idx < tokens_.size() ? idx : tokens_.size() - 1];
}

const Token& Parser::advance() noexcept {
    const Token& t = cur();
    if (pos_ + 1 < tokens_.size()) ++pos_;
    return t;
}

bool Parser::match(TokenKind kind) noexcept {
    if (at(kind)) {
        advance();
        return true;
    }
    return false;
}

bool Parser::expect(TokenKind kind, std::string_view what) {
    if (at(kind)) {
        advance();
        return true;
    }
    diag_.error("E0101", cur().span(),
                "expected " + std::string(what) + ", found `" + std::string(token_kind_name(cur().kind)) + "`");
    return false;
}

void Parser::skip_semis() noexcept {
    while (at(TokenKind::Semi)) {
        advance();
    }
}

void Parser::sync_to_stmt_boundary() noexcept {
    while (!at_end()) {
        if (at(TokenKind::Semi)) {
            advance();
            return;
        }
        if (at(TokenKind::RBrace)) return;
        switch (cur().kind) {
            case TokenKind::KwLet:
            case TokenKind::KwReturn:
            case TokenKind::KwDefer:
            case TokenKind::KwErrdefer:
            case TokenKind::KwUsing:
            case TokenKind::KwIf:
            case TokenKind::KwWhile:
            case TokenKind::KwFor:
            case TokenKind::KwMatch:
            case TokenKind::KwWith:
                return;
            default:
                advance();
                break;
        }
    }
}

void Parser::sync_to_decl_boundary() noexcept {
    while (!at_end()) {
        switch (cur().kind) {
            case TokenKind::At:
            case TokenKind::KwPub:
            case TokenKind::KwLet:
            case TokenKind::KwConst:
            case TokenKind::KwStruct:
            case TokenKind::KwEnum:
            case TokenKind::KwTrait:
            case TokenKind::KwImpl:
            case TokenKind::KwFn:
            case TokenKind::KwComptime:
            case TokenKind::KwType:
            case TokenKind::KwTest:
            case TokenKind::KwFuzz:
            case TokenKind::KwBench:
                return;
            default:
                advance();
                break;
        }
    }
}

std::vector<std::string> Parser::parse_path() {
    std::vector<std::string> segs;
    if (at(TokenKind::Ident)) {
        segs.emplace_back(text_of(advance()));
    } else {
        diag_.error("E0102", cur().span(), "expected identifier in path");
        return segs;
    }
    while (match(TokenKind::Dot)) {
        if (at(TokenKind::Ident)) {
            segs.emplace_back(text_of(advance()));
        } else {
            diag_.error("E0102", cur().span(), "expected identifier after `.`");
            break;
        }
    }
    return segs;
}

std::vector<Annotation> Parser::parse_annotations() {
    std::vector<Annotation> out;
    while (at(TokenKind::At)) {
        const uint32_t start = advance().offset;
        Annotation a;
        if (at(TokenKind::Ident)) {
            a.name = std::string(text_of(advance()));
            while (at(TokenKind::Dot) && peek(1).kind == TokenKind::Ident) {
                advance();
                a.name += '.';
                a.name += text_of(advance());
            }
        } else {
            diag_.error("E0103", cur().span(), "expected annotation name after `@`");
            break;
        }
        if (match(TokenKind::LParen)) {
            skip_semis();
            while (!at_end() && !at(TokenKind::RParen)) {
                const auto arg_start = cur().offset;
                std::string name;
                if (at(TokenKind::Ident) && (peek(1).kind == TokenKind::Colon || peek(1).kind == TokenKind::Eq)) {
                    name = text_of(advance());
                    advance();
                }
                const auto errors = diag_.error_count();
                const auto value = parse_expr(0, true);
                if (diag_.error_count() != errors) {
                    diag_.error("E0803", {arg_start, cur().offset - arg_start}, "invalid annotation argument");
                }
                a.arguments.push_back({std::move(name), value});
                a.args.emplace_back(src_.slice({arg_start, cur().offset - arg_start}));
                skip_semis();
                if (!match(TokenKind::Comma)) break;
                skip_semis();
            }
            if (!match(TokenKind::RParen)) {
                diag_.error("E0803", cur().span(), "expected `)` after annotation arguments");
            }
        }
        a.span = Span{start, cur().offset - start};
        if (a.name == "value") {
            diag_.error("E0700", a.span, "`@value` is retired; structs and enums are pure values by default");
        } else if (a.name == "context_value") {
            diag_.error("E0702", a.span, "`@context_value` is retired; declare a `Key[T]` instead");
        } else if (a.name == "may_suspend") {
            diag_.error("E0725", a.span, "`@may_suspend` is retired; ordinary functions are suspendable by default. Use `@no_suspend` to forbid suspension");
        }
        out.push_back(std::move(a));
        skip_semis();
    }
    return out;
}

std::vector<TypeParam> Parser::parse_type_params() {
    std::vector<TypeParam> params;
    if (!match(TokenKind::LBracket)) return params;
    while (!at_end() && !at(TokenKind::RBracket)) {
        const uint32_t start = cur().offset;
        TypeParam tp;
        const bool scalar = match(TokenKind::KwConst);
        if (at(TokenKind::Ident)) {
            tp.name = std::string(text_of(advance()));
        } else {
            diag_.error("E0104", cur().span(), "expected type parameter name");
            break;
        }
        if (scalar) {
            expect(TokenKind::Colon, "`:`");
            tp.const_type = parse_type();
        } else if (match(TokenKind::Colon)) {
            tp.bounds.push_back(parse_type());
            while (match(TokenKind::Plus)) {
                tp.bounds.push_back(parse_type());
            }
        }
        tp.span = Span{start, cur().offset - start};
        params.push_back(std::move(tp));
        if (!match(TokenKind::Comma)) break;
    }
    expect(TokenKind::RBracket, "`]`");
    return params;
}

ExprId Parser::parse_expression_fragment() {
    const auto value = parse_expr();
    skip_semis();
    if (!at_end()) diag_.error("E0142", cur().span(), "unexpected trailing tokens after expression");
    return value;
}

FileAst Parser::parse_file() {
    FileAst file;
    const auto first_expression = ctx_.exprs.size();
    std::map<std::string, std::vector<std::string>> import_aliases;
    skip_semis();
    while (at(TokenKind::DocComment)) {
        auto txt = text_of(cur());
        if (txt.starts_with("//!")) {
            file.module_docs.emplace_back(txt);
            advance();
            skip_semis();
        } else {
            break;
        }
    }

    if (at(TokenKind::At)) {
        const auto start = pos_;
        // Look ahead across complete annotations before deciding who owns them.
        do {
            advance();  // @
            if (!at_end()) advance();  // name
            if (match(TokenKind::LParen)) {
                unsigned depth = 1;
                while (depth && !at_end()) {
                    if (match(TokenKind::LParen)) ++depth;
                    else if (match(TokenKind::RParen)) --depth;
                    else advance();
                }
            }
            skip_semis();
        } while (at(TokenKind::At));
        const bool annotates_package = at(TokenKind::KwPackage);
        pos_ = start;
        if (annotates_package) file.package_annotations = parse_annotations();
    }
    if (match(TokenKind::KwPackage)) {
        file.package_path = parse_path();
        skip_semis();
    }

    while (at(TokenKind::KwImport) || at(TokenKind::KwLazy)) {
        const uint32_t start = cur().offset;
        ImportDecl imp;
        imp.is_lazy = match(TokenKind::KwLazy);
        expect(TokenKind::KwImport, "`import`");
        if (at(TokenKind::Ident)) {
            imp.path.emplace_back(text_of(advance()));
            while (match(TokenKind::Dot)) {
                if (match(TokenKind::LBrace)) {
                    while (!at_end() && !at(TokenKind::RBrace)) {
                        if (!at(TokenKind::Ident)) break;
                        const auto item = std::string(text_of(advance()));
                        imp.items.push_back(item);
                        if (match(TokenKind::KwAs)) {
                            if (at(TokenKind::Ident)) imp.item_aliases.emplace(item, text_of(advance()));
                            else expect(TokenKind::Ident, "import alias");
                        }
                        if (!match(TokenKind::Comma)) break;
                    }
                    expect(TokenKind::RBrace, "`}`");
                    break;
                }
                if (at(TokenKind::Ident)) {
                    imp.path.emplace_back(text_of(advance()));
                } else {
                    diag_.error("E0102", cur().span(), "expected identifier after `.`");
                    break;
                }
            }
        }
        if (match(TokenKind::KwAs)) {
            if (at(TokenKind::Ident)) {
                imp.alias = std::string(text_of(advance()));
            } else {
                diag_.error("E0105", cur().span(), "expected alias identifier after `as`");
            }
        }
        imp.span = Span{start, cur().offset - start};
        if (!imp.alias.empty()) import_aliases[imp.alias] = imp.path;
        else if (imp.is_lazy && imp.items.empty() && !imp.path.empty())
            import_aliases[imp.path.back()] = imp.path;
        for (const auto& [item, alias] : imp.item_aliases) {
            auto& path = import_aliases[alias];
            path = imp.path;
            path.push_back(item);
        }
        file.imports.push_back(std::move(imp));
        skip_semis();
    }

    std::string package;
    for (const auto& part : file.package_path) {
        if (!package.empty()) package += '.';
        package += part;
    }
    while (!at_end()) {
        skip_semis();
        if (at_end()) break;
        const size_t before = pos_;
        DeclId d = parse_decl();
        if (d.valid()) {
            ctx_.decls.get(d.index).package_name = package;
            ctx_.decls.get(d.index).source_path = src_.path();
            file.decls.push_back(d);
        }
        if (pos_ == before) {
            advance();
        }
        skip_semis();
    }
    ctx_.source_imports.push_back({src_.path(), file.package_path, file.imports});
    const bool has_lazy = std::ranges::any_of(file.imports, &ImportDecl::is_lazy);
    if (has_lazy || !import_aliases.empty()) {
        for (auto i = first_expression; i < ctx_.exprs.size(); ++i) {
            auto& expression = ctx_.exprs.get(static_cast<uint32_t>(i));
            if (has_lazy) expression.import_scope = ctx_.source_imports.size();
            auto* name = std::get_if<IdentExpr>(&expression.kind);
            if (!name || name->path.empty()) continue;
            if (const auto alias = import_aliases.find(name->path.front()); alias != import_aliases.end())
                name->imported_path = alias->second;
        }
    }
    return file;
}

DeclId Parser::parse_decl() {
    std::string doc;
    while (at(TokenKind::DocComment)) {
        if (!doc.empty()) doc += '\n';
        doc += text_of(advance());
        skip_semis();
    }
    const uint32_t start = cur().offset;
    auto annos = parse_annotations();
    const bool is_pub = match(TokenKind::KwPub);
    if (is_pub && at(TokenKind::At)) {
        auto trailing_annos = parse_annotations();
        for (auto& annotation : trailing_annos) annos.push_back(std::move(annotation));
    }
    const bool is_comptime = match(TokenKind::KwComptime);
    if (match(TokenKind::KwExtern)) {
        std::string abi = "c";
        if (at(TokenKind::StringLit)) {
            std::string raw(text_of(advance()));
            if (raw.size() >= 2 && raw.front() == '"' && raw.back() == '"') {
                abi = raw.substr(1, raw.size() - 2);
            }
        }
        if (at(TokenKind::KwFn)) {
            DeclId fd = parse_fn(is_pub, is_comptime, std::move(annos), start, false);
            if (fd.valid()) {
                if (auto* f = std::get_if<FnDecl>(&ctx_.decls.get(fd.index).kind)) {
                    f->is_extern = true;
                    f->extern_abi = abi;
                }
            }
            if (fd.valid() && !doc.empty()) ctx_.decls.get(fd.index).doc_comment = std::move(doc);
            return fd;
        }
    }

    DeclId res{};
    switch (cur().kind) {
        case TokenKind::KwLet:
        case TokenKind::KwConst: {
            const bool is_const = at(TokenKind::KwConst);
            auto binding = parse_let_stmt();
            res = ctx_.add_decl(DeclNode{Span{start, cur().offset - start},
                GlobalDecl{is_pub, std::move(std::get<LetStmt>(ctx_.stmts.get(binding.index).kind)), std::move(annos), 0, is_const}});
            break;
        }
        case TokenKind::KwStruct: res = parse_struct(is_pub, std::move(annos), start); break;
        case TokenKind::KwEnum: res = parse_enum(is_pub, std::move(annos), start); break;
        case TokenKind::KwTrait: res = parse_trait(is_pub, std::move(annos), start); break;
        case TokenKind::KwImpl: res = parse_impl(std::move(annos), start); break;
        case TokenKind::KwFn: res = parse_fn(is_pub, is_comptime, std::move(annos), start, true); break;
        case TokenKind::KwType: res = parse_type_alias(is_pub, std::move(annos), start); break;
        case TokenKind::KwTest:
        case TokenKind::KwFuzz:
        case TokenKind::KwBench:
            res = parse_test_decl(std::move(annos), start); break;
        default:
            diag_.error("E0106", cur().span(),
                        "expected top-level declaration, found `" + std::string(token_kind_name(cur().kind)) + "`");
            sync_to_decl_boundary();
            return DeclId{};
    }
    if (res.valid() && !doc.empty()) ctx_.decls.get(res.index).doc_comment = std::move(doc);
    return res;
}

DeclId Parser::parse_struct(bool is_pub, std::vector<Annotation> annos, uint32_t start) {
    advance();  // struct
    StructDecl s;
    s.is_pub = is_pub;
    s.annotations = std::move(annos);
    if (at(TokenKind::Ident)) {
        s.name = std::string(text_of(advance()));
    } else {
        diag_.error("E0107", cur().span(), "expected struct name");
    }
    s.type_params = parse_type_params();

    if (match(TokenKind::LBrace)) {
        skip_semis();
        while (!at_end() && !at(TokenKind::RBrace)) {
            const uint32_t fstart = cur().offset;
            FieldDecl f;
            f.annotations = parse_annotations();
            f.is_pub = match(TokenKind::KwPub);
            if (at(TokenKind::Ident) || at(TokenKind::KwContext)) {
                f.name = std::string(text_of(advance()));
            } else {
                diag_.error("E0108", cur().span(), "expected field name");
                sync_to_stmt_boundary();
                skip_semis();
                continue;
            }
            expect(TokenKind::Colon, "`:`");
            f.type = parse_type();
            if (match(TokenKind::Eq)) {
                const auto value_start = cur().offset;
                f.default_value = parse_expr(0, true);
                f.default_source = src_.slice({value_start, cur().offset - value_start});
            }
            f.span = Span{fstart, cur().offset - fstart};
            s.fields.push_back(std::move(f));
            match(TokenKind::Comma);
            skip_semis();
        }
        expect(TokenKind::RBrace, "`}`");
    }
    return ctx_.add_decl(DeclNode{Span{start, cur().offset - start}, std::move(s)});
}

DeclId Parser::parse_enum(bool is_pub, std::vector<Annotation> annos, uint32_t start) {
    advance();  // enum
    EnumDecl e;
    e.is_pub = is_pub;
    e.annotations = std::move(annos);
    if (at(TokenKind::Ident)) {
        e.name = std::string(text_of(advance()));
    } else {
        diag_.error("E0109", cur().span(), "expected enum name");
    }
    e.type_params = parse_type_params();

    if (expect(TokenKind::LBrace, "`{`")) {
        skip_semis();
        while (!at_end() && !at(TokenKind::RBrace)) {
            const uint32_t vstart = cur().offset;
            EnumVariant v;
            v.annotations = parse_annotations();
            if (at(TokenKind::Ident)) {
                v.name = std::string(text_of(advance()));
            } else {
                diag_.error("E0110", cur().span(), "expected enum variant name");
                sync_to_stmt_boundary();
                skip_semis();
                continue;
            }
            if (match(TokenKind::LParen)) {
                while (!at_end() && !at(TokenKind::RParen)) {
                    v.tuple_fields.push_back(parse_type());
                    if (!match(TokenKind::Comma)) break;
                }
                expect(TokenKind::RParen, "`)`");
            } else if (match(TokenKind::LBrace)) {
                skip_semis();
                while (!at_end() && !at(TokenKind::RBrace)) {
                    const uint32_t fstart = cur().offset;
                    FieldDecl f;
                    f.annotations = parse_annotations();
                    if (at(TokenKind::Ident)) f.name = std::string(text_of(advance()));
                    expect(TokenKind::Colon, "`:`");
                    f.type = parse_type();
                    f.span = Span{fstart, cur().offset - fstart};
                    v.struct_fields.push_back(std::move(f));
                    match(TokenKind::Comma);
                    skip_semis();
                }
                expect(TokenKind::RBrace, "`}`");
            }
            v.span = Span{vstart, cur().offset - vstart};
            e.variants.push_back(std::move(v));
            match(TokenKind::Comma);
            skip_semis();
        }
        expect(TokenKind::RBrace, "`}`");
    }
    return ctx_.add_decl(DeclNode{Span{start, cur().offset - start}, std::move(e)});
}

AssociatedType Parser::parse_associated_type(bool binding) {
    const auto start = advance().offset;
    AssociatedType type;
    if (at(TokenKind::Ident)) type.name = std::string(text_of(advance()));
    else diag_.error("E0102", cur().span(), "expected associated type name");
    if (binding) {
        if (expect(TokenKind::Eq, "`=`")) type.value = parse_type();
    } else if (match(TokenKind::Colon)) {
        type.bound = parse_type();
    }
    type.span = Span{start, cur().offset - start};
    return type;
}

DeclId Parser::parse_trait(bool is_pub, std::vector<Annotation> annos, uint32_t start) {
    advance();  // trait
    TraitDecl t;
    t.is_pub = is_pub;
    t.annotations = std::move(annos);
    if (at(TokenKind::Ident)) {
        t.name = std::string(text_of(advance()));
    } else {
        diag_.error("E0111", cur().span(), "expected trait name");
    }
    t.type_params = parse_type_params();
    if (match(TokenKind::Colon)) {
        do { t.supertraits.push_back(parse_type()); } while (match(TokenKind::Plus));
    }

    if (expect(TokenKind::LBrace, "`{`")) {
        skip_semis();
        while (!at_end() && !at(TokenKind::RBrace)) {
            const uint32_t mstart = cur().offset;
            auto mannos = parse_annotations();
            const bool mpub = match(TokenKind::KwPub);
            const bool mct = match(TokenKind::KwComptime);
            if (at(TokenKind::KwType)) {
                t.associated_types.push_back(parse_associated_type(false));
            } else if (at(TokenKind::KwFn)) {
                t.methods.push_back(parse_fn(mpub, mct, std::move(mannos), mstart, true));
            } else {
                diag_.error("E0112", cur().span(), "expected `fn` inside trait");
                advance();
                sync_to_stmt_boundary();
            }
            skip_semis();
        }
        expect(TokenKind::RBrace, "`}`");
    }
    return ctx_.add_decl(DeclNode{Span{start, cur().offset - start}, std::move(t)});
}

DeclId Parser::parse_impl(std::vector<Annotation> annos, uint32_t start) {
    advance();  // impl
    ImplDecl imp;
    imp.annotations = std::move(annos);
    imp.type_params = parse_type_params();

    TypeId first = parse_type();
    if (match(TokenKind::KwFor)) {
        imp.trait_type = first;
        imp.target_type = parse_type();
    } else {
        imp.target_type = first;
    }

    if (expect(TokenKind::LBrace, "`{`")) {
        skip_semis();
        while (!at_end() && !at(TokenKind::RBrace)) {
            const uint32_t mstart = cur().offset;
            auto mannos = parse_annotations();
            const bool mpub = match(TokenKind::KwPub);
            const bool mct = match(TokenKind::KwComptime);
            if (at(TokenKind::KwType)) {
                imp.associated_types.push_back(parse_associated_type(true));
            } else if (at(TokenKind::KwFn)) {
                imp.methods.push_back(parse_fn(mpub, mct, std::move(mannos), mstart, true));
            } else {
                diag_.error("E0113", cur().span(), "expected `fn` inside impl");
                advance();
                sync_to_stmt_boundary();
            }
            skip_semis();
        }
        expect(TokenKind::RBrace, "`}`");
    }
    return ctx_.add_decl(DeclNode{Span{start, cur().offset - start}, std::move(imp)});
}

DeclId Parser::parse_fn(bool is_pub, bool is_comptime, std::vector<Annotation> annos,
                        uint32_t start, bool allow_body) {
    advance();  // fn
    FnDecl f;
    f.is_pub = is_pub;
    f.is_comptime = is_comptime;
    f.annotations = std::move(annos);

    if (at(TokenKind::Ident) || at(TokenKind::KwNew) || at(TokenKind::KwContext)) {
        f.name = std::string(text_of(advance()));
    } else {
        diag_.error("E0114", cur().span(), "expected function name");
    }
    f.type_params = parse_type_params();

    if (expect(TokenKind::LParen, "`(`")) {
        while (!at_end() && !at(TokenKind::RParen)) {
            const uint32_t pstart = cur().offset;
            Param p;
            p.is_mut = match(TokenKind::KwMut);
            p.is_own = match(TokenKind::KwOwn);
            p.is_move = match(TokenKind::KwMove);
            if (!p.is_mut) p.is_mut = match(TokenKind::KwMut);
            if (at(TokenKind::Ident)) {
                p.name = std::string(text_of(advance()));
            } else {
                diag_.error("E0115", cur().span(), "expected parameter name");
                break;
            }
            if (match(TokenKind::Colon)) {
                p.type = parse_type();
            }
            p.span = Span{pstart, cur().offset - pstart};
            f.params.push_back(std::move(p));
            if (!match(TokenKind::Comma)) break;
        }
        expect(TokenKind::RParen, "`)`");
    }

    f.ret_type = parse_return_type();
    if (allow_body && at(TokenKind::LBrace)) {
        const auto body_start = cur().offset;
        f.body = parse_block();
        if (is_comptime) {
            // The last consumed token is the closing brace.
            f.comptime_source = src_.slice({body_start, tokens_[pos_ - 1].span().end() - body_start});
        }
    } else {
        match(TokenKind::Semi);
    }
    return ctx_.add_decl(DeclNode{Span{start, cur().offset - start}, std::move(f)});
}

DeclId Parser::parse_type_alias(bool is_pub, std::vector<Annotation> annos, uint32_t start) {
    advance();  // type
    TypeAliasDecl t;
    t.is_pub = is_pub;
    t.annotations = std::move(annos);
    if (at(TokenKind::Ident)) {
        t.name = std::string(text_of(advance()));
    } else {
        diag_.error("E0116", cur().span(), "expected type alias name");
    }
    t.type_params = parse_type_params();
    expect(TokenKind::Eq, "`=`");
    t.target = parse_type();
    return ctx_.add_decl(DeclNode{Span{start, cur().offset - start}, std::move(t)});
}

DeclId Parser::parse_test_decl(std::vector<Annotation> annos, uint32_t start) {
    TestDecl t;
    t.kind = advance().kind;
    t.annotations = std::move(annos);
    if (at(TokenKind::StringLit)) {
        std::string raw(text_of(advance()));
        if (raw.size() >= 2 && raw.front() == '"' && raw.back() == '"') {
            raw = raw.substr(1, raw.size() - 2);
        }
        t.name = std::move(raw);
    } else {
        diag_.error("E0117", cur().span(), "expected test name string literal");
    }
    if (at(TokenKind::LBrace)) {
        t.body = parse_block();
    } else {
        expect(TokenKind::LBrace, "`{`");
    }
    return ctx_.add_decl(DeclNode{Span{start, cur().offset - start}, std::move(t)});
}

// ---------------- Types ----------------

TypeId Parser::parse_type_fragment() {
    const auto type = parse_type();
    skip_semis();
    if (!at_end()) diag_.error("E0120", cur().span(), "unexpected token after type");
    return type;
}

TypeId Parser::parse_type() {
    const uint32_t start = cur().offset;
    TypeId type = parse_primary_type();
    if (at(TokenKind::Pipe)) {
        UnionType union_type;
        union_type.members.push_back(type);
        while (match(TokenKind::Pipe)) union_type.members.push_back(parse_primary_type());
        type = ctx_.add_type({{start, cur().offset - start}, std::move(union_type)});
    }
    if (!at(TokenKind::Bang)) return type;
    diag_.error("E0121", cur().span(), "legacy error-union syntax `T ! E` was removed; use `Result[T, E]`");
    advance();
    (void)parse_primary_type();
    while (match(TokenKind::Pipe)) (void)parse_primary_type();
    return ctx_.add_type({{start, cur().offset - start}, ErrorType{}});
}

TypeId Parser::parse_return_type() {
    if (match(TokenKind::Arrow)) return parse_type();
    switch (cur().kind) {
        case TokenKind::Ident:
        case TokenKind::KwVoid:
        case TokenKind::LBracket:
        case TokenKind::LParen:
        case TokenKind::KwDyn:
        case TokenKind::KwOwn:
        case TokenKind::KwRef:
        case TokenKind::KwFn:
        case TokenKind::At:
            diag_.error("E0701", cur().span(), "insert `->` before the explicit return type");
            return parse_type();
        default:
            return {};
    }
}

TypeId Parser::parse_primary_type() {
    const uint32_t start = cur().offset;
    if (match(TokenKind::LParen)) {
        const auto inner = parse_type();
        expect(TokenKind::RParen, "`)`");
        return inner;
    }
    if (match(TokenKind::KwVoid)) {
        return ctx_.add_type(TypeNode{Span{start, cur().offset - start}, VoidType{}});
    }
    if (match(TokenKind::LBracket)) {
        if (!match(TokenKind::RBracket)) {
            auto length = parse_expr(0, true);
            expect(TokenKind::RBracket, "`]`");
            auto element = parse_primary_type();
            return ctx_.add_type({{start, cur().offset - start}, FixedArrayType{length, element}});
        }
        const bool is_mut = match(TokenKind::KwMut);
        TypeId elem = parse_primary_type();
        return ctx_.add_type(TypeNode{Span{start, cur().offset - start}, SliceType{is_mut, elem}});
    }
    if (match(TokenKind::KwRef)) {
        RefCap cap = RefCap::Any;
        if (match(TokenKind::KwMut)) {
            cap = RefCap::Mut;
        } else if (at(TokenKind::Ident) && text_of(cur()) == "frozen") {
            const auto& next = peek();
            if (next.kind == TokenKind::Ident || next.kind == TokenKind::KwVoid ||
                next.kind == TokenKind::KwRef || next.kind == TokenKind::KwDyn ||
                next.kind == TokenKind::KwOwn || next.kind == TokenKind::KwFn ||
                next.kind == TokenKind::At || next.kind == TokenKind::LParen ||
                (next.kind == TokenKind::LBracket && next.offset > cur().offset + cur().length)) {
                advance();
                cap = RefCap::Frozen;
            }
        }
        TypeId inner = parse_primary_type();
        return ctx_.add_type(TypeNode{Span{start, cur().offset - start}, RefType{inner, cap}});
    }
    const bool owning_dyn = at(TokenKind::KwOwn) && peek().kind == TokenKind::KwDyn;
    if (owning_dyn) advance();
    if (match(TokenKind::KwDyn)) {
        TypeId inner = parse_primary_type();
        return ctx_.add_type(TypeNode{Span{start, cur().offset - start}, DynType{inner, owning_dyn}});
    }
    auto annotations = parse_annotations();
    if (match(TokenKind::KwFn)) {
        FnType fn;
        fn.effects = effect_mask(annotations);
        if (expect(TokenKind::LParen, "`(`")) {
            while (!at_end() && !at(TokenKind::RParen)) {
                match(TokenKind::KwMut);
                match(TokenKind::KwOwn);
                match(TokenKind::KwMut);
                fn.params.push_back(parse_type());
                if (!match(TokenKind::Comma)) break;
            }
            expect(TokenKind::RParen, "`)`");
        }
        fn.ret = parse_return_type();
        return ctx_.add_type(TypeNode{Span{start, cur().offset - start}, std::move(fn)});
    }
    if (!annotations.empty()) {
        diag_.error("E0120", cur().span(), "expected `fn` after function type annotations");
    }
    if (at(TokenKind::Ident)) {
        NamedType nt;
        nt.path = parse_path();
        if (at(TokenKind::LBracket)) {
            nt.type_args = parse_type_arg_list();
        }
        return ctx_.add_type(TypeNode{Span{start, cur().offset - start}, std::move(nt)});
    }
    diag_.error("E0120", cur().span(),
                "expected type, found `" + std::string(token_kind_name(cur().kind)) + "`");
    return ctx_.add_type(TypeNode{cur().span(), ErrorType{}});
}

std::vector<TypeId> Parser::parse_type_arg_list() {
    std::vector<TypeId> args;
    if (!match(TokenKind::LBracket)) return args;
    while (!at_end() && !at(TokenKind::RBracket)) {
        if (at(TokenKind::Ident) && peek().kind == TokenKind::Eq) {
            const auto key = advance();
            advance();
            const auto value = parse_type();
            args.push_back(ctx_.add_type({{key.offset, cur().offset - key.offset},
                AssociatedArgumentType{std::string(text_of(key)), value}}));
            if (!match(TokenKind::Comma)) break;
            continue;
        }
        DiagEngine diagnostics;
        Parser trial(src_, tokens_, ctx_, diagnostics);
        trial.pos_ = pos_;
        const auto type = trial.parse_type();
        if (!diagnostics.has_errors() && (trial.at(TokenKind::Comma) || trial.at(TokenKind::RBracket))) {
            args.push_back(type);
            pos_ = trial.pos_;
        } else {
            const auto start = cur().offset;
            auto value = parse_expr(0, true);
            args.push_back(ctx_.add_type({{start, cur().offset - start}, ConstArgumentType{value}}));
        }
        if (!match(TokenKind::Comma)) break;
    }
    expect(TokenKind::RBracket, "`]`");
    return args;
}

// ---------------- Statements & Blocks ----------------

ExprId Parser::parse_block() {
    const uint32_t start = cur().offset;
    expect(TokenKind::LBrace, "`{`");
    BlockExpr blk;
    skip_semis();

    while (!at_end() && !at(TokenKind::RBrace)) {
        const size_t before = pos_;
        StmtId st = parse_stmt();
        if (st.valid()) {
            const bool has_semi = match(TokenKind::Semi);
            skip_semis();
            // If last item before '}' is an expression without explicit/ASI semi, treat as tail expr.
            if (!has_semi && at(TokenKind::RBrace)) {
                if (auto* es = std::get_if<ExprStmt>(&ctx_.stmts.get(st.index).kind);
                    es && ctx_.stmts.get(st.index).annotations.empty()) {
                    blk.tail = es->expr;
                    break;
                }
            }
            blk.stmts.push_back(st);
        } else {
            sync_to_stmt_boundary();
        }
        if (pos_ == before) advance();
        skip_semis();
    }
    expect(TokenKind::RBrace, "`}`");
    return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, std::move(blk)});
}

StmtId Parser::parse_stmt() {
    if (at(TokenKind::At) && text_of(peek(1)) != "likely" && text_of(peek(1)) != "unlikely" &&
        !effect_annotation(text_of(peek(1)))) {
        auto annotations = parse_annotations();
        auto stmt = parse_stmt();
        if (stmt.valid()) ctx_.stmts.get(stmt.index).annotations = std::move(annotations);
        return stmt;
    }
    switch (cur().kind) {
        case TokenKind::KwLet: case TokenKind::KwConst: case TokenKind::KwUsing: return parse_let_stmt();
        case TokenKind::KwReturn: return parse_return_stmt();
        case TokenKind::KwDefer: case TokenKind::KwErrdefer: return parse_defer_stmt();
        case TokenKind::KwWhile: return parse_while_stmt();
        case TokenKind::KwFor: return parse_for_stmt();
        case TokenKind::KwBreak: {
            const Span s = advance().span();
            return ctx_.add_stmt(StmtNode{s, BreakStmt{}});
        }
        case TokenKind::KwContinue: {
            const Span s = advance().span();
            return ctx_.add_stmt(StmtNode{s, ContinueStmt{}});
        }
        default: {
            const uint32_t start = cur().offset;
            ExprId e = parse_expr(0, true);
            if (is_assign_op(cur().kind)) {
                const TokenKind op = advance().kind;
                ExprId val = parse_expr(0, true);
                return ctx_.add_stmt(StmtNode{Span{start, cur().offset - start}, AssignStmt{op, e, val}});
            }
            return ctx_.add_stmt(StmtNode{Span{start, cur().offset - start}, ExprStmt{e}});
        }
    }
}

StmtId Parser::parse_let_stmt() {
    LetStmt s;
    s.is_using = at(TokenKind::KwUsing);
    const uint32_t start = advance().offset;
    if (s.is_using && !expect(TokenKind::KwLet, "`let` after `using`")) {
        return ctx_.add_stmt(StmtNode{Span{start, cur().offset - start}, std::move(s)});
    }
    s.is_mut = match(TokenKind::KwMut);
    if (at(TokenKind::LBracket) || at(TokenKind::Dot) || at(TokenKind::KwMove) ||
        (at(TokenKind::Ident) && (peek(1).kind == TokenKind::LBrace || peek(1).kind == TokenKind::LParen ||
            peek(1).kind == TokenKind::Dot || peek(1).kind == TokenKind::Pipe))) {
        s.pattern = parse_pattern();
    } else if (match(TokenKind::LParen)) {
        while (!at_end() && !at(TokenKind::RParen)) {
            if (at(TokenKind::Ident) || at(TokenKind::Underscore)) {
                s.tuple_bindings.emplace_back(text_of(advance()));
            }
            if (!match(TokenKind::Comma)) break;
        }
        expect(TokenKind::RParen, "`)`");
        s.name = "_tuple";
    } else if (at(TokenKind::Ident) || at(TokenKind::Underscore)) {
        s.name = std::string(text_of(advance()));
    } else {
        diag_.error("E0130", cur().span(), "expected variable name after `let`");
    }
    if (s.is_using && (s.name.empty() || s.name == "_" || !s.tuple_bindings.empty())) {
        diag_.error("E0130", Span{start, cur().offset - start}, "`using let` requires a named binding");
    }
    if (match(TokenKind::Colon)) {
        s.type = parse_type();
    }
    if (expect(TokenKind::Eq, "`=`")) {
        s.init = parse_expr(0, true);
    }
    return ctx_.add_stmt(StmtNode{Span{start, cur().offset - start}, std::move(s)});
}

StmtId Parser::parse_return_stmt() {
    const uint32_t start = advance().offset;  // return
    ReturnStmt r;
    if (!at(TokenKind::Semi) && !at(TokenKind::RBrace) && !at_end()) {
        r.value = parse_expr(0, true);
    }
    return ctx_.add_stmt(StmtNode{Span{start, cur().offset - start}, r});
}

StmtId Parser::parse_defer_stmt() {
    const bool error_only = at(TokenKind::KwErrdefer);
    const uint32_t start = advance().offset;
    ExprId e = at(TokenKind::LBrace) ? parse_block() : parse_expr(0, true);
    return ctx_.add_stmt(StmtNode{Span{start, cur().offset - start}, DeferStmt{e, error_only}});
}

StmtId Parser::parse_while_stmt() {
    const uint32_t start = advance().offset;  // while
    ExprId cond = parse_expr(0, false);       // NoStructExpr
    ExprId body = parse_block();
    return ctx_.add_stmt(StmtNode{Span{start, cur().offset - start}, WhileStmt{cond, body}});
}

StmtId Parser::parse_for_stmt() {
    const uint32_t start = advance().offset;  // for
    ForStmt f;
    if (at(TokenKind::Ident) || at(TokenKind::Underscore)) {
        f.binding = std::string(text_of(advance()));
    } else {
        diag_.error("E0131", cur().span(), "expected loop binding after `for`");
    }
    expect(TokenKind::KwIn, "`in`");
    f.iter = parse_expr(0, false);  // NoStructExpr
    f.body = parse_block();
    return ctx_.add_stmt(StmtNode{Span{start, cur().offset - start}, std::move(f)});
}

// ---------------- Expressions (Pratt) ----------------

bool Parser::is_assign_op(TokenKind k) noexcept {
    switch (k) {
        case TokenKind::Eq:
        case TokenKind::PlusEq:
        case TokenKind::MinusEq:
        case TokenKind::StarEq:
        case TokenKind::SlashEq:
        case TokenKind::PercentEq:
        case TokenKind::AmpEq:
        case TokenKind::PipeEq:
        case TokenKind::CaretEq:
        case TokenKind::ShlEq:
        case TokenKind::ShrEq:
            return true;
        default:
            return false;
    }
}

std::pair<uint8_t, uint8_t> Parser::infix_bp(TokenKind k) noexcept {
    switch (k) {
        case TokenKind::KwOrelse:
        case TokenKind::KwCatch:   return {20, 21};
        case TokenKind::PipePipe:  return {30, 31};
        case TokenKind::AmpAmp:    return {40, 41};
        case TokenKind::EqEq:
        case TokenKind::BangEq:
        case TokenKind::Lt:
        case TokenKind::Le:
        case TokenKind::Gt:
        case TokenKind::Ge:        return {50, 51};
        case TokenKind::DotDot:
        case TokenKind::DotDotEq:  return {60, 61};
        case TokenKind::Pipe:      return {70, 71};
        case TokenKind::Caret:     return {80, 81};
        case TokenKind::Amp:       return {90, 91};
        case TokenKind::Shl:
        case TokenKind::Shr:       return {100, 101};
        case TokenKind::Plus:
        case TokenKind::Minus:
        case TokenKind::PlusPlus:  return {110, 111};
        case TokenKind::Star:
        case TokenKind::Slash:
        case TokenKind::Percent:   return {120, 121};
        default:                   return {0, 0};
    }
}

TokenKind Parser::after_bracket_suffix() const noexcept {
    if (!at(TokenKind::LBracket)) return TokenKind::Eof;
    int depth = 0;
    size_t i = pos_;
    while (i < tokens_.size()) {
        const auto k = tokens_[i].kind;
        if (k == TokenKind::LBracket) {
            ++depth;
        } else if (k == TokenKind::RBracket) {
            --depth;
            if (depth == 0) {
                return (i + 1 < tokens_.size()) ? tokens_[i + 1].kind : TokenKind::Eof;
            }
        } else if (k == TokenKind::Semi || k == TokenKind::LBrace || k == TokenKind::RBrace ||
                   k == TokenKind::Eof) {
            return TokenKind::Eof;
        }
        ++i;
    }
    return TokenKind::Eof;
}

ExprId Parser::parse_expr(uint8_t min_bp, bool allow_struct_lit) {
    ExprId lhs = parse_prefix(allow_struct_lit);

    while (!at_end()) {
        // Postfix operators (bp 140)
        if (140 >= min_bp) {
            if (at(TokenKind::Dot) || at(TokenKind::ColonColon)) {
                const bool qualified = at(TokenKind::ColonColon);
                advance();
                const uint32_t start = ctx_.exprs.get(lhs.index).span.offset;
                std::string field;
                if (at(TokenKind::Ident) || at(TokenKind::IntLit) || at(TokenKind::KwNew) ||
                    at(TokenKind::KwContext) || at(TokenKind::KwImport)) {
                    field = std::string(text_of(advance()));
                } else {
                    diag_.error("E0140", cur().span(), qualified
                        ? "expected associated function name after `::`"
                        : "expected field or method name after `.`");
                }
                std::vector<TypeId> targs;
                // Only a direct method call can take type arguments on a member.
                // In self.items[i].field, the bracket indexes items.
                if (after_bracket_suffix() == TokenKind::LParen) {
                    targs = parse_type_arg_list();
                }
                lhs = ctx_.add_expr(ExprNode{Span{start, cur().offset - start},
                                             FieldExpr{lhs, std::move(field), std::move(targs)}});
                continue;
            }
            if (at(TokenKind::LParen) && !cur().after_newline()) {
                const uint32_t start = ctx_.exprs.get(lhs.index).span.offset;
                const auto* callee = std::get_if<IdentExpr>(&ctx_.exprs.get(lhs.index).kind);
                const auto continuation = peek().kind;
                if (callee && callee->path == std::vector<std::string>{"sizeof"} &&
                    (continuation == TokenKind::KwRef || continuation == TokenKind::KwFn ||
                     continuation == TokenKind::At ||
                     (continuation == TokenKind::Ident && peek(2).kind == TokenKind::LBracket &&
                      (text_of(peek()) == "Option" || text_of(peek()) == "Result" || text_of(peek()) == "Key")))) {
                    advance();
                    auto subject = parse_type();
                    expect(TokenKind::RParen, "`)`");
                    lhs = ctx_.add_expr(ExprNode{Span{start, cur().offset - start},
                        IdentExpr{{"sizeof"}, {subject}}});
                    lhs = ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, CallExpr{lhs, {}}});
                } else {
                    auto call = parse_call(lhs);
                    lhs = ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, std::move(call)});
                }
                continue;
            }
            if (at(TokenKind::LBracket) && !cur().after_newline()) {
                const uint32_t start = ctx_.exprs.get(lhs.index).span.offset;
                advance();
                ExprId idx = parse_expr(0, true);
                expect(TokenKind::RBracket, "`]`");
                lhs = ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, IndexExpr{lhs, idx}});
                continue;
            }
            if (at(TokenKind::KwAs)) {
                const uint32_t start = ctx_.exprs.get(lhs.index).span.offset;
                advance();
                TypeId target = parse_primary_type();
                lhs = ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, CastExpr{lhs, target}});
                continue;
            }
        }

        const auto [lbp, rbp] = infix_bp(cur().kind);
        if (lbp == 0 || lbp < min_bp) break;

        const TokenKind op = advance().kind;
        const uint32_t start = ctx_.exprs.get(lhs.index).span.offset;
        if (op == TokenKind::KwCatch) {
            std::string binding;
            if (match(TokenKind::Pipe)) {
                if (at(TokenKind::Ident) || at(TokenKind::Underscore)) {
                    binding = std::string(text_of(advance()));
                }
                expect(TokenKind::Pipe, "`|`");
            }
            ExprId handler = at(TokenKind::LBrace) ? parse_block() : parse_expr(rbp, allow_struct_lit);
            lhs = ctx_.add_expr(ExprNode{Span{start, cur().offset - start},
                                         CatchExpr{lhs, std::move(binding), handler}});
            continue;
        }

        ExprId rhs = parse_expr(rbp, allow_struct_lit);
        lhs = ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, BinaryExpr{op, lhs, rhs}});
    }
    return lhs;
}

ExprId Parser::parse_prefix(bool allow_struct_lit) {
    const uint32_t start = cur().offset;
    switch (cur().kind) {
        case TokenKind::IntLit: {
            auto t = advance();
            return ctx_.add_expr(ExprNode{t.span(), IntExpr{std::string(text_of(t))}});
        }
        case TokenKind::At: {
            advance();
            const auto name = text_of(cur());
            expect(TokenKind::Ident, "expression annotation name");
            if (auto effects = effect_annotation(name)) {
                while (at(TokenKind::At) && effect_annotation(text_of(peek(1)))) {
                    advance();
                    effects |= effect_annotation(text_of(advance()));
                }
                if (at(TokenKind::Pipe) || at(TokenKind::PipePipe)) {
                    const auto closure = parse_closure_expr();
                    auto& node = ctx_.exprs.get(closure.index);
                    std::get<ClosureExpr>(node.kind).effects = effects;
                    node.span.length += node.span.offset - start;
                    node.span.offset = start;
                    return closure;
                }
                diag_.error("E0143", cur().span(), "effect annotation requires a closure expression");
                return ctx_.add_expr({{start, cur().offset - start}, ErrorExpr{}});
            }
            if (name != "likely" && name != "unlikely") {
                diag_.error("E0801", {start, cur().offset - start}, "invalid annotation on expression");
            }
            expect(TokenKind::LParen, "`(`");
            const auto condition = parse_expr(0, true);
            expect(TokenKind::RParen, "`)`");
            return ctx_.add_expr({{start, cur().offset - start}, BranchHintExpr{condition, name == "likely"}});
        }
        case TokenKind::TemplateStart: return parse_template();
        case TokenKind::KwComptime: {
            advance();
            const auto operand = at(TokenKind::LBrace) ? parse_block() : parse_expr(0, allow_struct_lit);
            return ctx_.add_expr({{start, cur().offset - start}, ComptimeExpr{operand}});
        }
        case TokenKind::FloatLit: {
            auto t = advance();
            return ctx_.add_expr(ExprNode{t.span(), FloatExpr{std::string(text_of(t))}});
        }
        case TokenKind::StringLit: {
            auto t = advance();
            return ctx_.add_expr(ExprNode{t.span(), StringExpr{std::string(text_of(t))}});
        }
        case TokenKind::CharLit: {
            auto t = advance();
            return ctx_.add_expr(ExprNode{t.span(), CharExpr{std::string(text_of(t))}});
        }
        case TokenKind::KwTrue:
        case TokenKind::KwFalse: {
            auto t = advance();
            return ctx_.add_expr(ExprNode{t.span(), BoolExpr{t.kind == TokenKind::KwTrue}});
        }
        case TokenKind::KwVoid: {
            auto t = advance();
            return ctx_.add_expr(ExprNode{t.span(), VoidExpr{}});
        }
        case TokenKind::KwContext: {
            auto t = advance();
            return ctx_.add_expr(ExprNode{t.span(), ContextExpr{}});
        }
        case TokenKind::Dot: {
            advance();
            const auto name = std::string(text_of(cur()));
            switch (cur().kind) {
                case TokenKind::KwStruct: case TokenKind::KwEnum: case TokenKind::KwFn:
                case TokenKind::KwImpl: case TokenKind::KwTrait: case TokenKind::KwReturn:
                case TokenKind::KwPackage: advance(); break;
                default: expect(TokenKind::Ident, "a variant name after `.`"); break;
            }
            return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, InferredVariantExpr{name}});
        }
        case TokenKind::Minus:
        case TokenKind::Bang:
        case TokenKind::Tilde:
        case TokenKind::Amp:
        case TokenKind::Star:
        case TokenKind::KwTry:
        case TokenKind::KwMove: {
            const TokenKind op = advance().kind;
            ExprId operand = parse_expr(130, allow_struct_lit);
            return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, UnaryExpr{op, operand}});
        }
        case TokenKind::KwNew: {
            advance();
            ExprId manager;
            if (match(TokenKind::LParen)) {
                manager = parse_expr(0, true);
                expect(TokenKind::RParen, "`)`");
            }
            ExprId operand = parse_prefix(true);
            return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, NewExpr{operand, manager}});
        }
        case TokenKind::LParen: {
            advance();
            ExprId inner = parse_expr(0, true);
            expect(TokenKind::RParen, "`)`");
            return inner;
        }
        case TokenKind::LBracket: {
            advance();
            ArrayLitExpr arr;
            while (!at_end() && !at(TokenKind::RBracket)) {
                arr.elems.push_back(parse_expr(0, true));
                if (!match(TokenKind::Comma)) break;
            }
            expect(TokenKind::RBracket, "`]`");
            return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, std::move(arr)});
        }
        case TokenKind::KwUnsafe: {
            advance();
            ExprId blk = parse_block();
            if (blk.valid()) {
                if (auto* b = std::get_if<BlockExpr>(&ctx_.exprs.get(blk.index).kind)) {
                    b->is_unsafe = true;
                }
            }
            return blk;
        }
        case TokenKind::LBrace:
            return parse_block();
        case TokenKind::KwIf:
            return parse_if_expr();
        case TokenKind::KwMatch:
            return parse_match_expr();
        case TokenKind::KwSelect:
            return parse_select_expr();
        case TokenKind::KwWith:
            return parse_with_expr();
        case TokenKind::Pipe:
        case TokenKind::PipePipe:
            return parse_closure_expr();
        case TokenKind::Ident: {
            std::vector<std::string> path;
            path.emplace_back(text_of(advance()));
            if (allow_struct_lit && at(TokenKind::Dot)) {
                size_t after_path = 0;
                while (peek(after_path).kind == TokenKind::Dot && peek(after_path + 1).kind == TokenKind::Ident) after_path += 2;
                if (after_path && peek(after_path).kind == TokenKind::LBrace) {
                    while (match(TokenKind::Dot)) path.emplace_back(text_of(advance()));
                }
            }
            std::vector<TypeId> targs;
            ExprId index;
            const auto base_end = cur().offset;
            if (at(TokenKind::LBracket) && !cur().after_newline()) {
                const auto bracket_start = pos_;
                DiagEngine diagnostics;
                Parser trial(src_, tokens_, ctx_, diagnostics);
                trial.pos_ = pos_ + 1;
                auto value = trial.parse_expr(0, true);
                if (!diagnostics.has_errors() && trial.at(TokenKind::RBracket)) index = value;
                const auto following = after_bracket_suffix();
                if (index.valid() || following == TokenKind::LParen || following == TokenKind::Dot ||
                    following == TokenKind::ColonColon ||
                    (allow_struct_lit && following == TokenKind::LBrace)) {
                    targs = parse_type_arg_list();
                    // Indexing is a candidate only when both parses consume the same bracket.
                    if (pos_ != trial.pos_ + 1 || targs.size() != 1) index = {};
                } else {
                    pos_ = bracket_start;
                }
            }
            if (allow_struct_lit && at(TokenKind::LBrace)) {
                advance();  // {
                skip_semis();
                StructLitExpr lit;
                lit.path = std::move(path);
                lit.type_args = std::move(targs);
                while (!at_end() && !at(TokenKind::RBrace)) {
                    if (match(TokenKind::DotDot)) {
                        lit.spread_base = parse_expr(0, true);
                        match(TokenKind::Comma);
                        skip_semis();
                        continue;
                    }
                    StructLitField f;
                    if (at(TokenKind::Ident) || at(TokenKind::KwContext)) {
                        f.name = std::string(text_of(advance()));
                    } else {
                        diag_.error("E0141", cur().span(), "expected field name in struct literal");
                        break;
                    }
                    if (match(TokenKind::Colon)) {
                        f.value = parse_expr(0, true);
                    } else {
                        // Shorthand `{ name }`
                        f.value = ctx_.add_expr(ExprNode{cur().span(), IdentExpr{{f.name}, {}}});
                    }
                    lit.fields.push_back(std::move(f));
                    match(TokenKind::Comma);
                    skip_semis();
                }
                expect(TokenKind::RBrace, "`}`");
                return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, std::move(lit)});
            }
            const bool generic_intrinsic = path.size() == 1 &&
                (path.front() == "sizeof" || path.front() == "alignof" ||
                 path.front() == "ptr_load" || path.front() == "ptr_store");
            if (index.valid() && !generic_intrinsic) {
                auto base = ctx_.add_expr({{start, base_end - start}, IdentExpr{std::move(path), {}}});
                return ctx_.add_expr({{start, cur().offset - start}, IndexExpr{base, index, std::move(targs)}});
            }
            return ctx_.add_expr(ExprNode{Span{start, cur().offset - start},
                                          IdentExpr{std::move(path), std::move(targs)}});
        }
        default:
            diag_.error("E0142", cur().span(),
                        "expected expression, found `" + std::string(token_kind_name(cur().kind)) + "`");
            return ctx_.add_expr(ExprNode{cur().span(), ErrorExpr{}});
    }
}

ExprId Parser::parse_template() {
    const auto start = advance();
    const auto tag = text_of(start);
    TemplateExpr result{tag == "sql" ? TemplateTag::Sql : tag == "cmd" ? TemplateTag::Command :
        tag == "log" ? TemplateTag::Log : TemplateTag::Format, {}, {}};
    while (at(TokenKind::TemplatePart)) {
        const auto raw = text_of(advance());
        std::string decoded = decode_string_literal("\"" + std::string(raw) + "\"");
        std::string literal;
        for (size_t i = 0; i < decoded.size(); ++i) {
            literal += decoded[i];
            if ((decoded[i] == '{' || decoded[i] == '}') && i + 1 < decoded.size() &&
                decoded[i + 1] == decoded[i]) ++i;
        }
        result.parts.push_back(std::move(literal));
        if (!at(TokenKind::TemplateHole)) break;
        const auto open = advance();
        TemplateHole hole{{}, {}, open.span()};
        const auto errors = diag_.error_count();
        if (!at(TokenKind::TemplateClose) && !at(TokenKind::TemplateSpec) && !at_end())
            hole.expr = parse_expr(0, true);
        if (at(TokenKind::TemplateSpec)) hole.spec = text_of(advance());
        if (!at(TokenKind::TemplateClose) || diag_.error_count() > errors) {
            diag_.error("E0831", open.span(), "malformed template interpolation expression");
            while (!at_end() && !at(TokenKind::TemplateClose) && !at(TokenKind::TemplateEnd)) advance();
        }
        if (at(TokenKind::TemplateClose)) {
            hole.span.length = advance().span().end() - open.offset;
        }
        result.holes.push_back(std::move(hole));
    }
    const auto end = cur().span().end();
    if (!match(TokenKind::TemplateEnd)) diag_.error("E0830", start.span(), "missing template delimiter");
    return ctx_.add_expr({{start.offset, end - start.offset}, std::move(result)});
}

ExprId Parser::parse_if_expr() {
    const uint32_t start = advance().offset;  // if
    if (match(TokenKind::KwLet)) {
        MatchExpr match_expr;
        match_expr.from_if_let = true;
        const auto pattern = parse_pattern();
        expect(TokenKind::Eq, "`=`");
        match_expr.scrutinee = parse_expr(0, false);
        const auto yes = parse_block();
        const auto no = match(TokenKind::KwElse) ?
            (at(TokenKind::KwIf) ? parse_if_expr() : parse_block()) : ctx_.add_expr({cur().span(), VoidExpr{}});
        match_expr.arms.push_back({ctx_.patterns.get(pattern.index).span, pattern, {}, yes});
        match_expr.arms.push_back({cur().span(), ctx_.add_pattern({cur().span(), WildcardPat{}}), {}, no});
        return ctx_.add_expr({{start, cur().offset - start}, std::move(match_expr)});
    }
    ExprId cond = parse_expr(0, false);       // NoStructExpr
    ExprId then_b = parse_block();
    ExprId else_b{};
    if (match(TokenKind::KwElse)) {
        else_b = at(TokenKind::KwIf) ? parse_if_expr() : parse_block();
    }
    return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, IfExpr{cond, then_b, else_b}});
}

ExprId Parser::parse_match_expr() {
    const uint32_t start = advance().offset;  // match
    MatchExpr m;
    m.scrutinee = parse_expr(0, false);       // NoStructExpr
    if (expect(TokenKind::LBrace, "`{`")) {
        skip_semis();
        while (!at_end() && !at(TokenKind::RBrace)) {
            const uint32_t astart = cur().offset;
            MatchArm arm;
            arm.pat = parse_pattern();
            if (match(TokenKind::KwIf)) {
                arm.guard = parse_expr(0, false);
            }
            if (expect(TokenKind::FatArrow, "`=>`")) {
                arm.body = at(TokenKind::LBrace) ? parse_block() : parse_expr(0, true);
            }
            arm.span = Span{astart, cur().offset - astart};
            m.arms.push_back(std::move(arm));
            match(TokenKind::Comma);
            skip_semis();
        }
        expect(TokenKind::RBrace, "`}`");
    }
    return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, std::move(m)});
}

ExprId Parser::parse_select_expr() {
    const auto start = advance().offset;
    SelectExpr select;
    if (expect(TokenKind::LBrace, "`{`")) {
        skip_semis();
        while (!at_end() && !at(TokenKind::RBrace)) {
            const auto arm_start = cur().offset;
            SelectArm arm;
            const auto head = text_of(cur());
            if (head == "recv") arm.kind = SelectArmKind::Recv;
            else if (head == "send") arm.kind = SelectArmKind::Send;
            else if (head == "tick") arm.kind = SelectArmKind::Tick;
            else if (head != "canceled") {
                diag_.error("E0101", cur().span(), "expected recv, send, tick or canceled select arm");
                while (!at_end() && !at(TokenKind::RBrace)) advance();
                break;
            }
            advance();
            if (arm.kind != SelectArmKind::Canceled && expect(TokenKind::LParen, "`(`")) {
                arm.operand = parse_expr(0, true);
                if (arm.kind == SelectArmKind::Send && expect(TokenKind::Comma, "`,`"))
                    arm.payload = parse_expr(0, true);
                expect(TokenKind::RParen, "`)`");
            }
            if (expect(TokenKind::FatArrow, "`=>`")) {
                if (arm.kind == SelectArmKind::Recv && match(TokenKind::Pipe)) {
                    if (at(TokenKind::Ident) || at(TokenKind::Underscore)) arm.binder = text_of(advance());
                    else expect(TokenKind::Ident, "select recv binding name");
                    expect(TokenKind::Pipe, "`|`");
                }
                arm.body = at(TokenKind::LBrace) ? parse_block() : parse_expr(0, true);
            }
            arm.span = {arm_start, cur().offset - arm_start};
            select.arms.push_back(std::move(arm));
            match(TokenKind::Comma);
            skip_semis();
        }
        expect(TokenKind::RBrace, "`}`");
    }
    return ctx_.add_expr({{start, cur().offset - start}, std::move(select)});
}

PatternId Parser::parse_pattern() {
    const auto first = parse_pattern_atom();
    if (!match(TokenKind::Pipe)) return first;
    OrPat alternatives{{first}};
    do { alternatives.alternatives.push_back(parse_pattern_atom()); } while (match(TokenKind::Pipe));
    const auto start = ctx_.patterns.get(first.index).span.offset;
    return ctx_.add_pattern({{start, cur().offset - start}, std::move(alternatives)});
}

PatternId Parser::parse_pattern_atom() {
    const auto start = cur().offset;
    const auto finish = [&](auto value) { return ctx_.add_pattern({{start, cur().offset - start}, std::move(value)}); };
    if (match(TokenKind::Underscore)) return finish(WildcardPat{});
    if (at(TokenKind::KwTrue) || at(TokenKind::KwFalse)) return finish(BoolPat{advance().kind == TokenKind::KwTrue});
    if (at(TokenKind::CharLit)) return finish(IntPat{std::string(text_of(advance())), false, true});
    if (at(TokenKind::IntLit) || (at(TokenKind::Minus) && peek(1).kind == TokenKind::IntLit)) {
        const bool negative = match(TokenKind::Minus);
        return finish(IntPat{std::string(text_of(advance())), negative});
    }
    if (match(TokenKind::LParen)) {
        const auto grouped = parse_pattern();
        expect(TokenKind::RParen, "`)`");
        return grouped;
    }
    if (match(TokenKind::LBracket)) {
        SlicePat slice;
        skip_semis();
        bool rest = false;
        while (!at_end() && !at(TokenKind::RBracket)) {
            SlicePat::Segment segment;
            if (match(TokenKind::DotDot)) {
                segment.is_rest = true;
                if (std::exchange(rest, true)) diag_.error("E0842", cur().span(), "slice pattern has more than one rest");
                if (at(TokenKind::Ident) || at(TokenKind::Underscore) || at(TokenKind::KwMove) || at(TokenKind::KwMut))
                    segment.pattern = parse_pattern_atom();
            } else {
                segment.pattern = parse_pattern();
                if (match(TokenKind::Colon)) {
                    if (match(TokenKind::Minus)) segment.width = "-";
                    if (at(TokenKind::IntLit)) segment.width += text_of(advance());
                    else {
                        diag_.error("E0843", cur().span(), "expected a fixed byte width");
                        segment.width += '0';
                    }
                }
            }
            slice.elements.push_back(std::move(segment));
            if (!match(TokenKind::Comma)) break;
            skip_semis();
        }
        expect(TokenKind::RBracket, "`]`");
        return finish(std::move(slice));
    }
    const bool moved = match(TokenKind::KwMove);
    if (moved || at(TokenKind::KwMut)) {
        const bool mut = match(TokenKind::KwMut);
        const auto name = std::string(text_of(cur()));
        expect(TokenKind::Ident, "pattern binding");
        return finish(BindPat{name, moved ? BindingMode::Move : mut ? BindingMode::Mut : BindingMode::Read});
    }
    const bool inferred = match(TokenKind::Dot);
    if (at(TokenKind::Ident)) {
        auto name = std::string(text_of(advance()));
        if (!inferred && match(TokenKind::LBrace)) {
            StructPat structure{std::move(name), {}, false};
            skip_semis();
            while (!at_end() && !at(TokenKind::RBrace)) {
                if (match(TokenKind::DotDot)) {
                    if (structure.has_rest) diag_.error("E0841", cur().span(), "duplicate struct rest pattern");
                    structure.has_rest = true;
                } else if (at(TokenKind::Ident) || at(TokenKind::KwContext)) {
                    const auto field = advance();
                    const auto key = std::string(text_of(field));
                    const auto child = match(TokenKind::Colon) ? parse_pattern() :
                        ctx_.add_pattern({field.span(), BindPat{key}});
                    structure.fields.emplace_back(key, child);
                } else {
                    diag_.error("E0841", cur().span(), "expected a field in struct pattern");
                    advance();
                }
                if (!match(TokenKind::Comma)) break;
                skip_semis();
            }
            expect(TokenKind::RBrace, "`}`");
            return finish(std::move(structure));
        }
        VariantPat variant{{}, std::move(name), {}, inferred};
        if (!inferred && match(TokenKind::Dot)) {
            variant.enum_name = std::exchange(variant.variant, std::string(text_of(cur())));
            expect(TokenKind::Ident, "variant name");
            variant.explicit_variant = true;
        }
        if (match(TokenKind::LParen)) {
            variant.explicit_variant = true;
            while (!at_end() && !at(TokenKind::RParen)) {
                variant.payload.push_back(parse_pattern());
                if (!match(TokenKind::Comma)) break;
            }
            expect(TokenKind::RParen, "`)`");
        }
        return finish(std::move(variant));
    }
    diag_.error("E0844", cur().span(), "expected a match pattern");
    if (!at_end() && !at(TokenKind::RBrace)) advance();
    return finish(WildcardPat{});
}

ExprId Parser::parse_with_expr() {
    const uint32_t start = advance().offset;  // with
    WithExpr w;
    if (expect(TokenKind::LParen, "`(`")) {
        while (!at_end() && !at(TokenKind::RParen)) {
            WithBinding b;
            size_t offset = 1;
            while (peek(offset).kind == TokenKind::Dot && peek(offset + 1).kind == TokenKind::Ident) offset += 2;
            if (at(TokenKind::Ident) && peek(offset).kind == TokenKind::Colon) {
                for (const auto& part : parse_path()) {
                    if (!b.name.empty()) b.name += '.';
                    b.name += part;
                }
                advance();  // :
                b.value = parse_expr(0, true);
            } else {
                b.value = parse_expr(0, true);
            }
            w.bindings.push_back(std::move(b));
            if (!match(TokenKind::Comma)) break;
        }
        expect(TokenKind::RParen, "`)`");
    }
    w.body = parse_block();
    return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, std::move(w)});
}

ExprId Parser::parse_closure_expr() {
    const uint32_t start = cur().offset;
    ClosureExpr c;
    if (match(TokenKind::PipePipe)) {
        // zero-arg closure `|| body`
    } else if (match(TokenKind::Pipe)) {
        while (!at_end() && !at(TokenKind::Pipe)) {
            if (at(TokenKind::Ident) || at(TokenKind::Underscore)) {
                c.params.emplace_back(text_of(advance()));
            } else {
                diag_.error("E0143", cur().span(), "expected closure parameter");
                break;
            }
            // The closing pipe delimits the parameter list. A union parameter
            // type can still be written in parentheses.
            c.param_types.push_back(match(TokenKind::Colon) ? parse_primary_type() : TypeId{});
            if (!match(TokenKind::Comma)) break;
        }
        expect(TokenKind::Pipe, "`|`");
    }
    if (match(TokenKind::Arrow)) c.ret = parse_type();
    c.body = at(TokenKind::LBrace) ? parse_block() : parse_expr(0, true);
    return ctx_.add_expr(ExprNode{Span{start, cur().offset - start}, std::move(c)});
}

CallExpr Parser::parse_call(ExprId callee) {
    CallExpr call{callee, {}};
    expect(TokenKind::LParen, "`(`");
    while (!at_end() && !at(TokenKind::RParen)) {
        if (at(TokenKind::Ident) && peek().kind == TokenKind::Colon) {
            advance();
            advance();
        }
        call.mut_args.push_back(match(TokenKind::KwMut));
        call.args.push_back(parse_expr(0, true));
        if (!match(TokenKind::Comma)) break;
    }
    expect(TokenKind::RParen, "`)`");
    return call;
}

// ---------------- AST Dumper ----------------

namespace {

void indent(std::ostream& out, int depth) {
    for (int i = 0; i < depth; ++i) out << "  ";
}

std::string join_path(const std::vector<std::string>& p) {
    std::string s;
    for (size_t i = 0; i < p.size(); ++i) {
        if (i > 0) s += '.';
        s += p[i];
    }
    return s;
}

std::string fmt_type(const AstContext& ctx, TypeId id) {
    if (!id.valid()) return "_";
    const auto& t = ctx.types.get(id.index);
    return std::visit(
        [&](const auto& v) -> std::string {
            using T = std::decay_t<decltype(v)>;
            if constexpr (std::is_same_v<T, VoidType>) {
                return "void";
            } else if constexpr (std::is_same_v<T, ErrorType>) {
                return "<err>";
            } else if constexpr (std::is_same_v<T, NamedType>) {
                std::string s = join_path(v.path);
                if (!v.type_args.empty()) {
                    s += '[';
                    for (size_t i = 0; i < v.type_args.size(); ++i) {
                        if (i > 0) s += ", ";
                        s += fmt_type(ctx, v.type_args[i]);
                    }
                    s += ']';
                }
                return s;
            } else if constexpr (std::is_same_v<T, SliceType>) {
                return (v.is_mut ? "[]mut " : "[]") + fmt_type(ctx, v.elem);
            } else if constexpr (std::is_same_v<T, FixedArrayType>) {
                return "[length]" + fmt_type(ctx, v.element);
            } else if constexpr (std::is_same_v<T, ConstArgumentType>) {
                return "<const>";
            } else if constexpr (std::is_same_v<T, RefType>) {
                return std::string(ref_prefix(v.cap)) + fmt_type(ctx, v.inner);
            } else if constexpr (std::is_same_v<T, DynType>) {
                return std::string(v.is_own ? "own dyn " : "dyn ") + fmt_type(ctx, v.trait_type);
            } else if constexpr (std::is_same_v<T, AssociatedArgumentType>) {
                return v.name + " = " + fmt_type(ctx, v.value);
            } else if constexpr (std::is_same_v<T, FnType>) {
                std::string s;
                if (v.effects & Pure) s += "@pure ";
                if (v.effects & NoAlloc) s += "@no_alloc ";
                if (v.effects & NoSuspend) s += "@no_suspend ";
                s += "fn(";
                for (size_t i = 0; i < v.params.size(); ++i) {
                    if (i > 0) s += ", ";
                    s += fmt_type(ctx, v.params[i]);
                }
                s += ")";
                if (v.ret.valid()) s += " -> " + fmt_type(ctx, v.ret);
                return s;
            } else if constexpr (std::is_same_v<T, UnionType>) {
                std::string s;
                for (size_t i = 0; i < v.members.size(); ++i) {
                    if (i > 0) s += " | ";
                    s += fmt_type(ctx, v.members[i]);
                }
                return s;
            }
        },
        t.kind);
}

void dump_expr(const AstContext& ctx, ExprId id, std::ostream& out, int depth);

void dump_stmt(const AstContext& ctx, StmtId id, std::ostream& out, int depth) {
    if (!id.valid()) return;
    indent(out, depth);
    const auto& s = ctx.stmts.get(id.index);
    std::visit(
        [&](const auto& v) {
            using T = std::decay_t<decltype(v)>;
            if constexpr (std::is_same_v<T, LetStmt>) {
                out << (v.is_using ? "(using let " : "(let ") << (v.is_mut ? "mut " : "") << v.name;
                if (v.type.valid()) out << " : " << fmt_type(ctx, v.type);
                out << "\n";
                dump_expr(ctx, v.init, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, AssignStmt>) {
                out << "(assign " << token_kind_name(v.op) << "\n";
                dump_expr(ctx, v.target, out, depth + 1);
                dump_expr(ctx, v.value, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, ReturnStmt>) {
                out << "(return";
                if (v.value.valid()) {
                    out << "\n";
                    dump_expr(ctx, v.value, out, depth + 1);
                    indent(out, depth);
                }
                out << ")\n";
            } else if constexpr (std::is_same_v<T, DeferStmt>) {
                out << (v.error_only ? "(errdefer\n" : "(defer\n");
                dump_expr(ctx, v.expr, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, WhileStmt>) {
                out << "(while\n";
                dump_expr(ctx, v.cond, out, depth + 1);
                dump_expr(ctx, v.body, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, ForStmt>) {
                out << "(for " << v.binding << "\n";
                dump_expr(ctx, v.iter, out, depth + 1);
                dump_expr(ctx, v.body, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, BreakStmt>) {
                out << "(break)\n";
            } else if constexpr (std::is_same_v<T, ContinueStmt>) {
                out << "(continue)\n";
            } else if constexpr (std::is_same_v<T, ExprStmt>) {
                out << "(expr\n";
                dump_expr(ctx, v.expr, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            }
        },
        s.kind);
}

void dump_expr(const AstContext& ctx, ExprId id, std::ostream& out, int depth) {
    if (!id.valid()) return;
    indent(out, depth);
    const auto& e = ctx.exprs.get(id.index);
    std::visit(
        [&](const auto& v) {
            using T = std::decay_t<decltype(v)>;
            if constexpr (std::is_same_v<T, IntExpr>) {
                out << "(int " << v.text << ")\n";
            } else if constexpr (std::is_same_v<T, FloatExpr>) {
                out << "(float " << v.text << ")\n";
            } else if constexpr (std::is_same_v<T, StringExpr>) {
                out << "(str " << v.text << ")\n";
            } else if constexpr (std::is_same_v<T, CharExpr>) {
                out << "(char " << v.text << ")\n";
            } else if constexpr (std::is_same_v<T, BoolExpr>) {
                out << "(bool " << (v.value ? "true" : "false") << ")\n";
            } else if constexpr (std::is_same_v<T, VoidExpr>) {
                out << "(void)\n";
            } else if constexpr (std::is_same_v<T, ContextExpr>) {
                out << "(context)\n";
            } else if constexpr (std::is_same_v<T, InferredVariantExpr>) {
                out << "(variant ." << v.name << ")\n";
            } else if constexpr (std::is_same_v<T, IdentExpr>) {
                out << "(ident " << join_path(v.path) << ")\n";
            } else if constexpr (std::is_same_v<T, NewExpr>) {
                out << "(new\n";
                dump_expr(ctx, v.manager, out, depth + 1);
                dump_expr(ctx, v.operand, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, UnaryExpr>) {
                out << "(unary " << token_kind_name(v.op) << "\n";
                dump_expr(ctx, v.operand, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, BinaryExpr>) {
                out << "(bin " << token_kind_name(v.op) << "\n";
                dump_expr(ctx, v.lhs, out, depth + 1);
                dump_expr(ctx, v.rhs, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, CastExpr>) {
                out << "(as " << fmt_type(ctx, v.target) << "\n";
                dump_expr(ctx, v.expr, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, CallExpr>) {
                out << "(call\n";
                dump_expr(ctx, v.callee, out, depth + 1);
                for (auto a : v.args) dump_expr(ctx, a, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, IndexExpr>) {
                out << "(index\n";
                dump_expr(ctx, v.base, out, depth + 1);
                dump_expr(ctx, v.index, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, FieldExpr>) {
                out << "(field ." << v.field << "\n";
                dump_expr(ctx, v.base, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, StructLitExpr>) {
                out << "(struct_lit " << join_path(v.path) << " fields=" << v.fields.size() << ")\n";
            } else if constexpr (std::is_same_v<T, ArrayLitExpr>) {
                out << "(array elems=" << v.elems.size() << ")\n";
            } else if constexpr (std::is_same_v<T, ClosureExpr>) {
                out << "(closure params=" << v.params.size() << "\n";
                dump_expr(ctx, v.body, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, CatchExpr>) {
                out << "(catch |" << v.err_binding << "|\n";
                dump_expr(ctx, v.lhs, out, depth + 1);
                dump_expr(ctx, v.handler, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, BlockExpr>) {
                out << "(block\n";
                for (auto s : v.stmts) dump_stmt(ctx, s, out, depth + 1);
                if (v.tail.valid()) dump_expr(ctx, v.tail, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, IfExpr>) {
                out << "(if\n";
                dump_expr(ctx, v.cond, out, depth + 1);
                dump_expr(ctx, v.then_branch, out, depth + 1);
                if (v.else_branch.valid()) dump_expr(ctx, v.else_branch, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, MatchExpr>) {
                out << "(match arms=" << v.arms.size() << ")\n";
            } else if constexpr (std::is_same_v<T, SelectExpr>) {
                out << "(select arms=" << v.arms.size() << ")\n";
            } else if constexpr (std::is_same_v<T, WithExpr>) {
                out << "(with bindings=" << v.bindings.size() << "\n";
                dump_expr(ctx, v.body, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, ErrorExpr>) {
                out << "(error_expr)\n";
            }
        },
        e.kind);
}

void dump_decl(const AstContext& ctx, DeclId id, std::ostream& out, int depth) {
    indent(out, depth);
    const auto& d = ctx.decls.get(id.index);
    std::visit(
        [&](const auto& v) {
            using T = std::decay_t<decltype(v)>;
            if constexpr (std::is_same_v<T, StructDecl>) {
                out << "(struct " << v.name << " fields=" << v.fields.size() << ")\n";
            } else if constexpr (std::is_same_v<T, EnumDecl>) {
                out << "(enum " << v.name << " variants=" << v.variants.size() << ")\n";
            } else if constexpr (std::is_same_v<T, TraitDecl>) {
                out << "(trait " << v.name << " methods=" << v.methods.size() << ")\n";
            } else if constexpr (std::is_same_v<T, ImplDecl>) {
                out << "(impl ";
                if (v.trait_type.valid()) out << fmt_type(ctx, v.trait_type) << " for ";
                out << fmt_type(ctx, v.target_type) << " methods=" << v.methods.size() << ")\n";
            } else if constexpr (std::is_same_v<T, FnDecl>) {
                out << "(fn " << v.name << " -> " << fmt_type(ctx, v.ret_type) << "\n";
                if (v.body.valid()) dump_expr(ctx, v.body, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, GlobalDecl>) {
                out << "(global " << v.binding.name << " : " << fmt_type(ctx, v.binding.type) << "\n";
                dump_expr(ctx, v.binding.init, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            } else if constexpr (std::is_same_v<T, TypeAliasDecl>) {
                out << "(type " << v.name << " = " << fmt_type(ctx, v.target) << ")\n";
            } else if constexpr (std::is_same_v<T, TestDecl>) {
                out << "(" << token_kind_name(v.kind) << " " << v.name << "\n";
                dump_expr(ctx, v.body, out, depth + 1);
                indent(out, depth);
                out << ")\n";
            }
        },
        d.kind);
}

}  // namespace

void dump_ast(const AstContext& ctx, const FileAst& file, std::ostream& out) {
    out << "(file";
    if (!file.package_path.empty()) {
        out << " package=" << join_path(file.package_path);
    }
    out << " imports=" << file.imports.size() << "\n";
    for (auto d : file.decls) {
        dump_decl(ctx, d, out, 1);
    }
    out << ")\n";
}

}  // namespace keel
