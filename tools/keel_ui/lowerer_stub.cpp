#include "ui_build.hpp"

#if !defined(KEEL_UI_HAS_LOWERER)
namespace keel::ui_tool {

LowerResult lower_analysis_json(std::string_view, const LowerOptions&) {
    LowerResult result;
    result.diagnostics.push_back({"E_UI_LOWERER_UNAVAILABLE", "ViewHIR lowerer is unavailable in this build", {}});
    return result;
}

LowerResult lower_analysis_file(const std::filesystem::path&, const LowerOptions& options) {
    return lower_analysis_json({}, options);
}

} // namespace keel::ui_tool
#endif
