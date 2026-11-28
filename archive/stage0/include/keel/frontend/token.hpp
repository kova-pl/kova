#pragma once

#include "keel/common/source.hpp"
#include "keel/common/token_kind.hpp"

#include <cstdint>
#include <string_view>

namespace keel {

struct Token {
    TokenKind kind = TokenKind::Eof;
    uint16_t flags = 0;  // bit 0: synthetic ASI semi; bit 1: preceded by newline
    uint32_t offset = 0;
    uint32_t length = 0;

    static constexpr uint16_t kFlagSyntheticSemi = 1u << 0;
    static constexpr uint16_t kFlagAfterNewline = 1u << 1;

    [[nodiscard]] constexpr Span span() const noexcept { return Span{offset, length}; }
    [[nodiscard]] constexpr bool is_synthetic_semi() const noexcept {
        return (flags & kFlagSyntheticSemi) != 0;
    }
    [[nodiscard]] constexpr bool after_newline() const noexcept {
        return (flags & kFlagAfterNewline) != 0;
    }
};

static_assert(sizeof(Token) == 12, "Keep Token compact (12 bytes)");

[[nodiscard]] std::string_view token_kind_name(TokenKind kind) noexcept;

}  // namespace keel
