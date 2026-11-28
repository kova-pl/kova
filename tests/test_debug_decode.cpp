#include "keel/build/global_cache.hpp"
#include "keel/codegen/debug_decode.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/kir/ir.hpp"
#include "keel/runtime/rt_core.h"
#include "keel/runtime/rt_debug.h"

#include <llvm/AsmParser/Parser.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/Object/BuildID.h>
#include <llvm/Object/MachO.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/JSON.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/SourceMgr.h>

#include <algorithm>
#include <array>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <optional>
#include <stdexcept>

namespace {
namespace fs = std::filesystem;
namespace json = llvm::json;
using keel::codegen::CodegenOptions;
using keel::codegen::KirSourceLocationTable;
using keel::codegen::LlvmBackend;
using keel::codegen::decode_crash_packet_json;

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

json::Value parse_report(llvm::StringRef text, const char* status, const char* packet_kind) {
    auto parsed = json::parse(text);
    if (!parsed) throw std::runtime_error(llvm::toString(parsed.takeError()));
    const auto* report = parsed->getAsObject();
    require(report && report->getInteger("schema_version") == 1 &&
            report->getString("status") == status && report->getString("packet_kind") == packet_kind &&
            report->getString("build_id") && report->getArray("frames") && report->getObject("data"),
            "invalid JSON envelope: " + text.str());
    const auto* coverage = report->getObject("coverage");
    require(coverage && coverage->get("window") && coverage->getInteger("dropped") &&
            coverage->getArray("missing"), "missing JSON coverage fields");
    return std::move(*parsed);
}

template <size_t Size>
void write_packet(const fs::path& path, const std::array<uint8_t, Size>& wire, size_t length = Size) {
    std::ofstream output(path, std::ios::binary);
    output.write(reinterpret_cast<const char*>(wire.data()), length);
    output.close();
    require(static_cast<bool>(output), "could not write crash packet");
}

void test_v1(const fs::path& directory) {
    keel_crash_packet_t packet{};
    packet.magic = KEEL_CRASH_PACKET_MAGIC;
    packet.version = KEEL_CRASH_PACKET_VERSION;
    packet.frame_count = 1;
    packet.frames[0] = 0x1234;
    packet.module_base = 0x1000;
    std::array<uint8_t, KEEL_CRASH_PACKET_WIRE_SIZE> wire{};
    require(keel_debug_packet_encode(&packet, wire.data(), wire.size()), "v1 encode failed");
    const auto path = directory / "legacy.kcp";
    write_packet(path, wire);
    const auto output = decode_crash_packet_json(path.string(), directory.string());
    const auto parsed = parse_report(output, "partial", "crash_v1");
    const auto& report = *parsed.getAsObject();
    const auto* frames = report.getArray("frames");
    require(frames->size() == 1, "v1 decoder lost its raw frame");
    const auto* frame = frames->front().getAsObject();
    const auto* chain = frame ? frame->getArray("inline_chain") : nullptr;
    require(report.getString("build_id") == "" && frame && frame->getInteger("pc") == 0x1234 &&
            chain && chain->empty() && output.contains("build_id_missing"),
            "v1 symbolization did not account for its absent build identity");
}

void test_invalid_packets(const fs::path& directory) {
    using Wire = std::array<uint8_t, KEEL_CRASH_PACKET_V2_WIRE_SIZE>;
    keel_crash_packet_v2_t packet{};
    packet.magic = KEEL_CRASH_PACKET_MAGIC;
    packet.version = KEEL_CRASH_PACKET_V2_VERSION;
    Wire valid{};
    require(keel_debug_packet_v2_encode(&packet, valid.data(), valid.size()), "v2 encode failed");
    const auto path = directory / "invalid.kcp";
    const auto assert_error = [&](const Wire& wire, size_t length, const char* reason, const char* kind) {
        write_packet(path, wire, length);
        const auto result = decode_crash_packet_json(path.string(), directory.string());
        const auto parsed = parse_report(result, "unavailable", kind);
        require(parsed.getAsObject()->getString("reason") == reason &&
                result == keel_debug_decode_packet_json(path.string().c_str(), directory.string().c_str()),
                "invalid packet did not produce deterministic error JSON: " + result);
    };
    auto corrupt = valid;
    corrupt[112] ^= 1;
    assert_error(corrupt, corrupt.size(), "bad_crc32", "crash_v2");
    assert_error(valid, valid.size() - 1, "truncated_packet", "crash_v2");
    corrupt = valid;
    corrupt[0] ^= 1;
    assert_error(corrupt, corrupt.size(), "unknown_magic", "unknown");
    parse_report(keel_debug_decode_packet_json(nullptr, nullptr), "unavailable", "unknown");
}

struct TestDirectory {
    fs::path path;

