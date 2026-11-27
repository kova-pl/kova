#include "keel/codegen/debug_decode.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/runtime/rt_debug.h"

#include <llvm/ADT/StringExtras.h>
#include <llvm/DebugInfo/Symbolize/Symbolize.h>
#include <llvm/Object/BuildID.h>
#include <llvm/Object/MachO.h>
#include <llvm/Support/CRC.h>
#include <llvm/Support/Endian.h>
#include <llvm/Support/JSON.h>
#include <llvm/Support/raw_ostream.h>

#include <algorithm>
#include <array>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <memory>
#include <optional>
#include <vector>

namespace keel::codegen {
namespace {
namespace fs = std::filesystem;
namespace json = llvm::json;
using llvm::object::ObjectFile;

json::Value json_text(llvm::StringRef text) {
    return llvm::json::isUTF8(text) ? text.str() : llvm::json::fixUTF8(text);
}

struct Report {
    const char* packet_kind = "unknown";
    std::string build_id;
    uint64_t timestamp_ns = 0;
    json::Array missing;
    json::Array frames;
    json::Object data;
    std::optional<json::Object> trap_summary;

    std::string finish(const char* error = nullptr) && {
        json::Value window = nullptr;
        if (timestamp_ns)
            window = json::Object{{"start_mono_ns", timestamp_ns}, {"end_mono_ns", timestamp_ns}};
        const char* status = error ? "unavailable" : missing.empty() ? "ok" : "partial";
        if (error) missing.push_back(json::Object{{"reason", error}});
        json::Object report{
            {"schema_version", 1},
            {"build_id", json_text(build_id)},
            {"status", status},
            {"coverage", json::Object{{"window", std::move(window)}, {"dropped", 0},
                                       {"missing", std::move(missing)}}},
            {"packet_kind", packet_kind},
            {"frames", std::move(frames)},
            {"data", std::move(data)},
        };
        if (error) report["reason"] = error;
        if (trap_summary) report["trap_summary"] = std::move(*trap_summary);
        std::string text;
        llvm::raw_string_ostream(text) << json::Value(std::move(report));
        return text;
    }
};

void promote_v1(const keel_crash_packet_t& packet, keel_crash_packet_v2_t& common) {
    common.domain_id = packet.domain_id;
    common.task_id = packet.task_id;
    common.thread_id = packet.thread_id;
    common.carrier_kind = packet.carrier_kind;
    common.frame_count = packet.frame_count;
    common.timestamp_ns = packet.timestamp_ns;
    common.module_base = packet.module_base;
    std::memcpy(common.kind, packet.kind, sizeof(common.kind));
    std::memcpy(common.message, packet.message, sizeof(common.message));
    for (uint32_t i = 0; i < packet.frame_count; ++i) common.frames[i].pc = packet.frames[i];
}

enum class PacketKind { CrashV1, CrashV2, FatalTrap };

const char* read_packet(std::string_view path, Report& report, PacketKind& kind,
                        keel_fatal_trap_packet_v1_t& packet) {
    std::array<uint8_t, KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE + 1> wire{};
    std::ifstream input(fs::path(path), std::ios::binary);
    if (!input) return "packet_unreadable";
    input.read(reinterpret_cast<char*>(wire.data()), wire.size());
    if (input.bad()) return "packet_unreadable";
    const auto length = static_cast<size_t>(input.gcount());
    if (length < 4) return "truncated_packet";
    using llvm::support::endian::read32le;
    const auto magic = read32le(wire.data());
    if (magic != KEEL_CRASH_PACKET_MAGIC && magic != KEEL_FATAL_TRAP_MAGIC) return "unknown_magic";
    if (length < 8) return "truncated_packet";

    const auto version = read32le(wire.data() + 4);
    size_t expected;
    if (magic == KEEL_FATAL_TRAP_MAGIC && version == KEEL_FATAL_TRAP_VERSION) {
        kind = PacketKind::FatalTrap;
        report.packet_kind = "fatal_trap_v1";
        expected = KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE;
    } else if (magic == KEEL_CRASH_PACKET_MAGIC && version == KEEL_CRASH_PACKET_V2_VERSION) {
        kind = PacketKind::CrashV2;
        report.packet_kind = "crash_v2";
        expected = KEEL_CRASH_PACKET_V2_WIRE_SIZE;
    } else if (magic == KEEL_CRASH_PACKET_MAGIC && version == KEEL_CRASH_PACKET_VERSION) {
        kind = PacketKind::CrashV1;
        report.packet_kind = "crash_v1";
        expected = KEEL_CRASH_PACKET_WIRE_SIZE;
    } else {
        return "unsupported_version";
    }
    if (length < expected) return "truncated_packet";
    if (length > expected) return "unexpected_packet_size";
    if (llvm::crc32(llvm::ArrayRef(wire.data(), length - 4)) != read32le(wire.data() + length - 4))
        return "bad_crc32";

    switch (kind) {
        case PacketKind::CrashV1: {
            keel_crash_packet_t v1{};
            if (!keel_debug_packet_decode(&v1, wire.data(), length)) return "invalid_packet";
            promote_v1(v1, packet.crash);
            return nullptr;
        }
        case PacketKind::CrashV2:
            return keel_debug_packet_v2_decode(&packet.crash, wire.data(), length)
                ? nullptr : "invalid_packet";
        case PacketKind::FatalTrap:
            return keel_debug_fatal_trap_packet_decode(&packet, wire.data(), length)
                ? nullptr : "invalid_packet";
    }
    return "invalid_packet";
}

llvm::StringRef module_basename(llvm::StringRef name) {
    const auto slash = name.find_last_of("/\\");
    return slash == llvm::StringRef::npos ? name : name.drop_front(slash + 1);
}

fs::path dsym_object(const fs::path& bundle, const fs::path& filename) {
    return bundle / "Contents" / "Resources" / "DWARF" / filename;
}

std::vector<fs::path> symbol_candidates(const fs::path& store, llvm::StringRef module,
                                        llvm::ArrayRef<uint8_t> build_id) {
    if (store.empty()) return {};
    std::error_code error;
    if (!fs::is_directory(store, error)) return {store};
    auto bundle = store;
    while (bundle.has_relative_path() && !bundle.has_filename()) bundle = bundle.parent_path();
    if (bundle.extension() == ".dSYM") return {dsym_object(bundle, bundle.stem())};

    const auto id = llvm::toHex(build_id, /*LowerCase=*/true);
    std::vector<fs::path> paths;
    if (id.size() > 2) paths.push_back(store / ".build-id" / id.substr(0, 2) / (id.substr(2) + ".debug"));
    const auto name = module_basename(module);
    if (!name.empty() && name != "." && name != ".." && !name.contains(':')) {
        const auto filename = name.str();
        paths.push_back(dsym_object(store / (filename + ".dSYM"), filename));
        paths.push_back(store / (filename + ".debug"));
        paths.push_back(store / filename);
    }
    return paths;
}

llvm::ArrayRef<uint8_t> object_id(const ObjectFile& object) {
    if (const auto* macho = llvm::dyn_cast<llvm::object::MachOObjectFile>(&object)) return macho->getUuid();
    return llvm::object::getBuildID(&object);
}

struct SymbolImage {
    std::optional<llvm::object::OwningBinary<ObjectFile>> object;
    // Scope the symbolizer's filename cache to this verified image.
    llvm::symbolize::LLVMSymbolizer symbolizer;
    const char* reason = "symbol_file_missing";

