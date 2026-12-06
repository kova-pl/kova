#include "keel/driver/stage1_bridge.hpp"
#include "keel/common/json.hpp"

#include <utility>

namespace keel::driver {

std::optional<Stage1WasmSnapshot> parse_stage1_wasm_files(std::string_view snapshot) {
    if (snapshot.empty()) return {};
    const auto root = sema::JsonReader(snapshot).read();
    const auto* files = std::get_if<sema::Json::Array>(&root.at("files").value);
    if (!files) return {};
    Stage1WasmSnapshot result;
    result.files.reserve(files->size());
    for (const auto& file : *files) {
        Stage1WasmFile row{file.at("path").text(), file.at("package").text(), {}};
        for (const auto& import : file.at("import_decls").items()) {
            const auto* lazy = std::get_if<bool>(&import.at("is_lazy").value);
            row.imports.push_back({import.at("resolved_path").text(), lazy && *lazy});
        }
        result.files.push_back(std::move(row));
    }
    for (const auto& reference : root.at("references").items()) {
        result.references.push_back({reference.at("file").text(), reference.at("name").text(),
            reference.at("target_name").text()});
    }
    return result;
}

}  // namespace keel::driver