    TestDirectory() {
        llvm::SmallString<128> directory;
        const auto error = llvm::sys::fs::createUniqueDirectory(
            (fs::current_path() / "keel-debug-decode").string(), directory);
        require(!error, "could not create test output directory: " + error.message());
        path = directory.str().str();
    }

    ~TestDirectory() {
        std::error_code error;
        fs::remove_all(path, error);
    }
};

std::string nested_kir_for_sources(const std::string& workspace_file, const std::string& package_file) {
    return "KIR 2\nPACKAGE \"app\"\n; @file 0 \"" + workspace_file +
           "\"\n; @file 1 \"" + package_file + "\"\n" + R"(EXT keel_argc i64
; @loc 1 10 1
FN leaf i64 divisor:i64
; @loc 1 11 5
RET (bin / (int 42) (var divisor))
ENDFN
; @loc 1 20 1
FN middle i64 divisor:i64
; @loc 1 21 5
RET (call leaf (var divisor))
ENDFN
; @loc 0 30 1
FN main i64
; @loc 0 31 5
LET divisor i64 (bin - (call keel_argc) (int 1))
; @loc 0 32 5
RET (call middle (var divisor))
ENDFN
)";
}

std::string nested_kir(const fs::path& root) {
    return nested_kir_for_sources((root / "app" / "src" / "main.keel").generic_string(),
                                  (root / "dep" / "lib" / "calc.keel").generic_string());
}

void test_external_source_paths(const fs::path& root) {
    keel::build::PathVirtualizer paths;
    paths.add_mapping((root / "app").generic_string(), "/keel-ws/app");
    const CodegenOptions options{.opt_level = 3, .verify_llvm = true,
                                .release_symbols = CodegenOptions::ReleaseSymbols::LineTables,
                                .path_virtualizer = &paths};
    const auto emit = [&](const std::string& first, const std::string& second) {
        keel::kir::TypePool types;
        keel::ir::IrModule module;
        KirSourceLocationTable locations;
        std::string error, ir;
        require(keel::codegen::deserialize_kir_module(nested_kir_for_sources(first, second),
                                                     types, module, error, &locations), error);
        require(LlvmBackend{}.emit_llvm_ir(module, ir, error, options, &locations), error);
        constexpr std::string_view metadata = "DIFile(filename: \"util.keel\", directory: \"/keel-ext/";
        const auto first_file = ir.find(metadata);
        require(first_file != std::string::npos && ir.find(metadata, first_file + metadata.size()) != std::string::npos,
                "out-of-root sources sharing a basename were merged in the release line tables");
        require(!ir.contains(root.generic_string()) && !ir.contains("../"),
                "release line tables contain an unvirtualized out-of-root path");
        return ir;
    };
    require(emit("../dep-a/src/../util.keel", "../dep-b/util.keel") ==
                emit("../dep-a/util.keel", "../dep-b/util.keel"),
            "equivalent relative source paths produced different release metadata");
    emit((root / "dep-a" / "util.keel").generic_string(), (root / "dep-b" / "util.keel").generic_string());
}

