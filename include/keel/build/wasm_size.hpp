#pragma once

#include "keel/build/obs_manifest.hpp"
#include "keel/build/wasm_chunks.hpp"
#include "keel/build/wasm_split.hpp"
#include "keel/common/json.hpp"

#include <algorithm>
#include <array>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <functional>
#include <iomanip>
#include <limits>
#include <locale>
#include <map>
#include <optional>
#include <set>
#include <span>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>
#include <vector>

namespace keel::build {

struct WasmSectionSize {
    uint8_t id;
    std::string name;
    size_t offset;
    size_t payload_bytes;
    size_t raw_bytes;  // Includes the section ID and encoded payload length.
};

struct WasmBinaryExport {
    std::string name;
    uint8_t kind;  // WebAssembly external kind. Zero denotes a function.
    uint32_t index;
};

struct WasmFunctionSize {
    uint32_t index;  // Module function index, including imported functions.
    uint32_t type_index;
    size_t body_offset;
    uint32_t raw_bytes;  // Includes locals and end opcode. Excludes the body-size LEB.
    std::string name;
};

struct WasmDylinkMemory {
    uint32_t memory_size, memory_alignment, table_size, table_alignment;
};

struct WasmBinarySizes {
    static constexpr size_t header_bytes = 8;
    size_t raw_bytes = 0;
    std::vector<WasmSectionSize> sections;
    uint32_t imported_functions = 0;
    std::optional<uint32_t> start_function;
    std::vector<WasmBinaryExport> exports;
    std::map<uint32_t, std::string> function_names;
    std::vector<WasmFunctionSize> functions;
    std::optional<WasmDylinkMemory> dylink_memory;
    std::vector<std::string> dylink_needed;
};

namespace wasm_size_detail {

class Reader {
public:
    explicit Reader(std::span<const uint8_t> bytes, size_t offset = 0) : bytes_(bytes), offset_(offset) {}

    [[nodiscard]] size_t offset() const { return offset_; }
    [[nodiscard]] bool empty() const { return bytes_.empty(); }

    [[noreturn]] void fail(std::string_view reason) const {
        throw std::runtime_error("WebAssembly byte " + std::to_string(offset_) + ": " + std::string(reason));
    }

    std::span<const uint8_t> take(size_t count) {
        if (count > bytes_.size()) fail("truncated field");
        const auto result = bytes_.first(count);
        bytes_ = bytes_.subspan(count);
        offset_ += count;
        return result;
    }

    uint8_t byte() { return take(1).front(); }
    [[nodiscard]] bool next_is(uint8_t expected) const { return !empty() && bytes_.front() == expected; }

    uint64_t leb(unsigned bits, bool signed_value = false) {
        uint64_t value = 0;
        for (unsigned shift = 0; shift < bits; shift += 7) {
            const auto digit = byte();
            if (bits - shift <= 7) {
                const auto used = (1u << (bits - shift)) - 1;
                const auto excess = 0x7fu & ~used;
                const auto sign = signed_value && (digit & ((used + 1) >> 1));
                if ((digit & 0x80) || (digit & excess) != (sign ? excess : 0)) fail("LEB128 overflow");
            }
            value |= uint64_t(digit & 0x7f) << shift;
            if (!(digit & 0x80)) return value;
        }
        fail("unterminated LEB128");
    }

    uint32_t u32() { return static_cast<uint32_t>(leb(32)); }

    Reader slice(uint32_t count) {
        const auto start = offset();
        return Reader(take(count), start);
    }

