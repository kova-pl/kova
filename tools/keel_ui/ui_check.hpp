#pragma once

#include "types.hpp"

namespace keel::ui_tool {

std::vector<Diagnostic> check_ui_policy(const sema::Json& analysis_doc);

} // namespace keel::ui_tool
