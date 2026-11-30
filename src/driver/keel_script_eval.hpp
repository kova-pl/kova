#pragma once

#include "json_string.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <functional>
#include <limits>
#include <map>
#include <memory>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <variant>
#include <vector>

namespace keel::driver::repl {

class ReplSandboxError : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

class ReplTransactionError : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

struct KsValue;
using KsArray = std::vector<KsValue>;
using KsObject = std::map<std::string, KsValue, std::less<>>;

struct KsHostObject {
    virtual ~KsHostObject() = default;
    virtual std::string type_name() const = 0;
    virtual KsValue get_property(std::string_view prop);
    virtual KsValue invoke_method(std::string_view method, const std::vector<KsValue>& args) = 0;
    virtual std::string describe_json() const {
        return "{\"hostObject\":" + json_string(type_name()) + "}";
    }
};

struct KsClosure;

struct KsValue {
    struct Undefined {};
    struct Null {};
    using Storage = std::variant<
        Undefined,
        Null,
        bool,
        double,
        std::string,
        std::shared_ptr<KsArray>,
        std::shared_ptr<KsObject>,
        std::shared_ptr<KsHostObject>,
        std::shared_ptr<KsClosure>>;

    Storage data = Undefined{};

    static KsValue undefined() { return KsValue{Undefined{}}; }
    static KsValue null() { return KsValue{Null{}}; }
    static KsValue boolean(bool v) { return KsValue{v}; }
    static KsValue number(double v) { return KsValue{v}; }
    static KsValue integer(int64_t v) { return KsValue{static_cast<double>(v)}; }
    static KsValue string(std::string v) { return KsValue{std::move(v)}; }
    static KsValue array(KsArray items = {}) {
        return KsValue{std::make_shared<KsArray>(std::move(items))};
    }
    static KsValue object(KsObject props = {}) {
        return KsValue{std::make_shared<KsObject>(std::move(props))};
    }
    static KsValue host(std::shared_ptr<KsHostObject> h) {
        return KsValue{std::move(h)};
    }

    bool is_undefined() const { return std::holds_alternative<Undefined>(data); }
    bool is_null() const { return std::holds_alternative<Null>(data); }
    bool is_bool() const { return std::holds_alternative<bool>(data); }
    bool is_number() const { return std::holds_alternative<double>(data); }
    bool is_string() const { return std::holds_alternative<std::string>(data); }
    bool is_array() const { return std::holds_alternative<std::shared_ptr<KsArray>>(data); }
    bool is_object() const { return std::holds_alternative<std::shared_ptr<KsObject>>(data); }
    bool is_host() const { return std::holds_alternative<std::shared_ptr<KsHostObject>>(data); }
    bool is_closure() const { return std::holds_alternative<std::shared_ptr<KsClosure>>(data); }

    bool truthy() const {
        if (is_undefined() || is_null()) return false;
        if (const auto* b = std::get_if<bool>(&data)) return *b;
        if (const auto* n = std::get_if<double>(&data)) return *n != 0.0 && !std::isnan(*n);
        if (const auto* s = std::get_if<std::string>(&data)) return !s->empty();
        return true;
    }

    double as_number(double fallback = 0.0) const {
        if (const auto* n = std::get_if<double>(&data)) return *n;
        if (const auto* b = std::get_if<bool>(&data)) return *b ? 1.0 : 0.0;
        return fallback;
    }

    int64_t as_int(int64_t fallback = 0) const {
        if (const auto* n = std::get_if<double>(&data)) return static_cast<int64_t>(*n);
        return fallback;
    }

    std::string as_string(std::string fallback = {}) const {
        if (const auto* s = std::get_if<std::string>(&data)) return *s;
        if (is_undefined() || is_null()) return fallback;
        if (const auto* b = std::get_if<bool>(&data)) return *b ? "true" : "false";
        if (const auto* n = std::get_if<double>(&data)) {
            const double intpart = std::trunc(*n);
            if (std::isfinite(*n) && *n == intpart &&
                *n >= static_cast<double>(std::numeric_limits<int64_t>::min() / 2) &&
                *n <= static_cast<double>(std::numeric_limits<int64_t>::max() / 2)) {
                return std::to_string(static_cast<int64_t>(*n));
            }
            std::ostringstream oss;
            oss << *n;
            return oss.str();
        }
        return to_json();
    }

    const KsArray& as_array() const {
        static const KsArray empty;
        if (const auto* a = std::get_if<std::shared_ptr<KsArray>>(&data)) return **a;
        return empty;
    }

    const KsObject& as_object() const {
        static const KsObject empty;
        if (const auto* o = std::get_if<std::shared_ptr<KsObject>>(&data)) return **o;
        return empty;
    }

    KsValue prop(std::string_view key) const {
        if (const auto* o = std::get_if<std::shared_ptr<KsObject>>(&data)) {
            if (const auto it = (*o)->find(key); it != (*o)->end()) return it->second;
        }
        return undefined();
    }

    static KsValue from_sema_json(const sema::Json& j) {
        if (std::holds_alternative<std::monostate>(j.value)) return null();
        if (const auto* b = std::get_if<bool>(&j.value)) return boolean(*b);
        if (std::holds_alternative<sema::Json::Number>(j.value)) {
            if (const auto iv = j.number<int64_t>()) return integer(*iv);
            return number(std::strtod(std::string(j.source).c_str(), nullptr));
        }
        if (const auto* s = std::get_if<std::string>(&j.value)) return string(*s);
        if (const auto* arr = std::get_if<sema::Json::Array>(&j.value)) {
            KsArray out;
            out.reserve(arr->size());
            for (const auto& el : *arr) out.push_back(from_sema_json(el));
            return array(std::move(out));
        }
        if (const auto* obj = std::get_if<sema::Json::Object>(&j.value)) {
            KsObject out;
            for (const auto& [k, v] : *obj) out.emplace(k, from_sema_json(v));
            return object(std::move(out));
        }
        return null();
    }

    std::string to_json() const {
        if (is_undefined() || is_null()) return "null";
        if (const auto* b = std::get_if<bool>(&data)) return *b ? "true" : "false";
        if (const auto* n = std::get_if<double>(&data)) {
            if (!std::isfinite(*n)) return "null";
            const double intpart = std::trunc(*n);
            if (*n == intpart &&
                *n >= static_cast<double>(std::numeric_limits<int64_t>::min() / 2) &&
                *n <= static_cast<double>(std::numeric_limits<int64_t>::max() / 2)) {
                return std::to_string(static_cast<int64_t>(*n));
            }
            std::ostringstream oss;
            oss << *n;
            return oss.str();
        }
        if (const auto* s = std::get_if<std::string>(&data)) return json_string(*s);
        if (const auto* a = std::get_if<std::shared_ptr<KsArray>>(&data)) {
            std::string out = "[";
            for (std::size_t i = 0; i < (*a)->size(); ++i) {
                if (i > 0) out += ',';
                out += (**a)[i].to_json();
            }
            out += ']';
            return out;
        }
        if (const auto* o = std::get_if<std::shared_ptr<KsObject>>(&data)) {
            std::string out = "{";
            bool first = true;
            for (const auto& [k, v] : **o) {
                if (v.is_undefined()) continue;
                if (!first) out += ',';
                first = false;
                out += json_string(k) + ":" + v.to_json();
            }
            out += '}';
            return out;
        }
        if (const auto* h = std::get_if<std::shared_ptr<KsHostObject>>(&data)) {
            return (*h)->describe_json();
        }
        return "\"[Function]\"";
    }