    std::string name() {
        auto bytes = take(u32());
        std::string result;
        for (size_t i = 0; i < bytes.size();) {
            const auto first = bytes[i++];
            if (first < 0x80) {
                result += static_cast<char>(first);
                continue;
            }
            if (first < 0xc2 || first > 0xf4) fail("invalid UTF-8 name");
            const unsigned tail = first < 0xe0 ? 1 : first < 0xf0 ? 2 : 3;
            if (tail > bytes.size() - i) fail("truncated UTF-8 name");
            if ((first == 0xe0 && bytes[i] < 0xa0) || (first == 0xed && bytes[i] >= 0xa0) ||
                (first == 0xf0 && bytes[i] < 0x90) || (first == 0xf4 && bytes[i] >= 0x90))
                fail("invalid UTF-8 name");
            result += static_cast<char>(first);
            for (unsigned j = 0; j < tail; ++j) {
                const auto next = bytes[i++];
                if ((next & 0xc0) != 0x80) fail("invalid UTF-8 name");
                result += static_cast<char>(next);
            }
        }
        return result;
    }

    template <class Read>
    void vector(Read read) {
        const auto count = u32();
        if (count > bytes_.size()) fail("truncated vector");
        for (uint32_t i = 0; i < count; ++i) read();
    }

    void finish() const {
        if (!empty()) fail("unexpected trailing section bytes");
    }

