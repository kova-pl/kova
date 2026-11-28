#pragma once

#include "keelc_client.hpp"

#include "view_hir_lowerer.hpp"

namespace keel::ui_tool {

int run_check(const KeelcClient& client, const Arguments& args);
int run_build(const KeelcClient& client, const Arguments& args, const std::filesystem::path& tool_directory);
std::filesystem::path resume_loader(const KeelcClient& client);

} // namespace keel::ui_tool