    bool equals(const KsValue& other) const {
        if (data.index() != other.data.index()) return false;
        if (is_undefined() || is_null()) return true;
        if (const auto* b = std::get_if<bool>(&data)) return *b == std::get<bool>(other.data);
        if (const auto* n = std::get_if<double>(&data)) return *n == std::get<double>(other.data);
        if (const auto* s = std::get_if<std::string>(&data))
            return *s == std::get<std::string>(other.data);
        return to_json() == other.to_json();
    }
};

inline KsValue KsHostObject::get_property(std::string_view) { return KsValue::undefined(); }

// ── AST & Lexer for deterministic `keel-script` TypeScript-subset ───────────

namespace ks_detail {

enum class TokKind {
    Eof,
    Ident,
    Number,
    String,
    LParen,
    RParen,
    LBrace,
    RBrace,
    LBracket,
    RBracket,
    Dot,
    Ellipsis,
    Comma,
    Semi,
    Colon,
    Question,
    QuestionQuestion,
    Arrow,
    Assign,
    PlusAssign,
    MinusAssign,
    EqEq,
    EqEqEq,
    BangEq,
    BangEqEq,
    Lt,
    Le,
    Gt,
    Ge,
    AndAnd,
    OrOr,
    Plus,
    Minus,
    Star,
    Slash,
    Percent,
    Bang,
    Pipe,
};

struct Token {
    TokKind kind = TokKind::Eof;
    std::string text;
    double num = 0.0;
    int line = 1;
};

inline std::vector<Token> tokenize(std::string_view src) {
    std::vector<Token> tokens;
    std::size_t i = 0;
    int line = 1;
    const auto n = src.size();
    while (i < n) {
        const char ch = src[i];
        if (ch == '\n') {
            ++line;
            ++i;
            continue;
        }
        if (std::isspace(static_cast<unsigned char>(ch))) {
            ++i;
            continue;
        }
        if (ch == '/' && i + 1 < n && src[i + 1] == '/') {
            i += 2;
            while (i < n && src[i] != '\n') ++i;
            continue;
        }
        if (ch == '/' && i + 1 < n && src[i + 1] == '*') {
            i += 2;
            while (i + 1 < n && !(src[i] == '*' && src[i + 1] == '/')) {
                if (src[i] == '\n') ++line;
                ++i;
            }
            i = std::min(n, i + 2);
            continue;
        }
        if (ch == '"' || ch == '\'' || ch == '`') {
            const char quote = ch;
            ++i;
            std::string val;
            while (i < n && src[i] != quote) {
                if (src[i] == '\n') ++line;
                if (src[i] == '\\' && i + 1 < n) {
                    ++i;
                    switch (src[i]) {
                        case 'n': val.push_back('\n'); break;
                        case 'r': val.push_back('\r'); break;
                        case 't': val.push_back('\t'); break;
                        case '\\': val.push_back('\\'); break;
                        case '"': val.push_back('"'); break;
                        case '\'': val.push_back('\''); break;
                        case '`': val.push_back('`'); break;
                        default: val.push_back(src[i]); break;
                    }
                    ++i;
                    continue;
                }
                val.push_back(src[i++]);
            }
            if (i >= n) throw ReplSandboxError("unterminated string literal in REPL cell");
            ++i;
            tokens.push_back({TokKind::String, std::move(val), 0.0, line});
            continue;
        }
        if (std::isdigit(static_cast<unsigned char>(ch))) {
            std::size_t start = i;
            while (i < n && (std::isdigit(static_cast<unsigned char>(src[i])) || src[i] == '_' || src[i] == '.')) {
                ++i;
            }
            std::string clean;
            for (std::size_t k = start; k < i; ++k)
                if (src[k] != '_') clean.push_back(src[k]);
            tokens.push_back({TokKind::Number, clean, std::strtod(clean.c_str(), nullptr), line});
            continue;
        }
        if (std::isalpha(static_cast<unsigned char>(ch)) || ch == '_' || ch == '$') {
            std::size_t start = i;
            while (i < n && (std::isalnum(static_cast<unsigned char>(src[i])) || src[i] == '_' || src[i] == '$')) {
                ++i;
            }
            tokens.push_back({TokKind::Ident, std::string(src.substr(start, i - start)), 0.0, line});
            continue;
        }
        if (i + 2 < n) {
            const auto three = src.substr(i, 3);
            if (three == "===") { tokens.push_back({TokKind::EqEqEq, "===", 0, line}); i += 3; continue; }
            if (three == "!==") { tokens.push_back({TokKind::BangEqEq, "!==", 0, line}); i += 3; continue; }
            if (three == "...") { tokens.push_back({TokKind::Ellipsis, "...", 0, line}); i += 3; continue; }
        }
        if (i + 1 < n) {
            const auto two = src.substr(i, 2);
            if (two == "=>") { tokens.push_back({TokKind::Arrow, "=>", 0, line}); i += 2; continue; }
            if (two == "==") { tokens.push_back({TokKind::EqEq, "==", 0, line}); i += 2; continue; }
            if (two == "!=") { tokens.push_back({TokKind::BangEq, "!=", 0, line}); i += 2; continue; }
            if (two == "<=") { tokens.push_back({TokKind::Le, "<=", 0, line}); i += 2; continue; }
            if (two == ">=") { tokens.push_back({TokKind::Ge, ">=", 0, line}); i += 2; continue; }
            if (two == "&&") { tokens.push_back({TokKind::AndAnd, "&&", 0, line}); i += 2; continue; }
            if (two == "||") { tokens.push_back({TokKind::OrOr, "||", 0, line}); i += 2; continue; }
            if (two == "??") { tokens.push_back({TokKind::QuestionQuestion, "??", 0, line}); i += 2; continue; }
            if (two == "+=") { tokens.push_back({TokKind::PlusAssign, "+=", 0, line}); i += 2; continue; }
            if (two == "-=") { tokens.push_back({TokKind::MinusAssign, "-=", 0, line}); i += 2; continue; }
        }
        ++i;
        switch (ch) {
            case '(': tokens.push_back({TokKind::LParen, "(", 0, line}); break;
            case ')': tokens.push_back({TokKind::RParen, ")", 0, line}); break;
            case '{': tokens.push_back({TokKind::LBrace, "{", 0, line}); break;
            case '}': tokens.push_back({TokKind::RBrace, "}", 0, line}); break;
            case '[': tokens.push_back({TokKind::LBracket, "[", 0, line}); break;
            case ']': tokens.push_back({TokKind::RBracket, "]", 0, line}); break;
            case '.': tokens.push_back({TokKind::Dot, ".", 0, line}); break;
            case ',': tokens.push_back({TokKind::Comma, ",", 0, line}); break;
            case ';': tokens.push_back({TokKind::Semi, ";", 0, line}); break;
            case ':': tokens.push_back({TokKind::Colon, ":", 0, line}); break;
            case '?': tokens.push_back({TokKind::Question, "?", 0, line}); break;
            case '=': tokens.push_back({TokKind::Assign, "=", 0, line}); break;
            case '<': tokens.push_back({TokKind::Lt, "<", 0, line}); break;
            case '>': tokens.push_back({TokKind::Gt, ">", 0, line}); break;
            case '+': tokens.push_back({TokKind::Plus, "+", 0, line}); break;
            case '-': tokens.push_back({TokKind::Minus, "-", 0, line}); break;
            case '*': tokens.push_back({TokKind::Star, "*", 0, line}); break;
            case '/': tokens.push_back({TokKind::Slash, "/", 0, line}); break;
            case '%': tokens.push_back({TokKind::Percent, "%", 0, line}); break;
            case '!': tokens.push_back({TokKind::Bang, "!", 0, line}); break;
            case '|': tokens.push_back({TokKind::Pipe, "|", 0, line}); break;
            default:
                throw ReplSandboxError(std::string("unexpected character `") + ch + "` in REPL cell");
        }
    }
    tokens.push_back({TokKind::Eof, "", 0, line});
    return tokens;
}

struct Expr;
struct Stmt;
using ExprPtr = std::shared_ptr<Expr>;
using StmtPtr = std::shared_ptr<Stmt>;

struct Expr {
    struct Lit { KsValue val; };
    struct Var { std::string name; };
    struct ArrayLit { std::vector<ExprPtr> items; };
    struct ObjLit { std::vector<std::pair<std::string, ExprPtr>> entries; };
    struct Member { ExprPtr obj; std::string prop; };
    struct Index { ExprPtr obj; ExprPtr idx; };
    struct Call { ExprPtr callee; std::vector<ExprPtr> args; };
    struct Unary { TokKind op; ExprPtr rhs; };
    struct Binary { TokKind op; ExprPtr lhs; ExprPtr rhs; };
    struct Ternary { ExprPtr cond; ExprPtr then_e; ExprPtr else_e; };
    struct Assign { ExprPtr target; TokKind op; ExprPtr value; };
    struct Arrow { std::vector<std::string> params; ExprPtr expr_body; std::vector<StmtPtr> block_body; };

