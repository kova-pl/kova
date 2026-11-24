#pragma once

#include <algorithm>
#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

namespace keel {

struct Span {
    uint32_t offset = 0;
    uint32_t length = 0;

    [[nodiscard]] constexpr uint32_t end() const noexcept { return offset + length; }
    [[nodiscard]] constexpr bool empty() const noexcept { return length == 0; }
};

struct LineCol {
    uint32_t line = 1;
    uint32_t col = 1;
};

class SourceFile {
public:
    SourceFile(std::string path, std::string content)
        : path_(std::move(path)), content_(std::move(content)) {
        line_starts_.push_back(0);
        for (uint32_t i = 0; i < content_.size(); ++i) {
            if (content_[i] == '\n') {
                line_starts_.push_back(i + 1);
            }
        }
    }

    [[nodiscard]] const std::string& path() const noexcept { return path_; }
    [[nodiscard]] std::string_view text() const noexcept { return content_; }

    [[nodiscard]] std::string_view slice(Span span) const noexcept {
        if (span.offset >= content_.size()) {
            return {};
        }
        const size_t max_len = content_.size() - span.offset;
        return std::string_view(content_).substr(span.offset, std::min<size_t>(span.length, max_len));
    }

    [[nodiscard]] LineCol line_col(uint32_t offset) const noexcept {
        auto it = std::upper_bound(line_starts_.begin(), line_starts_.end(), offset);
        const size_t line_idx = (it == line_starts_.begin()) ? 0 : static_cast<size_t>(it - line_starts_.begin() - 1);
        return LineCol{
            .line = static_cast<uint32_t>(line_idx + 1),
            .col = offset - line_starts_[line_idx] + 1,
        };
    }

    [[nodiscard]] std::string_view line_text(uint32_t line_1based) const noexcept {
        if (line_1based == 0 || line_1based > line_starts_.size()) {
            return {};
        }
        const uint32_t start = line_starts_[line_1based - 1];
        uint32_t end = (line_1based < line_starts_.size())
                           ? line_starts_[line_1based]
                           : static_cast<uint32_t>(content_.size());
        while (end > start && (content_[end - 1] == '\n' || content_[end - 1] == '\r')) {
            --end;
        }
        return std::string_view(content_).substr(start, end - start);
    }

private:
    std::string path_;
    std::string content_;
    std::vector<uint32_t> line_starts_;
};

}  // namespace keel