std::string test_release_metadata(const fs::path& root, const fs::path& object) {
    const auto kir = nested_kir(root);
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    KirSourceLocationTable locations;
    std::string error, ir;
    require(keel::codegen::deserialize_kir_module(kir, types, module, error, &locations), error);

    keel::build::PathVirtualizer paths;
    paths.add_mapping((root / "app").generic_string(), "/keel-ws/app");
    paths.add_mapping((root / "dep").generic_string(), "/keel-pkg/calc@1.0-aabbccdd");
    const CodegenOptions options{.opt_level = 3, .verify_llvm = true,
                                .release_symbols = CodegenOptions::ReleaseSymbols::LineTables,
                                .path_virtualizer = &paths};
    LlvmBackend backend;
    require(backend.emit_llvm_ir(module, ir, error, options, &locations), error);
    require(ir.contains("emissionKind: LineTablesOnly") && ir.contains("inlinedAt:") &&
            ir.contains("directory: \"/keel-ws/app/src\"") &&
            ir.contains("directory: \"/keel-pkg/calc@1.0-aabbccdd/lib\"") &&
            !ir.contains(root.generic_string()) && !ir.contains("landingpad"),
            "optimized IR lost its virtual source paths, inline chain or line-table mode");

    llvm::LLVMContext context;
    llvm::SMDiagnostic diagnostic;
    const auto parsed = llvm::parseAssemblyString(ir, diagnostic, context);
    require(parsed && std::ranges::all_of(*parsed, [](const llvm::Function& function) {
        return function.hasFnAttribute(llvm::Attribute::NoUnwind);
    }), "optimized IR has a function without nounwind");

    require(backend.compile_object(module, object.string(), error, options, &locations), error);
    auto bytes = llvm::MemoryBuffer::getFile(object.string());
    require(static_cast<bool>(bytes), "could not read line-table object");
    return (*bytes)->getBuffer().str();
}

#if !defined(_WIN32)
struct CrashOutputEnvironment {
    std::optional<std::string> previous;

    CrashOutputEnvironment() {
        if (const char* value = std::getenv("KEEL_CRASH_OUT")) previous = value;
    }

    ~CrashOutputEnvironment() {
        if (previous) setenv("KEEL_CRASH_OUT", previous->c_str(), 1);
        else unsetenv("KEEL_CRASH_OUT");
    }

    void set(const fs::path& path) const {
        require(setenv("KEEL_CRASH_OUT", path.string().c_str(), 1) == 0,
                "could not configure trap packet output");
    }
};

fs::path release_sidecar_path(const fs::path& executable) {
#if defined(__APPLE__)
    return fs::path(executable.string() + ".dSYM") / "Contents" / "Resources" / "DWARF" /
           executable.filename();
#else
    return executable.string() + ".debug";
#endif
}

llvm::ArrayRef<uint8_t> binary_id(const llvm::object::ObjectFile& object) {
    if (const auto* macho = llvm::dyn_cast<llvm::object::MachOObjectFile>(&object)) return macho->getUuid();
    return llvm::object::getBuildID(&object);
}

fs::path test_release_sidecar(const fs::path& directory, const fs::path& object) {
    const auto executable = directory / "optimized";
    const CodegenOptions options{.opt_level = 3,
                                .release_symbols = CodegenOptions::ReleaseSymbols::LineTables};
    std::string error;
    require(LlvmBackend::link_executable(object.string(), executable.string(), error, {}, options), error);
    auto binary = llvm::object::ObjectFile::createObjectFile(executable.string());
    const auto sidecar_path = release_sidecar_path(executable);
    auto sidecar = llvm::object::ObjectFile::createObjectFile(sidecar_path.string());
    if (!binary) throw std::runtime_error(llvm::toString(binary.takeError()));
    if (!sidecar) throw std::runtime_error(llvm::toString(sidecar.takeError()));
    const auto& image = *binary->getBinary();
    const auto& debug = *sidecar->getBinary();
    require(!binary_id(image).empty() && binary_id(image) == binary_id(debug),
            "sidecar identity does not match its stripped executable");
    const auto has_debug = [](const llvm::object::ObjectFile& file) {
        return llvm::any_of(file.sections(), &llvm::object::SectionRef::isDebugSection);
    };
    require(!has_debug(image) && has_debug(debug),
            "line tables were not stripped into the sidecar");
    return executable;
}