    SymbolImage(const fs::path& store, const keel_debug_image_record_t& image) {
        if (!*image.build_id) {
            reason = "build_id_missing";
            return;
        }
        const auto build_id = llvm::object::parseBuildID(image.build_id);
        if (build_id.empty()) {
            reason = "invalid_build_id";
            return;
        }

        bool invalid = false, mismatch = false, no_debug = false;
        for (const auto& path : symbol_candidates(store, image.name, build_id)) {
            std::error_code error;
            if (!fs::is_regular_file(path, error)) continue;
            auto candidate = ObjectFile::createObjectFile(path.string());
            if (!candidate) {
                llvm::consumeError(candidate.takeError());
                invalid = true;
            } else if (object_id(*candidate->getBinary()) != llvm::ArrayRef<uint8_t>(build_id)) {
                mismatch = true;
            } else if (!candidate->getBinary()->hasDebugInfo()) {
                no_debug = true;
            } else {
                object.emplace(std::move(*candidate));
                reason = nullptr;
                return;
            }
        }
        if (no_debug) reason = "debug_info_missing";
        else if (mismatch) reason = "build_id_mismatch";
        else if (invalid) reason = "symbol_file_invalid";
    }

    const char* inline_chain(uint64_t address, json::Array& out) {
        if (!object) return reason;
        auto chain = symbolizer.symbolizeInlinedCode(*object->getBinary(), {address});
        if (!chain) {
            llvm::consumeError(chain.takeError());
            return "symbolization_failed";
        }
        bool has_line = false;
        for (uint32_t i = 0; i < chain->getNumberOfFrames(); ++i) {
            const auto& line = chain->getFrame(i);
            const bool has_function = line.FunctionName != llvm::DILineInfo::BadString;
            const bool has_file = line.FileName != llvm::DILineInfo::BadString;
            if (!has_function && !has_file) continue;
            has_line |= has_file && line.Line != 0;
            out.push_back(json::Object{
                {"function", has_function ? json_text(line.FunctionName) : json::Value(nullptr)},
                {"file", has_file ? json_text(line.FileName) : json::Value(nullptr)},
                {"line", line.Line},
                {"column", line.Column},
            });
        }
        return has_line ? nullptr : "source_location_missing";
    }
};

void decode_frames(Report& report, const keel_crash_packet_v2_t& packet, PacketKind kind,
                   const fs::path& store) {
    std::array<std::unique_ptr<SymbolImage>, KEEL_CRASH_MAX_IMAGES> symbols{};
    const llvm::StringRef signal(packet.kind);
    const bool interrupted_pc = kind == PacketKind::CrashV2 &&
        (signal == "SIGSEGV" || signal == "SIGBUS" || signal == "SIGILL" || signal == "SIGABRT");

    if (!packet.frame_count) report.missing.push_back(json::Object{{"reason", "pc_unavailable"}});
    for (uint32_t i = 0; i < packet.frame_count; ++i) {
        const auto& frame = packet.frames[i];
        const auto* end = packet.images + packet.image_count;
        const auto* image = std::find_if(packet.images, end, [&](const auto& candidate) {
            return frame.image_id != 0 && candidate.image_id == frame.image_id;
        });
        const bool has_image = image != end;
        json::Array chain;
        const char* reason;
        if (!has_image) {
            reason = kind == PacketKind::CrashV1 ? "build_id_missing" : "image_unavailable";
        } else if (frame.pc < image->base_addr || image->base_addr < image->slide ||
                   frame.rel_addr != frame.pc - image->base_addr ||
                   (image->size && frame.rel_addr >= image->size)) {
            reason = "invalid_relative_address";
        } else {
            auto& symbol = symbols[image - packet.images];
            if (!symbol) symbol = std::make_unique<SymbolImage>(store, *image);
            uint64_t address = frame.pc - image->slide;
            // Captured return PCs point past the call. The interrupted
            // register PC in a signal packet already addresses its instruction.
            if (!interrupted_pc && frame.rel_addr > 0) --address;
            reason = symbol->inline_chain(address, chain);
        }
        if (reason) {
            report.missing.push_back(json::Object{{"reason", reason}, {"frame_index", i},
                                                   {"image_id", frame.image_id}});
        }
        report.frames.push_back(json::Object{
            {"pc", frame.pc},
            {"rel_addr", kind == PacketKind::CrashV1 ? json::Value(nullptr) : json::Value(frame.rel_addr)},
            {"image_id", frame.image_id},
            {"module", has_image ? json_text(module_basename(image->name)) : json::Value(nullptr)},
            {"inline_chain", std::move(chain)},
        });
    }
}
}  // namespace

std::string decode_crash_packet_json(std::string_view packet_path, std::string_view symbols_dir) {
    Report report;
    PacketKind kind{};
    keel_fatal_trap_packet_v1_t packet{};
    if (const auto* error = read_packet(packet_path, report, kind, packet))
        return std::move(report).finish(error);

    const auto& crash = packet.crash;
    for (uint32_t i = 0; i < crash.image_count; ++i) {
        if (crash.images[i].flags & KEEL_DEBUG_IMAGE_MAIN) {
            report.build_id = crash.images[i].build_id;
            break;
        }
    }
    report.timestamp_ns = crash.timestamp_ns;
    report.data = json::Object{
        {"domain_id", crash.domain_id}, {"task_id", crash.task_id}, {"thread_id", crash.thread_id},
        {"carrier_kind", crash.carrier_kind}, {"module_base", crash.module_base},
        {"kind", json_text(crash.kind)}, {"message", json_text(crash.message)},
    };
    if (kind == PacketKind::FatalTrap) {
        const auto& summary = packet.summary;
        report.trap_summary.emplace(json::Object{
            {"trap_kind", summary.trap_kind},
            {"holding_shared_lock", summary.holding_shared_lock != 0},
            {"cleanup_depth", summary.cleanup_depth},
            {"cleanup_top_kind", summary.cleanup_top_kind},
            {"async_site_id", summary.async_site_id},
            {"flight_seq", summary.flight_seq},
            {"kind", json_text(crash.kind)},
            {"message", json_text(crash.message)},
        });
    }
    decode_frames(report, crash, kind, fs::path(symbols_dir));
    return std::move(report).finish();
}
std::string executable_build_id(std::string_view path) {
    auto object = ObjectFile::createObjectFile(llvm::StringRef(path));
    if (!object) {
        llvm::consumeError(object.takeError());
        return {};
    }
    return llvm::toHex(object_id(*object->getBinary()), /*LowerCase=*/true);
}

}  // namespace keel::codegen

extern "C" const char* keel_debug_decode_packet_json(const char* packet_path, const char* symbols_dir) {
    try {
        thread_local std::string result;
        result = keel::codegen::decode_crash_packet_json(packet_path ? packet_path : "",
                                                         symbols_dir ? symbols_dir : "");
        return result.c_str();
    } catch (...) {
        return R"({"build_id":"","coverage":{"dropped":0,"missing":[{"reason":"decoder_error"}],"window":null},"data":{},"frames":[],"packet_kind":"unknown","reason":"decoder_error","schema_version":1,"status":"unavailable"})";
    }
}