    std::variant<Lit, Var, ArrayLit, ObjLit, Member, Index, Call, Unary, Binary, Ternary, Assign, Arrow> node;
};

struct Stmt {
    struct VarDecl { std::string name; bool is_const = false; ExprPtr init; };
    struct ExprStmt { ExprPtr expr; };
    struct Block { std::vector<StmtPtr> body; };
    struct If { ExprPtr cond; StmtPtr then_s; StmtPtr else_s; };
    struct ForOf { std::string var; ExprPtr iter; StmtPtr body; };
    struct While { ExprPtr cond; StmtPtr body; };
    struct Return { ExprPtr value; };
    struct Break {};
    struct Continue {};

    std::variant<VarDecl, ExprStmt, Block, If, ForOf, While, Return, Break, Continue> node;
};

inline bool is_forbidden_ident(std::string_view id) {
    static const std::vector<std::string_view> forbidden = {
        "import", "export", "require", "process", "globalThis",
        "eval", "Function", "fetch", "XMLHttpRequest", "WebSocket",
        "__proto__", "prototype", "constructor"
    };
    if (id.starts_with("__")) return true;
    return std::ranges::find(forbidden, id) != forbidden.end();
}

class Parser {
public:
    explicit Parser(std::vector<Token> tokens) : tokens_(std::move(tokens)) {}

    std::vector<StmtPtr> parse_program() {
        std::vector<StmtPtr> out;
        while (!at(TokKind::Eof)) {
            if (eat(TokKind::Semi)) continue;
            out.push_back(parse_stmt());
        }
        return out;
    }

private:
    std::vector<Token> tokens_;
    std::size_t pos_ = 0;

    const Token& cur() const { return tokens_[pos_]; }
    const Token& peek(std::size_t ahead = 1) const {
        return tokens_[std::min(pos_ + ahead, tokens_.size() - 1)];
    }
    bool at(TokKind k) const { return cur().kind == k; }
    bool at_ident(std::string_view kw) const { return cur().kind == TokKind::Ident && cur().text == kw; }

    bool eat(TokKind k) {
        if (!at(k)) return false;
        ++pos_;
        return true;
    }

    bool eat_ident(std::string_view kw) {
        if (!at_ident(kw)) return false;
        ++pos_;
        return true;
    }

    const Token& expect(TokKind k, std::string_view msg) {
        if (!at(k)) {
            throw ReplSandboxError("syntax error near `" + cur().text + "`: expected " + std::string(msg));
        }
        return tokens_[pos_++];
    }

    void skip_ts_type_annotation() {
        // Skip optional TypeScript type annotation like `: OverlayTx`, `: SymbolSummary[]`, `: { a: string } | null`
        int angle = 0;
        int paren = 0;
        int brace = 0;
        int bracket = 0;
        while (!at(TokKind::Eof)) {
            const auto k = cur().kind;
            if (angle == 0 && paren == 0 && brace == 0 && bracket == 0) {
                if (k == TokKind::Assign || k == TokKind::Comma || k == TokKind::RParen ||
                    k == TokKind::Semi || k == TokKind::Arrow) {
                    break;
                }
            }
            if (k == TokKind::Lt) ++angle;
            else if (k == TokKind::Gt && angle > 0) --angle;
            else if (k == TokKind::LParen) ++paren;
            else if (k == TokKind::RParen && paren > 0) --paren;
            else if (k == TokKind::LBrace) ++brace;
            else if (k == TokKind::RBrace && brace > 0) --brace;
            else if (k == TokKind::LBracket) ++bracket;
            else if (k == TokKind::RBracket && bracket > 0) --bracket;
            ++pos_;
        }
    }

    StmtPtr parse_stmt() {
        if (at_ident("import") || at_ident("export")) {
            throw ReplSandboxError("forbidden syntax `import`/`export` in Keel REPL sandbox");
        }
        if (at_ident("class") || at_ident("try") || at_ident("throw") || at_ident("async")) {
            throw ReplSandboxError("forbidden syntax `" + cur().text + "` in Keel REPL sandbox");
        }
        if (at(TokKind::LBrace)) {
            ++pos_;
            std::vector<StmtPtr> body;
            while (!at(TokKind::RBrace) && !at(TokKind::Eof)) {
                if (eat(TokKind::Semi)) continue;
                body.push_back(parse_stmt());
            }
            expect(TokKind::RBrace, "`}`");
            return std::make_shared<Stmt>(Stmt{Stmt::Block{std::move(body)}});
        }
        if (at_ident("const") || at_ident("let")) {
            const bool is_const = cur().text == "const";
            ++pos_;
            const auto id = expect(TokKind::Ident, "variable name").text;
            if (is_forbidden_ident(id)) throw ReplSandboxError("forbidden identifier `" + id + "`");
            if (eat(TokKind::Colon)) skip_ts_type_annotation();
            ExprPtr init;
            if (eat(TokKind::Assign)) init = parse_expr();
            else init = std::make_shared<Expr>(Expr{Expr::Lit{KsValue::undefined()}});
            eat(TokKind::Semi);
            return std::make_shared<Stmt>(Stmt{Stmt::VarDecl{id, is_const, std::move(init)}});
        }
        if (eat_ident("if")) {
            expect(TokKind::LParen, "`(` after `if`");
            auto cond = parse_expr();
            expect(TokKind::RParen, "`)`");
            auto then_s = parse_stmt();
            StmtPtr else_s;
            if (eat_ident("else")) else_s = parse_stmt();
            return std::make_shared<Stmt>(Stmt{Stmt::If{std::move(cond), std::move(then_s), std::move(else_s)}});
        }
        if (eat_ident("for")) {
            expect(TokKind::LParen, "`(` after `for`");
            if (!(eat_ident("const") || eat_ident("let"))) {
                throw ReplSandboxError("only `for (const x of expr)` loops are supported in Keel REPL");
            }
            const auto var = expect(TokKind::Ident, "loop variable").text;
            if (is_forbidden_ident(var)) throw ReplSandboxError("forbidden identifier `" + var + "`");
            if (!eat_ident("of")) {
                throw ReplSandboxError("expected `of` in `for (const x of expr)`");
            }
            auto iter = parse_expr();
            expect(TokKind::RParen, "`)`");
            auto body = parse_stmt();
            return std::make_shared<Stmt>(Stmt{Stmt::ForOf{var, std::move(iter), std::move(body)}});
        }
        if (eat_ident("while")) {
            expect(TokKind::LParen, "`(` after `while`");
            auto cond = parse_expr();
            expect(TokKind::RParen, "`)`");
            auto body = parse_stmt();
            return std::make_shared<Stmt>(Stmt{Stmt::While{std::move(cond), std::move(body)}});
        }
        if (eat_ident("return")) {
            ExprPtr val;
            if (!at(TokKind::Semi) && !at(TokKind::RBrace) && !at(TokKind::Eof)) val = parse_expr();
            else val = std::make_shared<Expr>(Expr{Expr::Lit{KsValue::undefined()}});
            eat(TokKind::Semi);
            return std::make_shared<Stmt>(Stmt{Stmt::Return{std::move(val)}});
        }
        if (eat_ident("break")) {
            eat(TokKind::Semi);
            return std::make_shared<Stmt>(Stmt{Stmt::Break{}});
        }
        if (eat_ident("continue")) {
            eat(TokKind::Semi);
            return std::make_shared<Stmt>(Stmt{Stmt::Continue{}});
        }
        auto expr = parse_expr();
        eat(TokKind::Semi);
        return std::make_shared<Stmt>(Stmt{Stmt::ExprStmt{std::move(expr)}});
    }