void test_symbolization(const fs::path& executable) {
    const auto directory = executable.parent_path();
    const auto packet_path = directory / "controlled-trap.kcp";
    const CrashOutputEnvironment environment;
    environment.set(packet_path);
    std::string error;
    require(LlvmBackend::run_executable(executable.string(), error) == 101,
            "stripped executable failed to run its trap: " + error);

    auto bytes = llvm::MemoryBuffer::getFile(packet_path.string());
    require(static_cast<bool>(bytes), "optimized executable did not write its fatal trap packet");
    const auto wire = (*bytes)->getBuffer();
    keel_fatal_trap_packet_v1_t fatal{};
    require(keel_debug_fatal_trap_packet_decode(&fatal, reinterpret_cast<const uint8_t*>(wire.data()),
                                               wire.size()), "optimized executable's packet is invalid");
    require(fatal.crash.frame_count > 0 && fatal.summary.trap_kind == KEEL_TRAP_KIND_DIV_BY_ZERO,
            "optimized fixture did not capture its divide-by-zero trap");

    const auto trap = decode_crash_packet_json(packet_path.string(), directory.string());
    // Runtime/OS frames may lack line tables. The captured Keel call site is
    // required to resolve, along with its complete inline chain.
    auto decoded = json::parse(trap);
    if (!decoded) throw std::runtime_error(llvm::toString(decoded.takeError()));
    const auto* trap_report = decoded->getAsObject();
    require(trap_report && trap_report->getString("packet_kind") == "fatal_trap_v1" &&
            trap_report->getString("status") != "unavailable", "could not decode controlled trap: " + trap);
    const auto* summary = trap_report->getObject("trap_summary");
    require(summary && summary->getInteger("trap_kind") == KEEL_TRAP_KIND_DIV_BY_ZERO &&
            summary->getInteger("cleanup_depth") == 0 &&
            summary->getString("message") == "division by zero", "fatal trap JSON lost its summary: " + trap);

    // Encode just the captured Keel PC in v2 to exercise a fully resolved
    // packet and hold the captured PC constant for negative symbol lookups.
    auto crash = fatal.crash;
    crash.frame_count = 1;
    std::array<uint8_t, KEEL_CRASH_PACKET_V2_WIRE_SIZE> v2{};
    const auto crash_path = directory / "captured-pc.kcp";
    const auto save_v2 = [&] {
        require(keel_debug_packet_v2_encode(&crash, v2.data(), v2.size()), "v2 encode failed");
        write_packet(crash_path, v2);
    };
    save_v2();
    const auto good = decode_crash_packet_json(crash_path.string(), directory.string());
    const auto parsed = parse_report(good, "ok", "crash_v2");
    const auto& report = *parsed.getAsObject();
    const auto* frames = report.getArray("frames");
    require(frames->size() == 1, "decoded v2 packet lost its captured PC");
    const auto* frame = frames->front().getAsObject();
    const auto* chain = frame ? frame->getArray("inline_chain") : nullptr;
    require(chain && chain->size() >= 2, "captured optimized PC did not expand inline frames: " + good);
    const auto* leaf = chain->front().getAsObject();
    const auto* middle = (*chain)[1].getAsObject();
    require(leaf && leaf->getString("function") == "leaf" && leaf->getInteger("line") == 11 &&
            leaf->getString("file") == "/keel-pkg/calc@1.0-aabbccdd/lib/calc.keel" &&
            middle && middle->getString("function") == "middle" && middle->getInteger("line") == 21,
            "LLVM symbolization lost the inline source call sites: " + good);
    const auto* trap_frames = trap_report->getArray("frames");
    require(trap_frames && !trap_frames->empty() && trap_frames->front() == frames->front(),
            "controlled traps and v2 disagree on the captured inline chain");
    require(decode_crash_packet_json(crash_path.string(), release_sidecar_path(executable).string()) == good,
            "decoding against a direct sidecar did not match directory lookup");
    const auto bundle = executable.string() + ".dSYM";
#if !defined(__APPLE__)
    // The bundle lookup is format-agnostic and should also work with ELF.
    const auto bundle_object = fs::path(bundle) / "Contents" / "Resources" / "DWARF" / executable.filename();
    fs::create_directories(bundle_object.parent_path());
    fs::copy_file(release_sidecar_path(executable), bundle_object);
#endif
    require(decode_crash_packet_json(crash_path.string(), bundle) == good &&
            decode_crash_packet_json(crash_path.string(), bundle + "/") == good &&
            decode_crash_packet_json(crash_path.string(), bundle + "///") == good,
            "trailing separators changed decoding against the symbol bundle");

    const auto assert_partial = [&](const fs::path& symbols, const char* reason) {
        const auto text = decode_crash_packet_json(crash_path.string(), symbols.string());
        const auto partial = parse_report(text, "partial", "crash_v2");
        const auto* response = partial.getAsObject();
        const auto* missing = response->getObject("coverage")->getArray("missing");
        const auto* raw_frames = response->getArray("frames");
        require(missing->size() == 1 && raw_frames->size() == 1, "partial JSON lost frame coverage");
        const auto* entry = missing->front().getAsObject();
        const auto* raw_frame = raw_frames->front().getAsObject();
        const auto* raw_chain = raw_frame ? raw_frame->getArray("inline_chain") : nullptr;
        require(entry && entry->getString("reason") == reason && raw_chain && raw_chain->empty() &&
                text == decode_crash_packet_json(crash_path.string(), symbols.string()),
                "invalid symbol match did not produce deterministic partial JSON: " + text);
    };
    assert_partial(directory / "missing-symbols", "symbol_file_missing");
    for (uint32_t i = 0; i < crash.image_count; ++i) {
        auto& image = crash.images[i];
        if (image.image_id != crash.frames[0].image_id) continue;
        require(*image.build_id, "captured frame has no build ID");
        // Keep the sidecar's module name and change only the expected build ID.
        image.build_id[0] = image.build_id[0] == 'a' ? 'b' : 'a';
    }
    save_v2();
    assert_partial(directory, "build_id_mismatch");
}

