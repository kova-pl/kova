#pragma once

#include "keel/common/source.hpp"
#include "keel/common/diag.hpp"

#include <optional>
#include <string>

namespace keel {

// Canonical Keel source formatter (`keel fmt`) for the v0.1 and v0.2 syntax
// surfaces. Formatting is token based so it does not depend on the Stage-0
// v0.1 parser accepting newer grammar, while still validating lexical
// structure, delimiter balance and ASI boundaries on the way out.
class Formatter {
public:
    [[nodiscard]] static std::optional<std::string> format(const SourceFile& src, DiagEngine& diagnostics);
    // Migrate source produced by generators that still use implicit arrows.
    [[nodiscard]] static std::string insert_return_arrows(const SourceFile& src);
};

}  // namespace keel