    bool looks_like_arrow() const {
        if (at(TokKind::Ident) && peek().kind == TokKind::Arrow) return true;
        if (!at(TokKind::LParen)) return false;
        std::size_t idx = pos_ + 1;
        int depth = 1;
        while (idx < tokens_.size() && depth > 0) {
            if (tokens_[idx].kind == TokKind::LParen) ++depth;
            else if (tokens_[idx].kind == TokKind::RParen) --depth;
            ++idx;
        }
        if (idx >= tokens_.size()) return false;
        if (tokens_[idx].kind == TokKind::Arrow) return true;
        if (tokens_[idx].kind == TokKind::Colon) {
            while (idx < tokens_.size() && tokens_[idx].kind != TokKind::Arrow &&
                   tokens_[idx].kind != TokKind::Semi && tokens_[idx].kind != TokKind::RBrace) {
                ++idx;
            }
            return idx < tokens_.size() && tokens_[idx].kind == TokKind::Arrow;
        }
        return false;
    }

    ExprPtr parse_arrow() {
        std::vector<std::string> params;
        if (at(TokKind::Ident)) {
            params.push_back(tokens_[pos_++].text);
        } else {
            expect(TokKind::LParen, "`(`");
            while (!at(TokKind::RParen) && !at(TokKind::Eof)) {
                const auto p = expect(TokKind::Ident, "parameter name").text;
                if (is_forbidden_ident(p)) throw ReplSandboxError("forbidden parameter `" + p + "`");
                params.push_back(p);
                if (eat(TokKind::Question)) {}
                if (eat(TokKind::Colon)) skip_ts_type_annotation();
                if (!eat(TokKind::Comma)) break;
            }
            expect(TokKind::RParen, "`)`");
            if (eat(TokKind::Colon)) skip_ts_type_annotation();
        }
        expect(TokKind::Arrow, "`=>`");
        if (at(TokKind::LBrace)) {
            auto blk = parse_stmt();
            return std::make_shared<Expr>(Expr{
                Expr::Arrow{std::move(params), nullptr, std::move(std::get<Stmt::Block>(blk->node).body)}});
        }
        return std::make_shared<Expr>(Expr{Expr::Arrow{std::move(params), parse_assign(), {}}});
    }

    ExprPtr parse_expr() { return parse_assign(); }

    ExprPtr parse_assign() {
        if (looks_like_arrow()) return parse_arrow();
        auto lhs = parse_ternary();
        if (at(TokKind::Assign) || at(TokKind::PlusAssign) || at(TokKind::MinusAssign)) {
            const auto op = tokens_[pos_++].kind;
            return std::make_shared<Expr>(Expr{Expr::Assign{std::move(lhs), op, parse_assign()}});
        }
        return lhs;
    }

    ExprPtr parse_ternary() {
        auto cond = parse_nullish();
        if (eat(TokKind::Question)) {
            auto t = parse_assign();
            expect(TokKind::Colon, "`:` in ternary");
            auto f = parse_assign();
            return std::make_shared<Expr>(Expr{Expr::Ternary{std::move(cond), std::move(t), std::move(f)}});
        }
        return cond;
    }

    ExprPtr parse_nullish() {
        auto lhs = parse_or();
        while (eat(TokKind::QuestionQuestion)) {
            lhs = std::make_shared<Expr>(Expr{Expr::Binary{TokKind::QuestionQuestion, std::move(lhs), parse_or()}});
        }
        return lhs;
    }

    ExprPtr parse_or() {
        auto lhs = parse_and();
        while (eat(TokKind::OrOr)) {
            lhs = std::make_shared<Expr>(Expr{Expr::Binary{TokKind::OrOr, std::move(lhs), parse_and()}});
        }
        return lhs;
    }

    ExprPtr parse_and() {
        auto lhs = parse_eq();
        while (eat(TokKind::AndAnd)) {
            lhs = std::make_shared<Expr>(Expr{Expr::Binary{TokKind::AndAnd, std::move(lhs), parse_eq()}});
        }
        return lhs;
    }

    ExprPtr parse_eq() {
        auto lhs = parse_rel();
        while (at(TokKind::EqEq) || at(TokKind::EqEqEq) || at(TokKind::BangEq) || at(TokKind::BangEqEq)) {
            const auto op = tokens_[pos_++].kind;
            lhs = std::make_shared<Expr>(Expr{Expr::Binary{op, std::move(lhs), parse_rel()}});
        }
        return lhs;
    }

    ExprPtr parse_rel() {
        auto lhs = parse_add();
        while (at(TokKind::Lt) || at(TokKind::Le) || at(TokKind::Gt) || at(TokKind::Ge)) {
            const auto op = tokens_[pos_++].kind;
            lhs = std::make_shared<Expr>(Expr{Expr::Binary{op, std::move(lhs), parse_add()}});
        }
        return lhs;
    }

    ExprPtr parse_add() {
        auto lhs = parse_mul();
        while (at(TokKind::Plus) || at(TokKind::Minus)) {
            const auto op = tokens_[pos_++].kind;
            lhs = std::make_shared<Expr>(Expr{Expr::Binary{op, std::move(lhs), parse_mul()}});
        }
        return lhs;
    }

    ExprPtr parse_mul() {
        auto lhs = parse_unary();
        while (at(TokKind::Star) || at(TokKind::Slash) || at(TokKind::Percent)) {
            const auto op = tokens_[pos_++].kind;
            lhs = std::make_shared<Expr>(Expr{Expr::Binary{op, std::move(lhs), parse_unary()}});
        }
        return lhs;
    }