void test_release_c_bridge(const fs::path& directory) {
    const auto output = directory / "from-c";
    const auto kir = nested_kir(directory / "checkout");
    require(keel_backend_link_kir_with_symbols(kir.c_str(), output.string().c_str(), nullptr, 2, 0,
                nullptr, 1, 0, KEEL_RELEASE_SYMBOLS_LINE_TABLES) == 0 &&
            fs::is_regular_file(release_sidecar_path(output)),
            "C bridge did not publish the -O2 release sidecar");
}

void test_release_capture_selection(const fs::path& directory) {
    const CrashOutputEnvironment environment;
    require(unsetenv("KEEL_CRASH_OUT") == 0, "could not clear crash output selection");
    const auto packet = directory / "capture-selection.kcp";
    const auto kir = nested_kir(directory / "checkout");
    const auto build = [&](const fs::path& path) {
        require(keel_backend_link_kir_ex(kir.c_str(), path.string().c_str(), nullptr, 3, 0,
                                        nullptr, 1, 0) == 0, "could not link optimized fixture");
        require(!fs::exists(release_sidecar_path(path)), "default release unexpectedly emitted a sidecar");
    };
    const auto compact = directory / "compact";
    build(compact);
    environment.set(packet);
    std::string error;
    require(LlvmBackend::run_executable(compact.string(), error) == 101 && !fs::exists(packet),
            "default release did not select the compact runtime");

    const auto capture = directory / "capture";
    build(capture);
    require(LlvmBackend::run_executable(capture.string(), error) == 101 &&
            fs::file_size(packet) == KEEL_FATAL_TRAP_PACKET_V1_WIRE_SIZE,
            "release crash capture without line tables did not write a trap packet");
}
#endif
}  // namespace

int main() {
    try {
        const TestDirectory work;
        test_v1(work.path);
        test_invalid_packets(work.path);
        const auto object = work.path / "optimized.o";
        const auto first = test_release_metadata(work.path / "checkout-a", object);
        const auto second = test_release_metadata(work.path / "checkout-b", work.path / "other.o");
        require(first == second, "optimized objects differ across virtualized worktrees");
        test_external_source_paths(work.path);
#if !defined(_WIN32)
        const auto executable = test_release_sidecar(work.path, object);
        test_symbolization(executable);
        test_release_c_bridge(work.path);
        test_release_capture_selection(work.path);
#endif
        std::cout << "Crash decoding, release line tables and sidecar tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
