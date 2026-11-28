#include "keel/common/token_kind.hpp"

#include <unordered_map>

namespace keel {

TokenKind lookup_keyword(std::string_view ident) noexcept {
    static const std::unordered_map<std::string_view, TokenKind> kKeywords = {
        {"package", TokenKind::KwPackage},
        {"import", TokenKind::KwImport},
        {"pub", TokenKind::KwPub},
        {"struct", TokenKind::KwStruct},
        {"enum", TokenKind::KwEnum},
        {"trait", TokenKind::KwTrait},
        {"impl", TokenKind::KwImpl},
        {"fn", TokenKind::KwFn},
        {"type", TokenKind::KwType},
        {"comptime", TokenKind::KwComptime},
        {"let", TokenKind::KwLet},
        {"const", TokenKind::KwConst},
        {"ref", TokenKind::KwRef},
        // The parser recognizes `frozen` only in a reference type prefix.
        {"mut", TokenKind::KwMut},
        {"move", TokenKind::KwMove},
        {"new", TokenKind::KwNew},
        {"return", TokenKind::KwReturn},
        {"if", TokenKind::KwIf},
        {"else", TokenKind::KwElse},
        {"match", TokenKind::KwMatch},
        {"select", TokenKind::KwSelect},
        {"for", TokenKind::KwFor},
        {"in", TokenKind::KwIn},
        {"while", TokenKind::KwWhile},
        {"break", TokenKind::KwBreak},
        {"continue", TokenKind::KwContinue},
        {"defer", TokenKind::KwDefer},
        {"errdefer", TokenKind::KwErrdefer},
        {"using", TokenKind::KwUsing},
        {"with", TokenKind::KwWith},
        {"try", TokenKind::KwTry},
        {"catch", TokenKind::KwCatch},
        {"orelse", TokenKind::KwOrelse},
        {"context", TokenKind::KwContext},
        {"true", TokenKind::KwTrue},
        {"false", TokenKind::KwFalse},
        {"void", TokenKind::KwVoid},
        {"dyn", TokenKind::KwDyn},
        {"own", TokenKind::KwOwn},
        {"as", TokenKind::KwAs},
        {"test", TokenKind::KwTest},
        {"extern", TokenKind::KwExtern},
        {"unsafe", TokenKind::KwUnsafe},
        {"fuzz", TokenKind::KwFuzz},
        {"bench", TokenKind::KwBench},
    };
    if (ident == "_") return TokenKind::Underscore;
    if (auto it = kKeywords.find(ident); it != kKeywords.end()) {
        return it->second;
    }
    return TokenKind::Ident;
}

}  // namespace keel