    ExprPtr parse_unary() {
        if (at(TokKind::Bang) || at(TokKind::Minus) || at(TokKind::Plus)) {
            const auto op = tokens_[pos_++].kind;
            return std::make_shared<Expr>(Expr{Expr::Unary{op, parse_unary()}});
        }
        return parse_postfix();
    }

    ExprPtr parse_postfix() {
        auto expr = parse_primary();
        for (;;) {
            if (eat(TokKind::Dot)) {
                const auto prop = expect(TokKind::Ident, "property name").text;
                if (prop.starts_with("_") || is_forbidden_ident(prop)) {
                    throw ReplSandboxError("private or forbidden property `" + prop + "` in Keel REPL sandbox");
                }
                expr = std::make_shared<Expr>(Expr{Expr::Member{std::move(expr), prop}});
            } else if (eat(TokKind::LBracket)) {
                auto idx = parse_expr();
                expect(TokKind::RBracket, "`]`");
                expr = std::make_shared<Expr>(Expr{Expr::Index{std::move(expr), std::move(idx)}});
            } else if (eat(TokKind::LParen)) {
                std::vector<ExprPtr> args;
                while (!at(TokKind::RParen) && !at(TokKind::Eof)) {
                    args.push_back(parse_expr());
                    if (!eat(TokKind::Comma)) break;
                }
                expect(TokKind::RParen, "`)`");
                expr = std::make_shared<Expr>(Expr{Expr::Call{std::move(expr), std::move(args)}});
            } else {
                break;
            }
        }
        return expr;
    }

    ExprPtr parse_primary() {
        if (at(TokKind::Number)) {
            const double v = tokens_[pos_++].num;
            return std::make_shared<Expr>(Expr{Expr::Lit{KsValue::number(v)}});
        }
        if (at(TokKind::String)) {
            const auto s = tokens_[pos_++].text;
            return std::make_shared<Expr>(Expr{Expr::Lit{KsValue::string(s)}});
        }
        if (eat_ident("true")) return std::make_shared<Expr>(Expr{Expr::Lit{KsValue::boolean(true)}});
        if (eat_ident("false")) return std::make_shared<Expr>(Expr{Expr::Lit{KsValue::boolean(false)}});
        if (eat_ident("null")) return std::make_shared<Expr>(Expr{Expr::Lit{KsValue::null()}});
        if (eat_ident("undefined")) return std::make_shared<Expr>(Expr{Expr::Lit{KsValue::undefined()}});
        if (eat(TokKind::LBracket)) {
            std::vector<ExprPtr> items;
            while (!at(TokKind::RBracket) && !at(TokKind::Eof)) {
                items.push_back(parse_expr());
                if (!eat(TokKind::Comma)) break;
            }
            expect(TokKind::RBracket, "`]`");
            return std::make_shared<Expr>(Expr{Expr::ArrayLit{std::move(items)}});
        }
        if (eat(TokKind::LBrace)) {
            std::vector<std::pair<std::string, ExprPtr>> entries;
            while (!at(TokKind::RBrace) && !at(TokKind::Eof)) {
                std::string key;
                if (at(TokKind::String)) key = tokens_[pos_++].text;
                else key = expect(TokKind::Ident, "object key").text;
                ExprPtr val;
                if (eat(TokKind::Colon)) {
                    val = parse_expr();
                } else {
                    if (is_forbidden_ident(key)) throw ReplSandboxError("forbidden identifier `" + key + "`");
                    val = std::make_shared<Expr>(Expr{Expr::Var{key}});
                }
                entries.emplace_back(std::move(key), std::move(val));
                if (!eat(TokKind::Comma)) break;
            }
            expect(TokKind::RBrace, "`}`");
            return std::make_shared<Expr>(Expr{Expr::ObjLit{std::move(entries)}});
        }
        if (eat(TokKind::LParen)) {
            auto inner = parse_expr();
            expect(TokKind::RParen, "`)`");
            return inner;
        }
        if (at(TokKind::Ident)) {
            const auto id = tokens_[pos_++].text;
            if (is_forbidden_ident(id)) {
                throw ReplSandboxError("forbidden identifier `" + id + "` in Keel REPL sandbox");
            }
            return std::make_shared<Expr>(Expr{Expr::Var{id}});
        }
        throw ReplSandboxError("unexpected token `" + cur().text + "` in REPL expression");
    }
};

struct Scope : std::enable_shared_from_this<Scope> {
    std::shared_ptr<Scope> parent;
    std::map<std::string, KsValue, std::less<>> vars;
    std::map<std::string, bool, std::less<>> consts;

    explicit Scope(std::shared_ptr<Scope> p = nullptr) : parent(std::move(p)) {}

    bool find_get(std::string_view name, KsValue& out) const {
        if (const auto it = vars.find(name); it != vars.end()) {
            out = it->second;
            return true;
        }
        if (parent) return parent->find_get(name, out);
        return false;
    }

    bool assign_existing(std::string_view name, KsValue val) {
        if (const auto it = vars.find(name); it != vars.end()) {
            if (const auto cit = consts.find(name); cit != consts.end() && cit->second) {
                throw ReplSandboxError("cannot reassign `const` binding `" + std::string(name) + "`");
            }
            it->second = std::move(val);
            return true;
        }
        if (parent) return parent->assign_existing(name, std::move(val));
        return false;
    }
};

}  // namespace ks_detail

struct KsClosure {
    std::vector<std::string> params;
    ks_detail::ExprPtr expr_body;
    std::vector<ks_detail::StmtPtr> block_body;
    std::shared_ptr<ks_detail::Scope> captured;
};

class KeelScriptSession {
public:
    explicit KeelScriptSession(std::shared_ptr<KsHostObject> root_k,
                               int64_t default_fuel = 20000,
                               std::size_t default_max_chars = 4000)
        : root_k_(std::move(root_k)),
          global_scope_(std::make_shared<ks_detail::Scope>()),
          default_fuel_(default_fuel),
          default_max_chars_(default_max_chars) {
        global_scope_->vars["k"] = KsValue::host(root_k_);
        global_scope_->consts["k"] = true;
    }

    std::vector<std::string> user_variable_names() const {
        std::vector<std::string> names;
        for (const auto& [name, _] : global_scope_->vars) {
            if (name != "k") names.push_back(name);
        }
        return names;
    }

    void clear_variable(std::string_view name = {}) {
        if (!name.empty()) {
            if (name != "k") {
                global_scope_->vars.erase(std::string(name));
                global_scope_->consts.erase(std::string(name));
            }
            return;
        }
        global_scope_->vars.clear();
        global_scope_->consts.clear();
        global_scope_->vars["k"] = KsValue::host(root_k_);
        global_scope_->consts["k"] = true;
    }

