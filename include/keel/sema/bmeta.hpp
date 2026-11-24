#pragma once

#include "keel/frontend/ast.hpp"
#include "keel/sema/checker.hpp"

#include <cstdint>
#include <string>

namespace keel::sema {

struct BmetaSummary {
    std::string package_name;
    uint64_t semantic_fingerprint = 0;
    std::string canonical_json;
};

// Emits a deterministic public semantic summary (.bmeta) excluding comments,
// source locations, and private function bodies for Early Cutoff caching.
class BmetaEmitter {
public:
    [[nodiscard]] static BmetaSummary emit(const FileAst& file,
                                           const AstContext& ast,
                                           const SemaResult& sema);
};

}  // namespace keel::sema
