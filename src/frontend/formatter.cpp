#include "keel/frontend/formatter.hpp"

#include <sstream>
#include <string_view>
#include <vector>

namespace keel {

// Canonical line-level + brace-indentation formatter that preserves comments and
// normalizes spacing, indentation (4 spaces), and trailing newline idempotently.
std::string Formatter::format(const SourceFile& src) {
    std::string_view text = src.text();
    std::vector<std::string> lines;
    size_t pos = 0;
    while (pos <= text.size()) {
        size_t nl = text.find('\n', pos);
        std::string_view raw = (nl == std::string_view::npos)
                                   ? text.substr(pos)
                                   : text.substr(pos, nl - pos);
        // Strip CR and leading/trailing spaces/tabs
        while (!raw.empty() && (raw.back() == '\r' || raw.back() == ' ' || raw.back() == '\t')) {
            raw.remove_suffix(1);
        }
        while (!raw.empty() && (raw.front() == ' ' || raw.front() == '\t')) {
            raw.remove_prefix(1);
        }
        lines.emplace_back(raw);
        if (nl == std::string_view::npos) break;
        pos = nl + 1;
    }

    // Trim trailing blank lines
    while (!lines.empty() && lines.back().empty()) {
        lines.pop_back();
    }

    std::ostringstream out;
    int indent = 0;
    bool prev_blank = false;

    for (const auto& line : lines) {
        if (line.empty()) {
            if (!prev_blank && out.tellp() > 0) {
                out << "\n";
                prev_blank = true;
            }
            continue;
        }
        prev_blank = false;

        // Dedent before lines starting with `}`
        int line_indent = indent;
        if (!line.empty() && line.front() == '}') {
            line_indent = std::max(0, indent - 1);
        }

        for (int i = 0; i < line_indent; ++i) out << "    ";
        out << line << "\n";

        // Update brace depth outside strings/line-comments
        bool in_str = false;
        for (size_t i = 0; i < line.size(); ++i) {
            char c = line[i];
            if (!in_str && c == '/' && i + 1 < line.size() && line[i + 1] == '/') break;
            if (c == '"' && (i == 0 || line[i - 1] != '\\')) {
                in_str = !in_str;
                continue;
            }
            if (in_str) continue;
            if (c == '{') ++indent;
            else if (c == '}') indent = std::max(0, indent - 1);
        }
    }

    return out.str();
}

}  // namespace keel
