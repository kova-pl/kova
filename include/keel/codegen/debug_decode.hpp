#pragma once

#include <string>
#include <string_view>

namespace keel::codegen {

[[nodiscard]] std::string executable_build_id(std::string_view path);

// A symbol store can be a directory containing module-name sidecars or
// .build-id/xx/yyyy.debug files, a .dSYM bundle, or a single object file.
// v1 packets have no build identity and report their PCs without symbols.
[[nodiscard]] std::string decode_crash_packet_json(std::string_view packet_path,
                                                   std::string_view symbols_dir);

}  // namespace keel::codegen