    std::string eval_cell(std::string_view code,
                          std::optional<int64_t> fuel_override = std::nullopt,
                          std::optional<std::size_t> max_chars_override = std::nullopt) {
        fuel_left_ = fuel_override.value_or(default_fuel_);
        const std::size_t max_chars = max_chars_override.value_or(default_max_chars_);
        auto tokens = ks_detail::tokenize(code);
        ks_detail::Parser parser(std::move(tokens));
        auto stmts = parser.parse_program();

        const auto saved_vars = global_scope_->vars;
        const auto saved_consts = global_scope_->consts;
        KsValue last = KsValue::string("OK");
        try {
            for (const auto& st : stmts) {
                auto flow = exec_stmt(*st, global_scope_);
                if (flow.kind == Flow::Kind::Return) {
                    last = std::move(flow.val);
                    break;
                }
                if (flow.kind == Flow::Kind::Value) {
                    last = std::move(flow.val);
                }
            }
        } catch (...) {
            global_scope_->vars = saved_vars;
            global_scope_->consts = saved_consts;
            throw;
        }
        return render_bounded(last, max_chars);
    }

private:
    struct Flow {
        enum class Kind { None, Value, Return, Break, Continue } kind = Kind::None;
        KsValue val = KsValue::undefined();
    };

    std::shared_ptr<KsHostObject> root_k_;
    std::shared_ptr<ks_detail::Scope> global_scope_;
    int64_t default_fuel_;
    std::size_t default_max_chars_;
    int64_t fuel_left_ = 0;

    void burn_fuel(int64_t amount = 1) {
        fuel_left_ -= amount;
        if (fuel_left_ < 0) {
            throw ReplSandboxError("REPL cell execution exceeded deterministic fuel budget");
        }
    }

    KsValue invoke_closure(const KsClosure& fn, const std::vector<KsValue>& args) {
        burn_fuel(2);
        auto call_scope = std::make_shared<ks_detail::Scope>(fn.captured);
        for (std::size_t i = 0; i < fn.params.size(); ++i) {
            call_scope->vars[fn.params[i]] = i < args.size() ? args[i] : KsValue::undefined();
        }
        if (fn.expr_body) return eval_expr(*fn.expr_body, call_scope);
        for (const auto& s : fn.block_body) {
            auto flow = exec_stmt(*s, call_scope);
            if (flow.kind == Flow::Kind::Return) return flow.val;
        }
        return KsValue::undefined();
    }

    Flow exec_stmt(const ks_detail::Stmt& stmt, const std::shared_ptr<ks_detail::Scope>& scope) {
        burn_fuel();
        using namespace ks_detail;
        if (const auto* vd = std::get_if<Stmt::VarDecl>(&stmt.node)) {
            if (scope == global_scope_ && vd->name == "k") {
                throw ReplSandboxError("cannot shadow root `k` facade");
            }
            scope->vars[vd->name] = eval_expr(*vd->init, scope);
            scope->consts[vd->name] = vd->is_const;
            return {Flow::Kind::None, KsValue::undefined()};
        }
        if (const auto* es = std::get_if<Stmt::ExprStmt>(&stmt.node)) {
            return {Flow::Kind::Value, eval_expr(*es->expr, scope)};
        }
        if (const auto* blk = std::get_if<Stmt::Block>(&stmt.node)) {
            auto child = std::make_shared<Scope>(scope);
            Flow last_flow;
            for (const auto& inner : blk->body) {
                auto f = exec_stmt(*inner, child);
                if (f.kind == Flow::Kind::Return || f.kind == Flow::Kind::Break ||
                    f.kind == Flow::Kind::Continue) {
                    return f;
                }
                last_flow = std::move(f);
            }
            return last_flow;
        }
        if (const auto* ifs = std::get_if<Stmt::If>(&stmt.node)) {
            if (eval_expr(*ifs->cond, scope).truthy()) return exec_stmt(*ifs->then_s, scope);
            if (ifs->else_s) return exec_stmt(*ifs->else_s, scope);
            return {};
        }
        if (const auto* fo = std::get_if<Stmt::ForOf>(&stmt.node)) {
            const auto seq = eval_expr(*fo->iter, scope);
            if (!seq.is_array()) {
                throw ReplSandboxError("`for..of` target must evaluate to an array");
            }
            for (const auto& item : seq.as_array()) {
                burn_fuel();
                auto loop_scope = std::make_shared<Scope>(scope);
                loop_scope->vars[fo->var] = item;
                loop_scope->consts[fo->var] = true;
                auto f = exec_stmt(*fo->body, loop_scope);
                if (f.kind == Flow::Kind::Return) return f;
                if (f.kind == Flow::Kind::Break) break;
            }
            return {};
        }
        if (const auto* wh = std::get_if<Stmt::While>(&stmt.node)) {
            while (eval_expr(*wh->cond, scope).truthy()) {
                burn_fuel();
                auto f = exec_stmt(*wh->body, scope);
                if (f.kind == Flow::Kind::Return) return f;
                if (f.kind == Flow::Kind::Break) break;
            }
            return {};
        }
        if (const auto* ret = std::get_if<Stmt::Return>(&stmt.node)) {
            return {Flow::Kind::Return, eval_expr(*ret->value, scope)};
        }
        if (std::holds_alternative<Stmt::Break>(stmt.node)) return {Flow::Kind::Break, {}};
        return {Flow::Kind::Continue, {}};
    }

