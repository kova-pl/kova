#pragma once

#include "keelc_client.hpp"

namespace keel::ui_tool {

enum class SourceTokenKind { Word, Literal, Punctuation, Comment };

struct SourceToken {
    std::string_view text;
    SourceTokenKind kind;
    size_t offset;
    size_t match = std::string_view::npos;
};

struct SourceTokens {
    std::vector<SourceToken> tokens;
    bool balanced = true;
};

SourceTokens scan_source(std::string_view source, bool keep_comments = false);
std::vector<std::filesystem::path> collect_source_files(const std::filesystem::path& path);
std::string reorder_props_fields(std::string_view source);
int run_fmt(const KeelcClient& client, const Arguments& args);

} // namespace keel::ui_tool
