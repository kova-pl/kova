#pragma once

#include <cstdint>
#include <string_view>

namespace keel {

enum class TokenKind : uint16_t {
    Eof = 0,
    Invalid,
    Newline,   // Raw newline (consumed by ASI pass)
    Semi,      // Explicit ';' or ASI-synthesized terminator
    DocComment,

    Ident,
    IntLit,
    FloatLit,
    StringLit,
    CharLit,
    TemplateStart, TemplatePart, TemplateHole, TemplateSpec, TemplateClose, TemplateEnd,

    // 37 Reserved Keywords (keel_v0.1_grammar.md)
    KwPackage,
    KwImport,
    KwLazy,
    KwPub,
    KwStruct,
    KwEnum,
    KwTrait,
    KwImpl,
    KwFn,
    KwType,
    KwComptime,
    KwLet,
    KwConst,
    KwRef,
    KwMut,
    KwMove,
    KwNew,
    KwReturn,
    KwIf,
    KwElse,
    KwMatch,
    KwSelect,
    KwFor,
    KwIn,
    KwWhile,
    KwBreak,
    KwContinue,
    KwDefer,
    KwErrdefer,
    KwUsing,
    KwWith,
    KwTry,
    KwCatch,
    KwOrelse,
    KwContext,
    KwTrue,
    KwFalse,
    KwVoid,
    KwDyn,
    KwOwn,
    KwAs,
    KwTest,
    KwExtern,
    KwUnsafe,
    KwFuzz,
    KwBench,

    // Delimiters & Punctuation
    LParen,     // (
    RParen,     // )
    LBracket,   // [
    RBracket,   // ]
    LBrace,     // {
    RBrace,     // }
    Comma,      // ,
    Colon,      // :
    ColonColon, // ::
    Dot,        // .
    DotDot,     // ..
    DotDotEq,   // ..=
    Arrow,      // ->
    FatArrow,   // =>
    At,         // @
    Underscore, // _

    // Operators
    Plus,       // +
    PlusPlus,   // ++
    Minus,      // -
    Star,       // *
    Slash,      // /
    Percent,    // %
    Bang,       // !
    Tilde,      // ~
    Amp,        // &
    AmpAmp,     // &&
    Pipe,       // |
    PipePipe,   // ||
    Caret,      // ^
    Lt,         // <
    Le,         // <=
    Shl,        // <<
    Gt,         // >
    Ge,         // >=
    Shr,        // >>
    Eq,         // =
    EqEq,       // ==
    BangEq,     // !=
    PlusEq,     // +=
    MinusEq,    // -=
    StarEq,     // *=
    SlashEq,    // /=
    PercentEq,  // %=
    AmpEq,      // &=
    PipeEq,     // |=
    CaretEq,    // ^=
    ShlEq,      // <<=
    ShrEq,      // >>=
};

[[nodiscard]] TokenKind lookup_keyword(std::string_view ident) noexcept;

}  // namespace keel