    void skip_remaining() { take(bytes_.size()); }

private:
    std::span<const uint8_t> bytes_;
    size_t offset_;
};

inline void ref_type(Reader& reader, uint8_t type) {
    if (type == 0x63 || type == 0x64) {
        reader.leb(33, true);
    } else if (type < 0x69 || type > 0x74) {
        reader.fail("invalid reference type");
    }
}

inline void value_type(Reader& reader) {
    const auto type = reader.byte();
    if (type < 0x7b || type > 0x7f) ref_type(reader, type);
}

inline void mutability(Reader& reader) {
    if (reader.byte() > 1) reader.fail("invalid mutability");
}

inline void limits(Reader& reader, bool memory) {
    const auto flags = reader.byte();
    if (flags & ~(memory ? 0xfu : 0x5u)) reader.fail("unsupported limits flags");
    const unsigned bits = (flags & 4) ? 64 : 32;
    reader.leb(bits);
    if (flags & 1) reader.leb(bits);
    if (flags & 8) reader.u32();  // Custom memory page-size exponent.
}

inline void constant_expression(Reader& reader) {
    for (;;) {
        switch (reader.byte()) {
            case 0x0b: return;
            case 0x23: case 0xd2: reader.u32(); break;  // global.get, ref.func
            case 0x41: reader.leb(32, true); break;
            case 0x42: reader.leb(64, true); break;
            case 0x43: reader.take(4); break;
            case 0x44: reader.take(8); break;
            case 0x6a: case 0x6b: case 0x6c:           // i32.add/sub/mul
            case 0x7c: case 0x7d: case 0x7e: break;    // i64.add/sub/mul
            case 0xd0: reader.leb(33, true); break;     // ref.null
            case 0xfd:
                if (reader.u32() != 12) reader.fail("unsupported SIMD initializer");
                reader.take(16);  // v128.const
                break;
            case 0xfb:
                switch (reader.u32()) {
                    case 0: case 1: case 6: case 7: reader.u32(); break;  // struct.new, array.new
                    case 8: reader.u32(); reader.u32(); break;          // array.new_fixed
                    case 26: case 27: case 28: break;                    // extern/any conversion, ref.i31
                    default: reader.fail("unsupported GC initializer");
                }
                break;
            default: reader.fail("unsupported initializer instruction");
        }
    }
}

inline void type_section(Reader& reader) {
    const auto field = [&] {
        if (reader.next_is(0x77) || reader.next_is(0x78)) reader.byte();
        else value_type(reader);
        mutability(reader);
    };
    const auto subtype = [&] {
        if (reader.next_is(0x4f) || reader.next_is(0x50)) {
            reader.byte();
            reader.vector([&] { reader.u32(); });
        }
        switch (reader.byte()) {
            case 0x5e: field(); break;
            case 0x5f: reader.vector(field); break;
            case 0x60:
                for (int i = 0; i < 2; ++i) reader.vector([&] { value_type(reader); });
                break;
            default: reader.fail("unsupported type definition");
        }
    };
    reader.vector([&] {
        if (reader.next_is(0x4e)) {
            reader.byte();
            reader.vector(subtype);
        } else {
            subtype();
        }
    });
}

inline void table_type(Reader& reader) {
    ref_type(reader, reader.byte());
    limits(reader, false);
}

inline void global_type(Reader& reader) {
    value_type(reader);
    mutability(reader);
}

inline void tag_type(Reader& reader) {
    if (reader.byte() != 0) reader.fail("unsupported tag attribute");
    reader.u32();
}

inline void element_section(Reader& reader) {
    reader.vector([&] {
        const auto flags = reader.u32();
        if (flags > 7) reader.fail("invalid element segment flags");
        const bool active = !(flags & 1), explicit_table = active && (flags & 2);
        if (explicit_table) reader.u32();
        if (active) constant_expression(reader);
        if (flags & 4) {
            if (flags != 4) ref_type(reader, reader.byte());
            reader.vector([&] { constant_expression(reader); });
        } else {
            if (flags != 0 && reader.byte() != 0) reader.fail("invalid element kind");
            reader.vector([&] { reader.u32(); });
        }
    });
}

inline void names(Reader& reader, WasmBinarySizes& result) {
    while (!reader.empty()) {
        const auto id = reader.byte();
        auto subsection = reader.slice(reader.u32());
        if (id == 0) {
            subsection.name();
        } else if (id == 1) {
            subsection.vector([&] {
                const auto index = subsection.u32();
                auto name = subsection.name();
                result.function_names.try_emplace(index, std::move(name));
            });
        } else {
            subsection.skip_remaining();
        }
        subsection.finish();
    }
}

inline void dylink(Reader& reader, WasmBinarySizes& result) {
    while (!reader.empty()) {
        const auto id = reader.byte();
        auto sub = reader.slice(reader.u32());
        switch (id) {
            case 1: result.dylink_memory = WasmDylinkMemory{sub.u32(), sub.u32(), sub.u32(), sub.u32()}; break;
            case 2: sub.vector([&] { result.dylink_needed.push_back(sub.name()); }); break;
            case 3: sub.vector([&] { sub.name(); sub.u32(); }); break;
            case 4: sub.vector([&] { sub.name(); sub.name(); sub.u32(); }); break;
            case 5: sub.vector([&] { sub.name(); }); break;
            case 6: sub.name(); break;
            default: sub.skip_remaining(); break;
        }
        sub.finish();
    }
}

inline constexpr std::array<std::string_view, 14> section_names{
    "custom", "type", "import", "function", "table", "memory", "global", "export",
    "start", "element", "code", "data", "data_count", "tag",
};
// Tag and data count precede the sections referenced by their numeric IDs.
inline constexpr std::array<unsigned, 14> section_order{0, 1, 2, 3, 4, 5, 7, 8, 9, 10, 12, 13, 11, 6};

}  // namespace wasm_size_detail

// A structural parser for core modules, including memory64. Function instructions
// are opaque: body boundaries come from the encoded lengths, not opcode scans.
[[nodiscard]] inline WasmBinarySizes parse_wasm_binary_sizes(std::span<const uint8_t> bytes) {
    using namespace wasm_size_detail;
    Reader module(bytes);
    constexpr std::array<uint8_t, 8> preamble{0, 'a', 's', 'm', 1, 0, 0, 0};
    if (!std::ranges::equal(module.take(preamble.size()), preamble)) module.fail("invalid magic or core version");

    WasmBinarySizes result;
    result.raw_bytes = bytes.size();
    std::vector<uint32_t> function_types;
    std::optional<uint32_t> data_count;
    uint32_t data_segments = 0;
    unsigned previous = 0;
    while (!module.empty()) {
        const auto offset = module.offset();
        const auto id = module.byte();
        if (id >= section_names.size()) module.fail("unknown core section ID");
        if (id) {
            if (section_order[id] <= previous) module.fail("out-of-order or duplicate section");
            previous = section_order[id];
        }

        const auto size = module.u32();
        auto section = module.slice(size);
        auto& info = result.sections.emplace_back(WasmSectionSize{
            id, std::string(section_names[id]), offset, size, module.offset() - offset});
        switch (id) {
            case 0: {
                const auto name = section.name();
                info.name += ':' + name;
                if (name == "name") names(section, result);
                else if (name == "dylink.0") dylink(section, result);
                else section.skip_remaining();
                break;
            }
            case 1: type_section(section); break;
            case 2:
                section.vector([&] {
                    section.name();
                    section.name();
                    switch (section.byte()) {
                        case 0: section.u32(); ++result.imported_functions; break;
                        case 1: table_type(section); break;
                        case 2: limits(section, true); break;
                        case 3: global_type(section); break;
                        case 4: tag_type(section); break;
                        default: section.fail("invalid import kind");
                    }
                });
                break;
            case 3: section.vector([&] { function_types.push_back(section.u32()); }); break;
            case 4:
                section.vector([&] {
                    const bool initialized = section.next_is(0x40);
                    if (initialized) {
                        section.byte();
                        if (section.byte() != 0) section.fail("invalid table initializer prefix");
                    }
                    table_type(section);
                    if (initialized) constant_expression(section);
                });
                break;
            case 5: section.vector([&] { limits(section, true); }); break;
            case 6:
                section.vector([&] {
                    global_type(section);
                    constant_expression(section);
                });
                break;
            case 7:
                section.vector([&] {
                    auto name = section.name();
                    const auto kind = section.byte();
                    if (kind > 4) section.fail("invalid export kind");
                    result.exports.push_back({std::move(name), kind, section.u32()});
                });
                break;
            case 8: result.start_function = section.u32(); break;
            case 9: element_section(section); break;
            case 10:
                section.vector([&] {
                    const auto ordinal = result.functions.size();
                    if (ordinal >= function_types.size() ||
                        ordinal > std::numeric_limits<uint32_t>::max() - result.imported_functions)
                        section.fail("code body has no function declaration");
                    const auto count = section.u32();
                    auto body = section.slice(count);
                    const auto start = body.offset();
                    body.vector([&] { body.u32(); value_type(body); });
                    const auto instructions = body.take(start + count - body.offset());
                    if (instructions.empty() || instructions.back() != 0x0b) body.fail("missing function end");
                    result.functions.push_back({static_cast<uint32_t>(ordinal) + result.imported_functions,
                        function_types[ordinal], start, count, {}});
                });
                break;
            case 11:
                section.vector([&] {
                    ++data_segments;
                    const auto flags = section.u32();
                    if (flags > 2) section.fail("invalid data segment flags");
                    if (flags == 2) section.u32();
                    if (flags != 1) constant_expression(section);
                    section.take(section.u32());
                });
                break;
            case 12: data_count = section.u32(); break;
            case 13: section.vector([&] { tag_type(section); }); break;
        }
        section.finish();
    }
    if (result.functions.size() != function_types.size()) module.fail("function and code counts differ");
    if (data_count && *data_count != data_segments) module.fail("data count and data section differ");

    std::map<uint32_t, std::string_view> export_names;
    for (const auto& item : result.exports) {
        if (item.kind == 0) export_names.try_emplace(item.index, item.name);
    }
    for (auto& function : result.functions) {
        const auto name = result.function_names.find(function.index);
        const auto exported = export_names.find(function.index);
        if (name != result.function_names.end() && !name->second.empty()) function.name = name->second;
        else if (exported != export_names.end()) function.name = exported->second;
        else function.name = "func[" + std::to_string(function.index) + ']';
    }
    return result;
}

[[nodiscard]] inline WasmBinarySizes parse_wasm_binary_sizes(std::string_view bytes) {
    return parse_wasm_binary_sizes({reinterpret_cast<const uint8_t*>(bytes.data()), bytes.size()});
}

struct WasmSizeOptions {
    size_t top_n = 10;
    // Defaults to wasm-trace-symbols.json, or <sole module>.symbols.json if present.
    std::optional<std::filesystem::path> trace_symbols;
    // The caller may provide an exact gzip measurement for one complete module.
    std::function<uint64_t(std::span<const uint8_t>)> measure_gzip;
};

struct WasmSizeChunk {
    std::string path, package, logical_id;
    WasmLayer layer = WasmLayer::L2;
    bool initial = false;
    uint64_t raw_bytes = 0;
    std::optional<uint64_t> gzip_bytes;
    std::map<std::string, uint64_t> sections;
};

struct WasmSizeFunction {
    std::string path, package, name;
    uint32_t index, raw_bytes;
};

struct WasmSizeReport {
    static constexpr std::string_view schema = "keel.wasm-size.v1";
    uint64_t raw_bytes = 0, initial_raw_bytes = 0;
    std::optional<uint64_t> gzip_bytes;
    std::map<std::string, uint64_t> sections, layers, packages;
    std::vector<WasmSizeChunk> chunks;
    std::vector<std::string> external_urls;
    std::vector<WasmSizeFunction> largest_functions;

