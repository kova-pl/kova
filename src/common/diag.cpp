#include "keel/common/diag.hpp"

#include <algorithm>
#include <string_view>

namespace keel {
namespace {

std::string_view severity_str(Severity s) noexcept {
    switch (s) {
        case Severity::Error: return "error";
        case Severity::Warning: return "warning";
        case Severity::Note: return "note";
    }
    return "error";
}

void write_json_escaped(std::ostream& out, std::string_view sv) {
    out << '"';
    for (char c : sv) {
        switch (c) {
            case '"': out << "\\\""; break;
            case '\\': out << "\\\\"; break;
            case '\n': out << "\\n"; break;
            case '\r': out << "\\r"; break;
            case '\t': out << "\\t"; break;
            default: out << c; break;
        }
    }
    out << '"';
}

}  // namespace

void DiagEngine::emit_human(const SourceFile& src, std::ostream& out) const {
    for (const auto& d : diags_) {
        const auto lc = src.line_col(d.span.offset);
        out << severity_str(d.severity) << "[" << d.code << "]: " << d.message << "\n";
        out << "  --> " << src.path() << ":" << lc.line << ":" << lc.col << "\n";
        const auto line = src.line_text(lc.line);
        if (!line.empty()) {
            out << "   |\n";
            out << "   | " << line << "\n";
            out << "   | ";
            for (uint32_t i = 1; i < lc.col; ++i) {
                out << ' ';
            }
            const uint32_t carets = std::max<uint32_t>(1, std::min<uint32_t>(d.span.length, 40));
            for (uint32_t i = 0; i < carets; ++i) {
                out << '^';
            }
            out << "\n";
        }
        if (!d.hint.empty()) {
            out << "   = hint: " << d.hint << "\n";
        }
    }
}

void DiagEngine::emit_json(const SourceFile& src, std::ostream& out) const {
    out << "{\n  \"file\": ";
    write_json_escaped(out, src.path());
    out << ",\n  \"error_count\": " << error_count_ << ",\n  \"diagnostics\": [";
    for (size_t i = 0; i < diags_.size(); ++i) {
        const auto& d = diags_[i];
        const auto start = src.line_col(d.span.offset);
        const auto end = src.line_col(d.span.end());
        if (i > 0) out << ',';
        out << "\n    {\"code\": ";
        write_json_escaped(out, d.code);
        out << ", \"severity\": ";
        write_json_escaped(out, severity_str(d.severity));
        out << ", \"line\": " << start.line
            << ", \"col\": " << start.col
            << ", \"end_line\": " << end.line
            << ", \"end_col\": " << end.col
            << ", \"message\": ";
        write_json_escaped(out, d.message);
        if (!d.hint.empty()) {
            out << ", \"hint\": ";
            write_json_escaped(out, d.hint);
        }
        out << "}";
    }
    out << "\n  ]\n}\n";
}

}  // namespace keel
