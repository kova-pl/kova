#pragma once

#include "keel/common/source.hpp"
#include "keel/common/diag.hpp"

#include <optional>
#include <string>

namespace keel {

// Canonical Keel v0.1 source formatter (`keel fmt`), aligned with ASI rules.
class Formatter {
public:
    [[nodiscard]] static std::optional<std::string> format(const SourceFile& src, DiagEngine& diagnostics);
    // Migrate source produced by generators that still use implicit arrows.
    [[nodiscard]] static std::string insert_return_arrows(const SourceFile& src);
};

}  // namespace keel