    [[nodiscard]] std::string to_json() const;
    [[nodiscard]] std::string to_human() const;
};

namespace wasm_size_detail {

namespace fs = std::filesystem;
using sema::Json;
using sema::JsonReader;
using obs_detail::quote;

inline std::string escaped_text(std::string_view input) {
    auto result = quote(input);
    return result.substr(1, result.size() - 2);
}

inline std::string read_file(const fs::path& path) {
    std::ifstream file(path, std::ios::binary);
    if (!file) throw std::runtime_error("cannot open " + path.string());
    std::ostringstream bytes;
    bytes << file.rdbuf();
    if (file.bad() || bytes.bad()) throw std::runtime_error("cannot read " + path.string());
    return std::move(bytes).str();
}

inline std::string_view layer_name(WasmLayer layer) {
    constexpr std::array<std::string_view, 4> names{"L0", "L0Std", "L1", "L2"};
    return names.at(static_cast<size_t>(layer));
}

inline WasmLayer classify(std::string_view package, bool leaf) {
    if (is_wasm_runtime_package(package)) return WasmLayer::L0;
    if (is_wasm_standard_package(package)) return WasmLayer::L0Std;
    return leaf ? WasmLayer::L2 : WasmLayer::L1;
}

struct TraceOwners {
    WasmTraceSymbols metadata;
    std::map<std::string, std::string, std::less<>> functions;
};

inline TraceOwners trace_owners(const fs::path& path) {
    TraceOwners result{WasmTraceSymbols::parse(read_file(path)), {}};
    for (const auto& function : result.metadata.functions) {
        if (function.name.empty() || function.package.empty() ||
            !result.functions.emplace("keel_fn_" + function.name, function.package).second)
            throw std::runtime_error("invalid or duplicate WASM trace function: " + function.name);
    }
    return result;
}

inline std::string chunk_package(std::string_view id) {
    const auto end = id.rfind('@');
    if (!id.starts_with("keel:") || end == std::string_view::npos || end <= 5)
        throw std::runtime_error("invalid Keel import map logical ID: " + std::string(id));
    return std::string(id.substr(5, end - 5));
}

inline bool has_url_scheme(std::string_view url) {
    const auto colon = url.find(':');
    constexpr std::string_view letters = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ";
    if (colon == std::string_view::npos || colon == 0 || !letters.contains(url.front())) return false;
    return url.substr(1, colon - 1).find_first_not_of(
        "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+.-") == std::string_view::npos;
}

inline std::optional<fs::path> local_chunk_path(std::string_view url) {
    if (url.starts_with('/') || has_url_scheme(url)) return std::nullopt;
    auto path = fs::path(url).lexically_normal();
    if (path.has_root_path() || (!path.empty() && *path.begin() == "..")) return std::nullopt;
    return path;
}

inline std::string chunk_stem(std::string stem) {
    const auto dot = stem.rfind('.');
    if (dot != std::string::npos && stem.size() - dot == 17 &&
        stem.find_first_not_of("0123456789abcdef", dot + 1) == std::string::npos) stem.erase(dot);
    return stem;
}

inline std::string inferred_package(std::string stem) {
    stem = chunk_stem(std::move(stem));
    if (stem.starts_with("chunk_")) stem.erase(0, 6);
    for (const auto name : wasm_standard_packages) {
        auto filename = std::string(name);
        std::ranges::replace(filename, '.', '_');
        if (filename == stem) return std::string(name);
    }
    return stem;
}

inline void write_counts(std::ostream& output, const std::map<std::string, uint64_t>& counts) {
    output << '{';
    bool comma = false;
    for (const auto& [key, bytes] : counts) {
        if (std::exchange(comma, true)) output << ',';
        output << quote(key) << ':' << bytes;
    }
    output << '}';
}

inline void write_gzip(std::ostream& output, std::optional<uint64_t> gzip) {
    if (gzip) output << *gzip;
    else output << "null";
}

}  // namespace wasm_size_detail

// Accepts a module, an artifact directory, or its importmap.json. With a map,
// the report covers mapped artifacts; external URLs are listed without sizes.
[[nodiscard]] inline WasmSizeReport analyze_wasm_size(const std::filesystem::path& input,
                                                      const WasmSizeOptions& options = {}) {
    using namespace wasm_size_detail;
    WasmSizeReport report;
    if (options.measure_gzip) report.gzip_bytes = 0;
    const bool directory = fs::is_directory(input);
    const bool standalone = !directory && input.extension() == ".wasm";
    const auto root = directory ? input : input.parent_path();
    const auto map_path = directory ? input / "importmap.json" : input;
    const bool mapped = !standalone && (!directory || fs::exists(map_path));
    bool monolithic = false;
    if (mapped) {
        const auto text = read_file(map_path);
        const auto map = JsonReader(text).read();
        const auto* imports = std::get_if<Json::Object>(&map.at("imports").value);
        if (!imports) throw std::runtime_error("Keel import map requires an imports object");
        const auto entry = map.at("entry").text();
        std::set<std::string> initial{entry};
        for (const auto& dependency : map.at("preload").at(entry).items()) initial.insert(dependency.text());
        for (const auto& id : initial) {
            if (!imports->contains(id)) throw std::runtime_error("missing initial WASM chunk: " + id);
        }
        std::set<fs::path> files;
        std::set<std::string> external;
        for (const auto& [id, value] : *imports) {
            const auto package = chunk_package(id);
            const auto url = value.text();
            const auto relative = local_chunk_path(url);
            if (!relative) {
                external.insert(url);
                continue;
            }
            if (relative->extension() != ".wasm")
                throw std::runtime_error("invalid local WASM chunk URL: " + url);
            if (!files.insert(*relative).second)
                throw std::runtime_error("duplicate local WASM chunk URL: " + url);
            auto normalized_package = package;
            std::ranges::replace(normalized_package, '.', '_');
            const auto stem = chunk_stem(relative->stem().string());
            const auto layer = classify(package, id == entry || stem == "chunk_" + normalized_package);
            report.chunks.push_back({url, package, id, layer, initial.contains(id), 0, {}, {}});
        }
        report.external_urls.assign(external.begin(), external.end());
        if (!report.external_urls.empty()) report.gzip_bytes.reset();
    } else {
        std::set<fs::path> files;
        if (standalone) files.insert(input.filename());
        else for (const auto& entry : fs::directory_iterator(root)) {
            if (entry.is_regular_file() && entry.path().extension() == ".wasm") files.insert(entry.path().filename());
        }
        if (files.empty()) throw std::runtime_error("no WASM artifacts in " + input.string());
        monolithic = files.size() == 1;
        for (const auto& file : files) {
            const auto stem = file.stem().string();
            const auto package = inferred_package(stem);
            const bool entry = monolithic || package == "entry";
            const auto layer = classify(package, entry || stem.starts_with("chunk_"));
            // Without a map only the entry and static core packages are known startup roots.
            const bool initial = entry || package == "keel_rt_core" || package == "std_core";
            report.chunks.push_back({file.generic_string(), package, {}, layer, initial, 0, {}, {}});
        }
    }

    auto symbols_path = options.trace_symbols;
    if (!symbols_path && fs::is_regular_file(root / "wasm-trace-symbols.json"))
        symbols_path = root / "wasm-trace-symbols.json";
    if (!symbols_path && monolithic) {
        const auto sidecar = root / (report.chunks.front().path + ".symbols.json");
        if (fs::is_regular_file(sidecar)) symbols_path = sidecar;
    }
    const auto owners = symbols_path ? trace_owners(*symbols_path) : TraceOwners{};

    const auto larger = [](const WasmSizeFunction& left, const WasmSizeFunction& right) {
        if (left.raw_bytes != right.raw_bytes) return left.raw_bytes > right.raw_bytes;
        if (left.path != right.path) return left.path < right.path;
        return left.index < right.index;
    };
    for (auto& chunk : report.chunks) {
        const auto path = root / fs::path(chunk.path).lexically_normal();
        const auto bytes = read_file(path);
        const auto span = std::span(reinterpret_cast<const uint8_t*>(bytes.data()), bytes.size());
        WasmBinarySizes module;
        try {
            module = parse_wasm_binary_sizes(span);
        } catch (const std::runtime_error& error) {
            throw std::runtime_error(path.string() + ": " + error.what());
        }
        if (monolithic && symbols_path) {
            const auto& metadata = owners.metadata;
            if (metadata.build_id != metadata.fingerprint(build::blake3_hex(bytes)))
                throw std::runtime_error("WASM trace sidecar build_id mismatch: " + symbols_path->string() +
                                         " does not match " + path.string());
            if (!metadata.entry.empty()) chunk.package = metadata.entry;
        }
        const bool split_bodies = monolithic && symbols_path && !module.dylink_memory;

        chunk.raw_bytes = module.raw_bytes;
        report.raw_bytes += chunk.raw_bytes;
        report.layers[std::string(layer_name(chunk.layer))] += chunk.raw_bytes;
        if (chunk.initial) report.initial_raw_bytes += chunk.raw_bytes;
        if (options.measure_gzip) {
            chunk.gzip_bytes = options.measure_gzip(span);
            if (report.gzip_bytes) *report.gzip_bytes += *chunk.gzip_bytes;
        }
        chunk.sections["header"] = module.header_bytes;
        for (const auto& section : module.sections) chunk.sections[section.name] += section.raw_bytes;
        for (const auto& [name, count] : chunk.sections) report.sections[name] += count;

        uint64_t assigned = 0;
        for (const auto& function : module.functions) {
            std::string package = chunk.package;
            if (split_bodies) {
                auto owner = owners.functions.find(function.name);
                if (owner == owners.functions.end()) {
                    const auto suffix = function.name.find(".sl");
                    if (suffix != std::string::npos)
                        owner = owners.functions.find(std::string_view(function.name).substr(0, suffix));
                }
                package = owner == owners.functions.end() ? "<unattributed>" : owner->second;
                if (owner != owners.functions.end()) {
                    report.packages[package] += function.raw_bytes;
                    assigned += function.raw_bytes;
                }
            }
            if (options.top_n == 0) continue;
            WasmSizeFunction ranked{chunk.path, std::move(package), function.name, function.index, function.raw_bytes};
            auto& top = report.largest_functions;
            if (top.size() == options.top_n && !larger(ranked, top.back())) continue;
            top.insert(std::ranges::lower_bound(top, ranked, larger), std::move(ranked));
            if (top.size() > options.top_n) top.pop_back();
        }
        report.packages[split_bodies ? "<unattributed>" : chunk.package] += chunk.raw_bytes - assigned;
    }
    return report;
}

inline std::string WasmSizeReport::to_json() const {
    using namespace wasm_size_detail;
    std::ostringstream output;
    output.imbue(std::locale::classic());
    output << "{\"schema\":" << quote(schema) << ",\"raw_bytes\":" << raw_bytes
           << ",\"initial_raw_bytes\":" << initial_raw_bytes << ",\"gzip_bytes\":";
    write_gzip(output, gzip_bytes);
    output << ",\"sections\":";
    write_counts(output, sections);
    output << ",\"layers\":";
    write_counts(output, layers);
    output << ",\"packages\":";
    write_counts(output, packages);
    output << ",\"chunks\":[";
    bool comma = false;
    for (const auto& chunk : chunks) {
        if (std::exchange(comma, true)) output << ',';
        output << "{\"path\":" << quote(chunk.path) << ",\"package\":" << quote(chunk.package)
               << ",\"logical_id\":" << quote(chunk.logical_id) << ",\"layer\":" << quote(layer_name(chunk.layer))
               << ",\"initial\":" << (chunk.initial ? "true" : "false") << ",\"raw_bytes\":" << chunk.raw_bytes
               << ",\"gzip_bytes\":";
        write_gzip(output, chunk.gzip_bytes);
        output << ",\"sections\":";
        write_counts(output, chunk.sections);
        output << '}';
    }
    output << "],\"external_urls\":[";
    comma = false;
    for (const auto& url : external_urls) {
        if (std::exchange(comma, true)) output << ',';
        output << quote(url);
    }
    output << "],\"largest_functions\":[";
    comma = false;
    for (const auto& function : largest_functions) {
        if (std::exchange(comma, true)) output << ',';
        output << "{\"path\":" << quote(function.path) << ",\"package\":" << quote(function.package)
               << ",\"name\":" << quote(function.name) << ",\"index\":" << function.index
               << ",\"raw_bytes\":" << function.raw_bytes << '}';
    }
    output << "]}\n";
    return std::move(output).str();
}

inline std::string WasmSizeReport::to_human() const {
    std::ostringstream output;
    output.imbue(std::locale::classic());
    output << "WebAssembly  " << raw_bytes << " B raw  |  " << initial_raw_bytes << " B initial";
    if (gzip_bytes) output << "  |  " << *gzip_bytes << " B gzip";
    if (!external_urls.empty()) output << "  |  " << external_urls.size() << " external URLs unmeasured";
    output << '\n';
    const auto table = [&](std::string_view title, const auto& rows) {
        output << '\n' << std::left << std::setw(28) << title << std::right << std::setw(12) << "Raw bytes" << '\n';
        for (const auto& [name, count] : rows)
            output << std::left << std::setw(28) << wasm_size_detail::escaped_text(name)
                   << std::right << std::setw(12) << count << '\n';
    };
    table("Section", sections);
    table("Layer", layers);
    table("Package", packages);
    if (!largest_functions.empty()) {
        output << '\n' << std::right << std::setw(12) << "Raw bytes" << "  Largest functions (package / name)\n";
        for (const auto& fn : largest_functions)
            output << std::setw(12) << fn.raw_bytes << "  " << wasm_size_detail::escaped_text(fn.package)
                   << " / " << wasm_size_detail::escaped_text(fn.name) << '\n';
    }
    return std::move(output).str();
}

}  // namespace keel::build
