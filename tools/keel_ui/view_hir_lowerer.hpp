#pragma once

#include "types.hpp"

#include <filesystem>

namespace keel::ui_tool {

LowerResult lower_analysis_json(std::string_view analysis_json, const LowerOptions& opts = {});
LowerResult lower_analysis_file(const std::filesystem::path& analysis_path, const LowerOptions& opts = {});

} // namespace keel::ui_tool
