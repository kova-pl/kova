#pragma once

#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

namespace keel::driver {

using SourceOverlay = std::unordered_map<std::string, std::string>;

struct Stage1WasmImport {
    std::string resolved_path;
    bool is_lazy;
};

struct Stage1WasmFile {
    std::string path;
    std::string package;
    std::vector<Stage1WasmImport> imports;
};

struct Stage1WasmReference {
    std::string file;
    std::string name;
    std::string target_name;
};

struct Stage1WasmSnapshot {
    std::vector<Stage1WasmFile> files;
    std::vector<Stage1WasmReference> references;
};

[[nodiscard]] std::optional<Stage1WasmSnapshot> parse_stage1_wasm_files(std::string_view snapshot);

}  // namespace keel::driver