    KsValue eval_expr(const ks_detail::Expr& expr, const std::shared_ptr<ks_detail::Scope>& scope) {
        burn_fuel();
        using namespace ks_detail;
        if (const auto* lit = std::get_if<Expr::Lit>(&expr.node)) return lit->val;
        if (const auto* v = std::get_if<Expr::Var>(&expr.node)) {
            KsValue found;
            if (scope->find_get(v->name, found)) return found;
            if (v->name == "JSON" || v->name == "Object" || v->name == "Math" || v->name == "Array") {
                return KsValue::string("__builtin_ns__:" + v->name);
            }
            throw ReplSandboxError("undefined identifier `" + v->name + "`");
        }
        if (const auto* arr = std::get_if<Expr::ArrayLit>(&expr.node)) {
            KsArray out;
            out.reserve(arr->items.size());
            for (const auto& it : arr->items) out.push_back(eval_expr(*it, scope));
            return KsValue::array(std::move(out));
        }
        if (const auto* obj = std::get_if<Expr::ObjLit>(&expr.node)) {
            KsObject out;
            for (const auto& [k, val_e] : obj->entries) out[k] = eval_expr(*val_e, scope);
            return KsValue::object(std::move(out));
        }
        if (const auto* arw = std::get_if<Expr::Arrow>(&expr.node)) {
            auto cl = std::make_shared<KsClosure>(
                KsClosure{arw->params, arw->expr_body, arw->block_body, scope});
            return KsValue{std::move(cl)};
        }
        if (const auto* asg = std::get_if<Expr::Assign>(&expr.node)) {
            auto rhs = eval_expr(*asg->value, scope);
            if (const auto* target_var = std::get_if<Expr::Var>(&asg->target->node)) {
                if (asg->op != TokKind::Assign) {
                    KsValue cur;
                    if (!scope->find_get(target_var->name, cur))
                        throw ReplSandboxError("undefined identifier `" + target_var->name + "`");
                    rhs = eval_binary_val(
                        asg->op == TokKind::PlusAssign ? TokKind::Plus : TokKind::Minus, cur, rhs);
                }
                if (!scope->assign_existing(target_var->name, rhs)) {
                    scope->vars[target_var->name] = rhs;
                }
                return rhs;
            }
            if (const auto* mem = std::get_if<Expr::Member>(&asg->target->node)) {
                auto recv = eval_expr(*mem->obj, scope);
                if (auto* o = std::get_if<std::shared_ptr<KsObject>>(&recv.data)) {
                    (**o)[mem->prop] = rhs;
                    return rhs;
                }
            }
            throw ReplSandboxError("invalid assignment target in REPL cell");
        }
        if (const auto* un = std::get_if<Expr::Unary>(&expr.node)) {
            auto val = eval_expr(*un->rhs, scope);
            if (un->op == TokKind::Bang) return KsValue::boolean(!val.truthy());
            if (un->op == TokKind::Minus) return KsValue::number(-val.as_number());
            return KsValue::number(val.as_number());
        }
        if (const auto* bin = std::get_if<Expr::Binary>(&expr.node)) {
            if (bin->op == TokKind::AndAnd) {
                auto l = eval_expr(*bin->lhs, scope);
                return l.truthy() ? eval_expr(*bin->rhs, scope) : l;
            }
            if (bin->op == TokKind::OrOr) {
                auto l = eval_expr(*bin->lhs, scope);
                return l.truthy() ? l : eval_expr(*bin->rhs, scope);
            }
            if (bin->op == TokKind::QuestionQuestion) {
                auto l = eval_expr(*bin->lhs, scope);
                return (l.is_undefined() || l.is_null()) ? eval_expr(*bin->rhs, scope) : l;
            }
            return eval_binary_val(bin->op, eval_expr(*bin->lhs, scope), eval_expr(*bin->rhs, scope));
        }
        if (const auto* ter = std::get_if<Expr::Ternary>(&expr.node)) {
            return eval_expr(*ter->cond, scope).truthy() ? eval_expr(*ter->then_e, scope)
                                                         : eval_expr(*ter->else_e, scope);
        }
        if (const auto* mem = std::get_if<Expr::Member>(&expr.node)) {
            auto obj = eval_expr(*mem->obj, scope);
            if (obj.is_array() && mem->prop == "length") {
                return KsValue::integer(static_cast<int64_t>(obj.as_array().size()));
            }
            if (obj.is_string() && mem->prop == "length") {
                return KsValue::integer(static_cast<int64_t>(std::get<std::string>(obj.data).size()));
            }
            if (obj.is_object()) return obj.prop(mem->prop);
            if (const auto* h = std::get_if<std::shared_ptr<KsHostObject>>(&obj.data)) {
                return (*h)->get_property(mem->prop);
            }
            return KsValue::undefined();
        }
        if (const auto* idx = std::get_if<Expr::Index>(&expr.node)) {
            auto obj = eval_expr(*idx->obj, scope);
            auto key = eval_expr(*idx->idx, scope);
            if (obj.is_array()) {
                const auto& a = obj.as_array();
                const auto i = key.as_int(-1);
                if (i >= 0 && static_cast<std::size_t>(i) < a.size()) return a[static_cast<std::size_t>(i)];
                return KsValue::undefined();
            }
            if (obj.is_object()) return obj.prop(key.as_string());
            return KsValue::undefined();
        }
        if (const auto* call = std::get_if<Expr::Call>(&expr.node)) {
            std::vector<KsValue> args;
            args.reserve(call->args.size());
            for (const auto& a : call->args) args.push_back(eval_expr(*a, scope));

            if (const auto* mem = std::get_if<Expr::Member>(&call->callee->node)) {
                auto recv = eval_expr(*mem->obj, scope);
                if (const auto* h = std::get_if<std::shared_ptr<KsHostObject>>(&recv.data)) {
                    return (*h)->invoke_method(mem->prop, args);
                }
                if (recv.is_string() && std::get<std::string>(recv.data).starts_with("__builtin_ns__:")) {
                    return invoke_builtin_ns(std::get<std::string>(recv.data).substr(15), mem->prop, args);
                }
                if (recv.is_array()) return invoke_array_method(recv, mem->prop, args);
                if (recv.is_string()) return invoke_string_method(std::get<std::string>(recv.data), mem->prop, args);
            }
            auto fn_val = eval_expr(*call->callee, scope);
            if (const auto* cl = std::get_if<std::shared_ptr<KsClosure>>(&fn_val.data)) {
                return invoke_closure(**cl, args);
            }
            throw ReplSandboxError("attempted to call a non-callable value in REPL cell");
        }
        return KsValue::undefined();
    }

    static KsValue eval_binary_val(ks_detail::TokKind op, const KsValue& l, const KsValue& r) {
        using ks_detail::TokKind;
        switch (op) {
            case TokKind::Plus:
                if (l.is_string() || r.is_string()) return KsValue::string(l.as_string() + r.as_string());
                return KsValue::number(l.as_number() + r.as_number());
            case TokKind::Minus: return KsValue::number(l.as_number() - r.as_number());
            case TokKind::Star: return KsValue::number(l.as_number() * r.as_number());
            case TokKind::Slash: return KsValue::number(r.as_number() == 0.0 ? 0.0 : l.as_number() / r.as_number());
            case TokKind::Percent: return KsValue::integer(r.as_int() == 0 ? 0 : l.as_int() % r.as_int());
            case TokKind::EqEq:
            case TokKind::EqEqEq: return KsValue::boolean(l.equals(r));
            case TokKind::BangEq:
            case TokKind::BangEqEq: return KsValue::boolean(!l.equals(r));
            case TokKind::Lt: return KsValue::boolean(l.as_number() < r.as_number());
            case TokKind::Le: return KsValue::boolean(l.as_number() <= r.as_number());
            case TokKind::Gt: return KsValue::boolean(l.as_number() > r.as_number());
            case TokKind::Ge: return KsValue::boolean(l.as_number() >= r.as_number());
            default: return KsValue::undefined();
        }
    }

    KsValue invoke_builtin_ns(std::string_view ns, std::string_view method, const std::vector<KsValue>& args) {
        if (ns == "JSON") {
            if (method == "stringify") return KsValue::string(args.empty() ? "null" : args[0].to_json());
            if (method == "parse" && !args.empty()) {
                return KsValue::from_sema_json(sema::JsonReader(args[0].as_string()).read());
            }
        }
        if (ns == "Object" && !args.empty() && args[0].is_object()) {
            const auto& obj = args[0].as_object();
            KsArray out;
            for (const auto& [k, v] : obj) {
                if (method == "keys") out.push_back(KsValue::string(k));
                else if (method == "values") out.push_back(v);
                else if (method == "entries") out.push_back(KsValue::array({KsValue::string(k), v}));
            }
            return KsValue::array(std::move(out));
        }
        if (ns == "Array") {
            if (method == "isArray") return KsValue::boolean(!args.empty() && args[0].is_array());
            if (method == "from" && !args.empty()) {
                if (args[0].is_array()) return KsValue::array(args[0].as_array());
                if (args[0].is_string()) {
                    KsArray chars;
                    for (const char ch : args[0].as_string()) chars.push_back(KsValue::string(std::string(1, ch)));
                    return KsValue::array(std::move(chars));
                }
            }
        }
        if (ns == "Math" && !args.empty()) {
            if (method == "min" && args.size() >= 2)
                return KsValue::number(std::min(args[0].as_number(), args[1].as_number()));
            if (method == "max" && args.size() >= 2)
                return KsValue::number(std::max(args[0].as_number(), args[1].as_number()));
            if (method == "floor") return KsValue::number(std::floor(args[0].as_number()));
            if (method == "ceil") return KsValue::number(std::ceil(args[0].as_number()));
        }
        throw ReplSandboxError("unsupported builtin `" + std::string(ns) + "." + std::string(method) + "`");
    }

