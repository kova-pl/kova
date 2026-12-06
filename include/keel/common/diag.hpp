#pragma once

#include "keel/common/source.hpp"

#include <string>
#include <vector>

namespace keel {

enum class Severity : uint8_t {
    Error,
    Warning,
    Note,
};

struct Diagnostic {
    std::string code;
    Severity severity = Severity::Error;
    Span span{};
    std::string message;
    std::string hint;
};

class DiagEngine {
public:
    void error(std::string code, Span span, std::string message, std::string hint = {}) {
        diags_.push_back(Diagnostic{
            .code = std::move(code),
            .severity = Severity::Error,
            .span = span,
            .message = std::move(message),
            .hint = std::move(hint),
        });
        ++error_count_;
    }

    void warning(std::string code, Span span, std::string message, std::string hint = {}) {
        diags_.push_back(Diagnostic{
            .code = std::move(code),
            .severity = Severity::Warning,
            .span = span,
            .message = std::move(message),
            .hint = std::move(hint),
        });
    }

    [[nodiscard]] bool has_errors() const noexcept { return error_count_ > 0; }
    [[nodiscard]] size_t error_count() const noexcept { return error_count_; }
    [[nodiscard]] const std::vector<Diagnostic>& diagnostics() const noexcept { return diags_; }

private:
    std::vector<Diagnostic> diags_;
    size_t error_count_ = 0;
};

}  // namespace keel
