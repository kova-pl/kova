#pragma once

#include "keel/frontend/ast.hpp"
#include "keel/sema/checker.hpp"

#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

namespace keel::sema {

struct BmetaFnContract {
    std::string name;
    bool is_pure = false;
    bool is_no_alloc = false;
    bool is_may_suspend = false;
    std::vector<std::string> param_types;
    std::string ret_type = "void";
};

struct BmetaSummary {
    std::string package_name;
    uint64_t semantic_fingerprint = 0;
    std::string semantic_hash_hex;  // 256-bit deterministic hex digest
    std::vector<BmetaFnContract> pub_fns;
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

// Parses a previously emitted .bmeta summary for cross-package contract loading.
class BmetaReader {
public:
    [[nodiscard]] static bool parse(std::string_view json,
                                    BmetaSummary& out,
                                    std::string& err);
};

}  // namespace keel::sema