    KsValue invoke_array_method(KsValue& recv, std::string_view method, const std::vector<KsValue>& args) {
        auto& arr = *std::get<std::shared_ptr<KsArray>>(recv.data);
        if (method == "push") {
            for (const auto& a : args) arr.push_back(a);
            return KsValue::integer(static_cast<int64_t>(arr.size()));
        }
        if (method == "includes" && !args.empty()) {
            for (const auto& item : arr)
                if (item.equals(args[0])) return KsValue::boolean(true);
            return KsValue::boolean(false);
        }
        if (method == "join") {
            const std::string sep = args.empty() ? "," : args[0].as_string();
            std::string out;
            for (std::size_t i = 0; i < arr.size(); ++i) {
                if (i > 0) out += sep;
                out += arr[i].as_string();
            }
            return KsValue::string(std::move(out));
        }
        if (method == "slice") {
            const int64_t n = static_cast<int64_t>(arr.size());
            int64_t start = args.empty() ? 0 : args[0].as_int(0);
            int64_t end = args.size() < 2 ? n : args[1].as_int(n);
            if (start < 0) start = std::max<int64_t>(0, n + start);
            if (end < 0) end = std::max<int64_t>(0, n + end);
            start = std::clamp<int64_t>(start, 0, n);
            end = std::clamp<int64_t>(end, start, n);
            return KsValue::array(KsArray(arr.begin() + start, arr.begin() + end));
        }
        if (!args.empty() && args[0].is_closure()) {
            const auto& cl = *std::get<std::shared_ptr<KsClosure>>(args[0].data);
            if (method == "filter") {
                KsArray out;
                for (std::size_t i = 0; i < arr.size(); ++i) {
                    if (invoke_closure(cl, {arr[i], KsValue::integer(static_cast<int64_t>(i))}).truthy())
                        out.push_back(arr[i]);
                }
                return KsValue::array(std::move(out));
            }
            if (method == "map") {
                KsArray out;
                out.reserve(arr.size());
                for (std::size_t i = 0; i < arr.size(); ++i) {
                    out.push_back(invoke_closure(cl, {arr[i], KsValue::integer(static_cast<int64_t>(i))}));
                }
                return KsValue::array(std::move(out));
            }
            if (method == "flatMap") {
                KsArray out;
                for (std::size_t i = 0; i < arr.size(); ++i) {
                    auto mapped = invoke_closure(cl, {arr[i], KsValue::integer(static_cast<int64_t>(i))});
                    if (mapped.is_array()) {
                        for (const auto& sub : mapped.as_array()) out.push_back(sub);
                    } else {
                        out.push_back(std::move(mapped));
                    }
                }
                return KsValue::array(std::move(out));
            }
            if (method == "find") {
                for (std::size_t i = 0; i < arr.size(); ++i) {
                    if (invoke_closure(cl, {arr[i], KsValue::integer(static_cast<int64_t>(i))}).truthy())
                        return arr[i];
                }
                return KsValue::undefined();
            }
            if (method == "some") {
                for (std::size_t i = 0; i < arr.size(); ++i) {
                    if (invoke_closure(cl, {arr[i], KsValue::integer(static_cast<int64_t>(i))}).truthy())
                        return KsValue::boolean(true);
                }
                return KsValue::boolean(false);
            }
            if (method == "every") {
                for (std::size_t i = 0; i < arr.size(); ++i) {
                    if (!invoke_closure(cl, {arr[i], KsValue::integer(static_cast<int64_t>(i))}).truthy())
                        return KsValue::boolean(false);
                }
                return KsValue::boolean(true);
            }
            if (method == "forEach") {
                for (std::size_t i = 0; i < arr.size(); ++i) {
                    (void)invoke_closure(cl, {arr[i], KsValue::integer(static_cast<int64_t>(i))});
                }
                return KsValue::undefined();
            }
        }
        throw ReplSandboxError("unsupported array method `" + std::string(method) + "`");
    }

    static KsValue invoke_string_method(const std::string& s, std::string_view method,
                                        const std::vector<KsValue>& args) {
        if (method == "includes" && !args.empty())
            return KsValue::boolean(s.find(args[0].as_string()) != std::string::npos);
        if (method == "startsWith" && !args.empty())
            return KsValue::boolean(s.starts_with(args[0].as_string()));
        if (method == "endsWith" && !args.empty())
            return KsValue::boolean(s.ends_with(args[0].as_string()));
        if (method == "trim") {
            const auto first = s.find_first_not_of(" \t\r\n");
            if (first == std::string::npos) return KsValue::string("");
            const auto last = s.find_last_not_of(" \t\r\n");
            return KsValue::string(s.substr(first, last - first + 1));
        }
        if (method == "slice") {
            const int64_t n = static_cast<int64_t>(s.size());
            int64_t start = args.empty() ? 0 : args[0].as_int(0);
            int64_t end = args.size() < 2 ? n : args[1].as_int(n);
            if (start < 0) start = std::max<int64_t>(0, n + start);
            if (end < 0) end = std::max<int64_t>(0, n + end);
            start = std::clamp<int64_t>(start, 0, n);
            end = std::clamp<int64_t>(end, start, n);
            return KsValue::string(s.substr(static_cast<std::size_t>(start),
                                           static_cast<std::size_t>(end - start)));
        }
        if ((method == "replace" || method == "replaceAll") && args.size() >= 2) {
            const auto needle = args[0].as_string();
            const auto repl = args[1].as_string();
            if (needle.empty()) return KsValue::string(s);
            std::string out = s;
            std::size_t pos = out.find(needle);
            while (pos != std::string::npos) {
                out.replace(pos, needle.size(), repl);
                if (method == "replace") break;
                pos = out.find(needle, pos + repl.size());
            }
            return KsValue::string(std::move(out));
        }
        if (method == "split") {
            const auto sep = args.empty() ? std::string("\n") : args[0].as_string();
            KsArray parts;
            if (sep.empty()) {
                for (char c : s) parts.push_back(KsValue::string(std::string(1, c)));
                return KsValue::array(std::move(parts));
            }
            std::size_t cur = 0;
            for (;;) {
                const auto next = s.find(sep, cur);
                if (next == std::string::npos) {
                    parts.push_back(KsValue::string(s.substr(cur)));
                    break;
                }
                parts.push_back(KsValue::string(s.substr(cur, next - cur)));
                cur = next + sep.size();
            }
            return KsValue::array(std::move(parts));
        }
        throw ReplSandboxError("unsupported string method `" + std::string(method) + "`");
    }

    static std::string render_bounded(const KsValue& val, std::size_t max_chars) {
        std::string rendered = val.is_string() ? std::get<std::string>(val.data) : val.to_json();
        if (rendered.size() <= max_chars) return rendered;
        if (val.is_array()) {
            const auto& arr = val.as_array();
            KsArray sample;
            for (std::size_t i = 0; i < std::min<std::size_t>(3, arr.size()); ++i)
                sample.push_back(arr[i]);
            KsObject summary;
            summary["truncated"] = KsValue::boolean(true);
            summary["totalItems"] = KsValue::integer(static_cast<int64_t>(arr.size()));
            summary["hint"] = KsValue::string(
                "Result exceeded max_chars; filter or project fields inside the REPL cell.");
            summary["sample"] = KsValue::array(std::move(sample));
            return KsValue::object(std::move(summary)).to_json();
        }
        const std::size_t keep = max_chars > 36 ? max_chars - 36 : max_chars;
        return rendered.substr(0, keep) + "...[truncated; refine query]";
    }
};

}  // namespace keel::driver::repl
