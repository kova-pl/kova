#include "kir_instrumentation.hpp"

#include "keel/build/ephemeral_probe.hpp"
#include "keel/build/options.hpp"
#include "keel/codegen/debug_decode.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/common/target.hpp"
#include "keel/kir/ir.hpp"
#include "keel/common/json.hpp"

#include "keel/runtime/rt_types.h"

#include <algorithm>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>

namespace keel::codegen {

namespace fs = std::filesystem;

namespace {

std::string instrumentation_input(const fs::path& path) {
    std::ifstream file(path, std::ios::binary);
    if (!file) throw std::runtime_error("cannot open " + path.string());
    std::string bytes(std::istreambuf_iterator<char>(file), {});
    if (file.bad()) throw std::runtime_error("cannot read " + path.string());
    return bytes;
}

std::string instrumented_build_id(const std::string& executable) {
    auto id = executable_build_id(executable);
    return id.empty() ? "blake3:" + build::blake3_hex(instrumentation_input(executable)) : id;
}

build::ProbeScalar probe_scalar(const kir::TypePool& types, kir::SemTypeId id, bool& is_signed) {
    if (id == kir::kInvalidType) return build::ProbeScalar::unsupported;
    const auto* primitive = std::get_if<kir::PrimType>(&types.get(id).kind);
    if (!primitive) return build::ProbeScalar::unsupported;
    using Kind = kir::PrimType::Kind;
    switch (primitive->kind) {
    case Kind::Bool: return build::ProbeScalar::boolean;
    case Kind::U8: case Kind::U16: case Kind::U32: return build::ProbeScalar::integer;
    case Kind::I8: case Kind::I16: case Kind::I32: case Kind::I64: case Kind::ISize:
        is_signed = true;
        return build::ProbeScalar::integer;
    default: return build::ProbeScalar::unsupported;
    }
}

struct BoundProbeSymbol {
    build::ProbeCguSymbol metadata;
    std::unordered_map<std::string, codegen::ProbeArgument> arguments;
};

BoundProbeSymbol bind_probe_symbol(const ir::IrFunction& fn, const kir::TypePool& types,
                                   std::string target, const std::string& key,
                                   const common::Json::Array& declarations) {
    BoundProbeSymbol result{{std::move(target), fn.name, key, 0, {}}, {}};
    const auto field = [&](std::string name, kir::SemTypeId type, unsigned argument,
                           std::optional<unsigned> index, std::vector<build::ProbeFieldOrigin> origins = {}) {
        bool is_signed = false;
        const auto scalar = probe_scalar(types, type, is_signed);
        if (scalar == build::ProbeScalar::unsupported) return;
        result.metadata.fields.push_back({name, scalar, std::move(origins), false});
        result.arguments.emplace(std::move(name), codegen::ProbeArgument{argument, index, is_signed});
    };
    for (unsigned argument = 0; argument < fn.params.size(); ++argument) {
        const auto& parameter = fn.params[argument];
        if (parameter.type == kir::kInvalidType || parameter.borrowed || (argument == 0 && fn.borrow_mut_self)) continue;
        auto name = std::string_view(parameter.name);
        if (const auto suffix = name.rfind('.'); suffix != name.npos &&
            build::parse_cli_uint(name.substr(suffix + 1))) name = name.substr(0, suffix);
        field(std::string(name), parameter.type, argument, std::nullopt);
        const auto* structure = std::get_if<kir::StructTypeSem>(&types.get(parameter.type).kind);
        if (!structure || structure->transparent || structure->is_unique || structure->is_view) continue;
        const auto type = std::string_view(structure->name);
        const auto base = type.substr(0, type.find('$'));
        std::vector<std::string> owners;
        for (const auto& declaration : declarations) {
            if (declaration.at("kind").text() != "struct") continue;
            const auto name = declaration.at("name").text();
            const auto qualified = declaration.at("qualified_name").text();
            if (name != base && qualified != base && name != structure->generic_name) continue;
            const auto dot = qualified.rfind('.');
            const auto package = dot == std::string::npos ? std::string_view{} : std::string_view(qualified).substr(0, dot);
            if (structure->package_fingerprint.empty() || build::package_fingerprint(package) == structure->package_fingerprint)
                owners.push_back(qualified);
        }
        // KIR retains a package fingerprint even when the source package name
        // was omitted. An unbound aggregate has no trusted sensitivity mask.
        if (owners.empty()) continue;
        for (unsigned index = 0; index < structure->fields.size(); ++index) {
            const auto& member = structure->fields[index];
            std::vector<build::ProbeFieldOrigin> origins;
            for (const auto& owner : owners) origins.push_back({owner, index});
            field(member.name, member.type, argument, index, std::move(origins));
        }
    }
    return result;
}

}  // namespace

void link_observation_object(const char* kir, const char* output, const char* object, const char* libraries,
                             int opt, bool release, bool self_link, bool release_symbols, LinkageMode linkage,
                             bool use_mold, std::vector<CoroFrameEvidence>& frames, KirSourceLocationTable& locations) {
    kir::TypePool types;
    ir::IrModule module;
    codegen::KirModuleContracts contracts;
    std::string error;
    if (!codegen::deserialize_kir_module(kir, types, module, error, &locations, &contracts))
        throw std::runtime_error(error);
    auto link = self_link ? codegen::LlvmBackend::bootstrap_link_libraries() : std::vector<std::string>{};
    std::istringstream requested(libraries);
    for (std::string library; std::getline(requested, library);)
        if (!library.empty()) link.push_back(std::move(library));
#if defined(__linux__)
    link.emplace_back(use_mold ? "-Wl,--build-id" : "--build-id");
#endif
    codegen::LlvmBackend backend;
    const codegen::CodegenOptions codegen_options{.release_opt = release,
        .opt_level = opt, .verify_llvm = true,
        .contracts = &contracts, .release_symbols = release_symbols ? codegen::CodegenOptions::ReleaseSymbols::LineTables :
            codegen::CodegenOptions::ReleaseSymbols::None, .coro_frame_evidence = &frames,
        .linkage = self_link ? codegen::LinkageMode::Static : linkage,
        .use_mold = use_mold};
    if (!backend.compile_object(module, object, error, codegen_options, &locations) ||
        !codegen::LlvmBackend::link_executable(object, output, error, link, codegen_options))
        throw std::runtime_error(error);
}

int check_observation_lock(std::string_view text, std::string_view snapshot,
                           const build::ObsManifest& manifest, std::string_view opt) {
    auto lock = build::KeelPerfLock::from_json(text);
    for (auto& rule : lock.frame_budgets) {
        build::TargetTriple target;
        if (!build::TargetTriple::parse(rule.target, target) || target.abi != "gnu") continue;
        if (target.arch == "arm64") target.arch = "aarch64";
        if (target.os.starts_with("darwin") || target.os.starts_with("macosx")) target.os = "macos";
        if (target.arch == native_target_arch && target.os == native_target_os) rule.target = manifest.target;
    }
    bool passed = true;
    for (const auto& effect : lock.check_effects(snapshot)) {
        if (effect.passed()) continue;
        std::cerr << "perf-lock: " << effect.symbol << " " << effect.effect << ": "
                  << (effect.observed ? "forbidden effect" : "missing semantic evidence") << '\n';
        passed = false;
    }
    for (const auto& frame : lock.check_frames(manifest, manifest.target, opt)) {
        if (frame.passed) continue;
        std::cerr << "perf-lock: " << frame.symbol << ": " << frame.status;
        if (frame.coro_frame_bytes) std::cerr << " (" << *frame.coro_frame_bytes << " B)";
        std::cerr << '\n';
        passed = false;
    }
    return passed ? 0 : 1;
}

ProbeLinkResult link_probe_kir(const fs::path& root, const std::string& snapshot,
                              std::size_t input_count, const char* input, const char* kir, const char* text,
                              const char* libraries, const std::string& compiler, std::string_view coro_mode,
                              const std::string& executable, const std::string& object) {
    try {
        const auto spec = build::parse_ephemeral_probe(text);
        if (!spec)
            return {.status = 2, .failure = "denied", .data = R"({"reason":"invalid probe specification"})"};
        if (input_count != 1) throw std::runtime_error("specify a single probe fixture source file");
        const auto semantic = common::JsonReader(snapshot).read();
        const auto& declarations = semantic.at("symbols").items();
        const auto declaration = std::ranges::find_if(declarations, [&](const auto& item) {
            return item.at("kind").text() == "fn" && item.at("qualified_name").text() == spec->target();
        });
        kir::TypePool types;
        ir::IrModule module;
        codegen::KirSourceLocationTable locations;
        codegen::KirModuleContracts contracts;
        std::string error;
        if (!codegen::deserialize_kir_module(kir, types, module, error, &locations, &contracts))
            throw std::runtime_error(error);
        const auto key = build::blake3_hex(kir);
        std::vector<BoundProbeSymbol> bound;
        std::vector<build::ProbeCguSymbol> symbols;
        if (declaration != declarations.end()) {
            const auto name = declaration->at("name").text();
            const auto file = fs::weakly_canonical(fs::path(input).parent_path() / declaration->at("file").text());
            const auto line = declaration->at("line").number<uint32_t>().value_or(0);
            for (const auto& fn : module.functions) {
                if (fn.is_extern || fn.from_metadata) continue;
                const auto loc = locations.functions.find(fn.name);
                if (loc == locations.functions.end() ||
                    fs::weakly_canonical(fs::path(input).parent_path() / loc->second.file) != file) continue;
                const bool same_name = fn.name == name || fn.name == spec->target();
                if (!same_name && loc->second.first.line != line) continue;
                bound.push_back(bind_probe_symbol(fn, types, spec->target(), key, declarations));
                symbols.push_back(bound.back().metadata);
            }
        }
        const auto resolution = build::resolve_ephemeral_probe(*spec, snapshot, symbols);
        auto toolchain = codegen::executable_build_id(compiler);
        if (toolchain.empty()) toolchain = build::blake3_hex(instrumentation_input(compiler));
        toolchain += coro_mode;
        const auto shadow = build::plan_ephemeral_probe_shadow(root, resolution, 1, toolchain);
        if (!shadow) {
            const auto status = resolution.status() == build::ProbeStatus::denied ? "denied" : "unavailable";
            return {.status = 1, .failure = status, .data = resolution.json()};
        }

        const codegen::EphemeralProbeOptions probe{shadow->site().symbol, &*spec, std::move(bound.front().arguments)};
        const codegen::CodegenOptions options{.opt_level = 0, .enable_cgu_cache = false, .verify_llvm = true,
            .contracts = &contracts, .ephemeral_probe = &probe};
        if (!fs::is_regular_file(shadow->object_path())) {
            codegen::LlvmBackend backend;
            if (!backend.compile_object(module, object, error, options, &locations)) throw std::runtime_error(error);
            if (!shadow->store_object(instrumentation_input(object))) throw std::runtime_error("cannot publish the local shadow CGU");
        }
        std::vector<std::string> link;
        std::istringstream requested(libraries);
        for (std::string library; std::getline(requested, library);)
            if (!library.empty()) link.push_back(std::move(library));
#if defined(__linux__)
        link.emplace_back("--build-id");
#endif
        if (!codegen::LlvmBackend::link_executable(shadow->object_path().string(), executable, error, link, options))
            throw std::runtime_error(error);
        return {.build_id = instrumented_build_id(executable), .max_hits = spec->max_hits(),
                .fields = static_cast<unsigned>(spec->capture().size())};
    } catch (const std::exception& error) {
        return {.status = 1, .failure = "unavailable", .data = "{\"reason\":" + build::obs_detail::quote(error.what()) + "}"};
    }
}

extern "C" int64_t keel_backend_link_observed(const char* kir, const char* output, const char* object,
    const char* libraries, int64_t opt, int64_t release, int64_t self_link, int64_t line_tables,
    const char* linkage, const char* linker, int64_t fields) {
    const auto mode = build::parse_linkage_mode(linkage);
    const auto selected = build::parse_native_linker(linker);
    if (!mode || !selected || !build::valid_opt_level(opt)) return 2;
    try {
        std::vector<CoroFrameEvidence> frames;
        KirSourceLocationTable locations;
        link_observation_object(kir, output, object, libraries, static_cast<int>(opt), release != 0, self_link != 0,
                                line_tables != 0, *mode, *selected == build::NativeLinker::Mold, frames, locations);
        const auto push = [fields](const std::string& value) {
            if (keel_svec_push(fields, value.c_str()) < 0) throw std::bad_alloc();
        };
        push(instrumented_build_id(output));
        push(std::string(native_target_arch) + "-" + std::string(native_target_os));
        for (const auto& frame : frames) {
            const auto loc = locations.functions.find(frame.symbol);
            push(frame.symbol);
            push(frame.generic_specialization);
            push(frame.frame_bytes ? std::to_string(*frame.frame_bytes) : "null");
            push(frame.stackful_fallback ? "true" : "false");
            push(loc == locations.functions.end() ? "" : loc->second.file);
            push(loc == locations.functions.end() ? "0" : std::to_string(loc->second.first.line));
        }
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_backend_check_observation_lock(const char* lock, const char* snapshot,
    const char* manifest, const char* opt) {
    try {
        return check_observation_lock(lock, snapshot, build::ObsManifest::from_json(manifest), opt);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" int64_t keel_backend_link_probe(const char* root, const char* snapshot, int64_t count,
    const char* input, const char* kir, const char* spec, const char* libraries, const char* compiler,
    const char* coro_mode, const char* executable, const char* object, int64_t fields) {
    const auto result = link_probe_kir(root, snapshot, count, input, kir, spec, libraries, compiler,
                                       coro_mode, executable, object);
    const auto push = [fields](const std::string& value) { return keel_svec_push(fields, value.c_str()) >= 0; };
    if (result.status) {
        if (!push(result.failure) || !push(result.data)) return 1;
    } else if (!push(result.build_id) || !push(std::to_string(result.max_hits)) || !push(std::to_string(result.fields))) {
        return 1;
    }
    return result.status;
}

}  // namespace keel::codegen
