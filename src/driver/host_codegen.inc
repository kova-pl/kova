// Included by the legacy driver and compiled as a backend adapter for the host driver.
namespace host_detail {

std::optional<std::string_view> canonical_coro_mode(std::string_view name) {
    const auto mode = codegen::parse_coro_mode(name);
    if (!mode) return std::nullopt;
    return codegen::coro_mode_name(*mode);
}

std::string backend_executable_directory() {
    return codegen::LlvmBackend::executable_directory();
}

std::optional<uint64_t> wasm_gzip_size(std::string_view bytes) {
    return codegen::measure_gzip_size(bytes);
}

WasmBaseInputs::WasmBaseInputs(std::string_view triple) : target(triple) {
    core = codegen::wasm_runtime_pack(triple, "micro", true);
    modular = !core.empty();
    if (!modular) core = codegen::wasm_runtime_library(triple);
    if (core.empty()) throw std::runtime_error("missing WASM runtime archive for " + target);
#if defined(KEEL_DRIVER_LEGACY_CODEGEN)
    constexpr auto abi_version = "keel-wasm-abi.v9\n";
#else
    // Stage-1-only standard packs have a different set of exported symbols.
    constexpr auto abi_version = "keel-wasm-abi.v10\n";
#endif
    auto material = abi_version + target + "\n" + (modular ? "modular\n" : "legacy\n");
    material += build::blake3_hex(read_wasm_input(core));
    if (modular) {
        for (const auto pack : {"gc", "collections", "bytes", "err", "json", "debug"}) {
            auto archive = codegen::wasm_runtime_pack(triple, pack, true);
            if (archive.empty()) continue;
            material += std::string(pack) + build::blake3_hex(read_wasm_input(archive));
            archives.emplace(pack, std::move(archive));
        }
    }
    abi = build::blake3_hex(material);
}

build::WasmPackage WasmBaseInputs::runtime(std::string_view name) const {
    const auto fingerprint = name == build::WasmChunkPlan::runtime ? abi : build::blake3_hex(abi + std::string(name));
    return {std::string(name), fingerprint, {{"abi", fingerprint}}, {}, {}};
}

const build::WasmPackage& WasmBaseInputs::standard_package(const std::string& name) {
    if (const auto found = standard.find(name); found != standard.end()) return found->second;
    build::WasmPackage package{.name = name};
    const auto entry = wasm_standard_source(name);
    for (const auto& file : fs::directory_iterator(entry.parent_path())) {
        if (!file.is_regular_file() || file.path().extension() != ".keel") continue;
        const auto source = read_wasm_input(file.path());
        package.sources.emplace(file.path().filename().string(), source);
        // Bundled package files declare their external dependencies as std imports.
        std::istringstream lines(source);
        for (std::string line; std::getline(lines, line);) {
            if (!line.starts_with("import std.")) continue;
            auto dependency = line.substr(7, line.find_first_of(" {\t", 7) - 7);
            if (dependency.ends_with('.')) dependency.pop_back();
            if (dependency == wasm_core_package) dependency = build::WasmChunkPlan::std_core;
            if (dependency != name && build::is_wasm_standard_package(dependency))
                package.eager_imports.push_back(std::move(dependency));
        }
    }
    std::ranges::sort(package.eager_imports);
    const auto unique = std::ranges::unique(package.eager_imports);
    package.eager_imports.erase(unique.begin(), unique.end());
    std::vector<std::string> imports;
    for (const auto& dep : package.eager_imports)
        imports.push_back(standard_package(dep).semantic_fingerprint);
    package.semantic_fingerprint = build::WasmChunkPlanner::chunk_key(
        abi, build::opt_min_size, package.sources, std::move(imports));
    return standard.emplace(name, std::move(package)).first->second;
}

void WasmBaseInputs::add_standard(const std::string& name, std::map<std::string, build::WasmPackage>& inputs) {
    if (inputs.contains(name)) return;
    const auto& package = standard_package(name);
    inputs.emplace(name, package);
    for (const auto& dependency : package.eager_imports) add_standard(dependency, inputs);
}

void emit_wasm_chunks(const build::WasmChunkPlan& plan, const fs::path& destination,
                      const fs::path& project_root,
                      const build::WasmChunkCompiler& compile, bool app_only,
                      build::WasmStaticManifest* manifest) {
    const auto zones = build::resolve_cache_zones(project_root);
    build::ActionCache global(zones.hot_exec);
    build::ActionCache local(zones.local_cache / "wasm");
    const bool trace = std::getenv("KEEL_DEBUG_WASM_CACHE") != nullptr;
    for (const auto& package : plan.materialized_order()) {
        const auto& chunk = plan.chunks.at(package);
        auto& cache = chunk.layer == build::WasmLayer::L2 ? local : global;
        std::string digest, error, bytes;
        const auto hits = cache.metrics().hits;
        if (!cache.run_wasm_chunk(chunk, compile, digest, error)) throw std::runtime_error(error);
        if (trace)
            std::cerr << "[wasm-cache] " << (cache.metrics().hits > hits ? "hit " : "miss ") << package << '\n';
        if (!cache.read_blob(digest, bytes) || !write_atomic(destination / chunk.url, bytes))
            throw std::runtime_error("cannot materialize WASM chunk `" + chunk.url + "`");
        if (manifest) {
            const auto sha256 = common::sha256_hex(bytes);
            manifest->packages.emplace(package, build::WasmStaticPackage{
                chunk.logical_id, chunk.package.semantic_fingerprint, chunk.key, chunk.url,
                sha256, build::WasmStaticManifest::sri(sha256), chunk.preload,
            });
        }
    }
    if (!app_only) {
        const auto loader = fs::path(keel_backend_source_root()) / "std/wasm/loader";
        for (const auto* file : {"keel-loader.mjs", "keel-wasm-host.mjs"}) {
            if (!write_atomic(destination / file, read_wasm_input(loader / file)))
                throw std::runtime_error("cannot write WASM loader file `" + std::string(file) + "`");
        }
    }
    if (manifest) {
        if (!write_atomic(destination / "keel-base-manifest.json", manifest->json()))
            throw std::runtime_error("cannot write keel-base-manifest.json");
    } else if (!write_atomic(destination / "importmap.json", plan.importmap_json())) {
        throw std::runtime_error("cannot write WASM importmap.json");
    }
}

bool wasm_stage1_package_function(std::string_view name) {
    // Generic Keel bodies depend on the application's type arguments.
    if (name.starts_with("$method.")) name.remove_prefix(8);
    else if (name.starts_with("$impl.")) name.remove_prefix(6);
    else if (name.starts_with('$')) return false;
    auto suffix = name.find('$');
    return suffix == std::string_view::npos || name.substr(suffix) == "$place" || name.substr(suffix) == "$mut";
}

bool link_wasm_base_chunk(const WasmBaseInputs& base, [[maybe_unused]] const build::WasmChunkPlan& plan,
                          const build::WasmChunk& chunk, const ScratchDirectory& scratch,
                          std::string& bytes, std::string& error) {
    const auto& name = chunk.package.name;
    codegen::WasmChunkLinkage linkage{.package = name};
    codegen::KirModuleContracts contracts{.wasm_chunk = &linkage};
    const codegen::CodegenOptions options{
        .opt_level = build::opt_min_size,
        .verify_llvm = true,
        .coro_mode = codegen::CoroMode::Stackless,
        .shared_library = true,
        .target_triple = base.target,
        .contracts = &contracts,
    };
    const auto object = (scratch.path / "base.o").string();
    const auto output = (scratch.path / "base.wasm").string();
    std::vector<std::string> objects, libraries;
    if (chunk.layer == build::WasmLayer::L0) {
        if (name == build::WasmChunkPlan::runtime && !base.modular) {
            libraries = {"--export-all", "--whole-archive", base.core};
        } else {
            const auto& archive = name == build::WasmChunkPlan::runtime ? base.core : base.archives.at(name.substr(8));
            libraries.push_back("--export-dynamic");
            if (!codegen::append_wasm_archive_exports(archive, libraries, error)) return false;
        }
    } else {
        const auto entry = wasm_standard_source(name);
        codegen::LlvmBackend backend;
#if defined(KEEL_DRIVER_LEGACY_CODEGEN)
        if (!needs_stage1_wasm_frontend(name)) {
            SemanticQueryOptions query;
            query.config = semantic_config();
            query.config.target_os = "unknown";
            query.config.target_arch = "wasm32";
            query.config.pointer_width = 32;
            query.target_triple = base.target;
            SemanticQuerySession session;
            const auto [snapshot, result] = session.analyze(entry.string(), std::move(query));
            if (!result->semantics || result->diagnostics.has_errors()) {
                error = "cannot compile bundled `" + name + "` for Wasm";
                if (!result->program.sources.empty())
                    emit_diagnostics(result->program, *result->program.sources.front(), result->diagnostics, false, std::cerr);
                return false;
            }
            auto semantics = *result->semantics;
            // The immutable ABI also includes entries used when callers pass mutable places.
            const auto add_place_entry = [&](const FnDecl& fn, const std::string& symbol) {
                if (fn.is_pub && !fn.is_extern && std::ranges::any_of(fn.params, [](const auto& param) {
                        return param.is_mut && !param.is_move && !param.is_own;
                    })) semantics.place_functions.insert(symbol);
            };
            std::unordered_set<std::string> instances;
            for (const auto& mono : semantics.mono_fns) {
                if (std::ranges::any_of(mono.type_subst, [](const auto& item) { return item.first != "Self"; }))
                    instances.insert(mono.mangled_name);
                else if (mono.ast_fn)
                    add_place_entry(*mono.ast_fn, mono.mangled_name);
            }
            for (const auto id : result->program.merged_file.decls)
                if (const auto* fn = std::get_if<FnDecl>(&result->program.ast.decls.get(id.index).kind))
                    add_place_entry(*fn, fn->name);
            const auto module = ir::Lowerer(result->program.ast, semantics).lower(result->program.merged_file);
            for (const auto& fn : module.functions) {
                if (fn.is_extern || (base.archives.contains("gc") && wasm_gc_method(fn.name))) continue;
                const auto owner = fn.package_name == wasm_core_package ?
                    std::string(build::WasmChunkPlan::std_core) : fn.package_name;
                const auto symbol_name = std::string_view(fn.name).ends_with(".$place")
                    ? fn.name.substr(0, fn.name.size() - 7) : fn.name;
                const auto* symbol = semantics.symbols.lookup_fn(symbol_name);
                if (!symbol || !symbol->is_pub || instances.contains(symbol_name)) continue;
                if (name == owner) linkage.exports.insert(fn.name);
                else if (const auto found = plan.chunks.find(owner); found != plan.chunks.end())
                    linkage.imports.emplace(fn.name, found->second.logical_id);
            }
            if (!backend.compile_object(module, object, error, options)) return false;
            objects.push_back(object);
        }

#endif

        const auto compiler = wasm_stage1_compiler();
        const auto source = entry.string();
        const auto kir_path = scratch.path / "base.kir";
        const auto emit = "--emit-kir=" + kir_path.string();
        const auto target = "--target=" + base.target;
        const char* args[]{"check", source.c_str(), target.c_str(), emit.c_str()};
        if (keel_backend_run(compiler.c_str(), args, std::size(args)) != 0) {
            error = "cannot compile bundled `" + name + "` with the Stage-1 frontend";
            return false;
        }
        kir::TypePool types;
        ir::IrModule module;
        codegen::KirSourceLocationTable locations;
        if (!codegen::deserialize_kir_module(read_wasm_input(kir_path), types, module, error, &locations))
            return false;
        linkage.exports.clear();
        linkage.imports.clear();
        linkage.stage1_abi = true;
        for (const auto& fn : module.functions) {
            if (fn.is_extern || !wasm_stage1_package_function(fn.name) ||
                (base.archives.contains("gc") && wasm_gc_method(fn.name))) continue;
            const auto location = locations.functions.find(fn.name);
            if (location != locations.functions.end() && location->second.is_pub &&
                chunk.package.sources.contains(location->second.file))
                linkage.exports.insert(fn.name);
        }
        const auto stage1_object = (scratch.path / "base-stage1.o").string();
        if (!backend.compile_object(module, stage1_object, error, options)) return false;
        objects.push_back(stage1_object);
        const auto archive = base.archives.find(std::string(wasm_helper_pack(name)));
        if (archive != base.archives.end() && !codegen::append_wasm_archive_exports(archive->second, libraries, error))
            return false;
    }
    if (!codegen::LlvmBackend::link_wasm(objects, output, error, options, libraries)) return false;
    bytes = read_wasm_input(output);
    return true;
}

struct WasmChunkSymbols {
    std::unordered_map<std::string, std::string> owners;
    std::unordered_set<std::string> published;
    std::map<std::string, std::set<std::string>> relocated_definitions;
    bool stage1_abi = false;
};

void build_wasm_trace(const ir::IrModule& program, build::WasmTraceSymbols& symbols,
                      const Options& opts, codegen::CodegenOptions codegen_options,
                      const codegen::KirSourceLocationTable* locations = nullptr,
                      std::string_view keep_object = {}) {
    const auto output = opts.output_specified ? fs::path(opts.output_path) : fs::path("a.wasm");
    const auto trace_library = codegen::wasm_runtime_pack(opts.target_triple, "trace", false);
    if (trace_library.empty()) throw std::runtime_error("WASM trace runtime archive is unavailable");
    const ScratchDirectory scratch(build::current_cache_zones().scratch, "keel-wasm-trace-");
    const auto object = (scratch.path / "trace.o").string();
    const auto baseline = (scratch.path / "baseline.wasm").string();
    auto libraries = opts.extra_libs;
    codegen::append_wasm_runtime_libraries(opts.target_triple, libraries);
    symbols.target = opts.target_triple;
    std::ranges::sort(symbols.functions, {}, &build::WasmTraceFunction::name);
    if (symbols.functions.size() > 65536) throw std::runtime_error("WASM trace supports up to 65536 functions");
    for (auto& fn : symbols.functions) {
        const auto package = std::ranges::find(symbols.packages, fn.package, &build::WasmTracePackage::name);
        if (package != symbols.packages.end()) fn.layer = package->layer;
    }
    codegen_options.wasm_trace = &symbols;
    codegen::LlvmBackend backend;
    std::string error;
    if (!backend.compile_object(program, object, error, codegen_options, locations) ||
        !codegen::measure_wasm_trace_functions(object, symbols, error) ||
        !backend.link_wasm({object}, baseline, error, codegen_options, libraries)) throw std::runtime_error(error);
    const auto baseline_bytes = read_wasm_input(baseline);
    symbols.monolithic_app_bytes = baseline_bytes.size();
    symbols.monolithic_wasm_gzip_bytes = codegen::measure_gzip_size(baseline_bytes);
    for (auto& package : symbols.packages) {
        if (package.raw_bytes != 0) continue;
        for (const auto& fn : symbols.functions)
            if (fn.package == package.name) package.raw_bytes += fn.raw_bytes;
    }
    codegen_options.instrument_wasm_trace = true;
    libraries.push_back(trace_library);
    const auto traced_object = keep_object.empty() ? object : std::string(keep_object);
    if (!backend.compile_object(program, traced_object, error, codegen_options, locations) ||
        !backend.link_wasm({traced_object}, output.string(), error, codegen_options, libraries))
        throw std::runtime_error(error);
    symbols.build_id = symbols.fingerprint(build::blake3_hex(read_wasm_input(output)));
    if (!write_atomic(output.string() + ".symbols.json", symbols.json()))
        throw std::runtime_error("cannot write WASM trace symbols");
}

std::unordered_map<std::string, std::string> prepare_wasm_chunk_abi(
    build::WasmChunkPlan& plan, const ir::IrModule& program,
    const WasmChunkSymbols& symbols, codegen::KirModuleContracts& effects) {
    std::unordered_map<std::string, std::string> lazy_modules;
    std::unordered_set<std::string> routes;
    for (const auto& [_, chunk] : plan.chunks)
        routes.insert(chunk.package.lazy_imports.begin(), chunk.package.lazy_imports.end());
    for (const auto& [name, owner] : symbols.owners) {
        if (routes.contains(owner)) lazy_modules.emplace(name, plan.chunks.at(owner).logical_id);
    }
    if (!routes.empty()) {
        const codegen::WasmChunkLinkage whole{
            .package = plan.entry, .lazy_modules = &lazy_modules, .stage1_abi = symbols.stage1_abi,
        };
        effects.wasm_chunk = &whole;
        std::string error;
        if (!codegen::infer_wasm_chunk_effects(program, wasm32_target_triple, effects, error))
            throw std::runtime_error(error);
        effects.wasm_chunk = nullptr;
    }

    std::map<std::string, std::vector<std::string>> poll_exports;
    for (const auto& [name, owner] : symbols.owners) {
        const auto effect = effects.may_suspend.find(name);
        if (effect != effects.may_suspend.end() && effect->second && symbols.published.contains(name))
            poll_exports[owner].push_back(name);
    }
    // A private edit can change a reachable export's ABI. Key the generated
    // artifact on the poll symbols while keeping logical IDs tied to declarations.
    for (auto& [name, chunk] : plan.chunks) {
        if (chunk.is_base() || poll_exports.empty()) continue;
        std::map<std::string, std::string> abi;
        std::set<std::string> seen;
        std::vector<std::string> pending{name};
        if (const auto relocated = symbols.relocated_definitions.find(name);
            relocated != symbols.relocated_definitions.end())
            pending.insert(pending.end(), relocated->second.begin(), relocated->second.end());
        while (!pending.empty()) {
            const auto provider = std::move(pending.back());
            pending.pop_back();
            if (!seen.insert(provider).second) continue;
            const auto& dependency = plan.chunks.at(provider);
            if (const auto exports = poll_exports.find(provider); exports != poll_exports.end()) {
                for (const auto& symbol : exports->second)
                    abi.emplace("poll:" + symbol, dependency.logical_id);
            }
            pending.insert(pending.end(), dependency.dependencies.begin(), dependency.dependencies.end());
            pending.insert(pending.end(), dependency.package.lazy_imports.begin(), dependency.package.lazy_imports.end());
        }
        if (abi.empty()) continue;
        abi.emplace("chunk", chunk.key);
        chunk.key = build::WasmChunkPlanner::chunk_key(plan.target_abi_fingerprint,
            chunk.optimization(plan.opt_level), abi, {});
        chunk.url.replace(chunk.url.find('.') + 1, 16, chunk.key.substr(0, 16));
    }
    return lazy_modules;
}

void build_wasm_program(build::WasmChunkPlan& plan, const ir::IrModule& program,
                        const WasmChunkSymbols& symbols, const fs::path& destination, const fs::path& root,
                        const WasmBaseInputs& base, const Options& opts, codegen::KirModuleContracts effects = {}) {
    const ScratchDirectory scratch(build::current_cache_zones().scratch, "keel-wasm-");
    const auto lazy_modules = prepare_wasm_chunk_abi(plan, program, symbols, effects);
    emit_wasm_chunks(plan, destination, root, [&](const build::WasmChunk& chunk,
                                                  std::string& bytes, std::string& error) {
        if (chunk.is_base()) return link_wasm_base_chunk(base, plan, chunk, scratch, bytes, error);
        codegen::WasmChunkLinkage linkage{
            .package = chunk.package.name, .lazy_modules = &lazy_modules, .stage1_abi = symbols.stage1_abi,
        };
        auto contracts = effects;
        contracts.wasm_chunk = &linkage;
        const codegen::CodegenOptions options{
            .opt_level = plan.opt_level,
            .verify_llvm = true,
            .coro_mode = codegen::CoroMode::Stackless,
            .shared_library = true,
            .target_triple = base.target,
            .wasm_debug = opts.wasm_debug,
            .contracts = &contracts,
        };
        const auto object = (scratch.path / "chunk.o").string();
        const auto output = (scratch.path / "chunk.wasm").string();
        const auto relocated = symbols.relocated_definitions.find(chunk.package.name);
        for (const auto& [name, owner] : symbols.owners) {
            const bool published = symbols.published.contains(name);
            if (owner == chunk.package.name) {
                if (name == "main" || published) linkage.exports.insert(name);
            } else if (const auto it = plan.chunks.find(owner); it != plan.chunks.end()) {
                // Relocated bodies may call private helpers in their definition package.
                if (!published && (it->second.is_base() ||
                    (relocated != symbols.relocated_definitions.end() && relocated->second.contains(owner))))
                    continue;
                const auto& id = it->second.logical_id;
                linkage.imports.emplace(name, lazy_modules.contains(name) ? "keel:lazy/" + id : id);
            }
        }
        codegen::LlvmBackend backend;
        if (!backend.compile_object(program, object, error, options)) return false;
        if (!codegen::LlvmBackend::link_wasm({object}, output, error, options)) return false;
        bytes = read_wasm_input(output);
        return true;
    }, !opts.wasm_static_manifest.empty());
}
// The Stage-1 snapshot describes the same inputs as KIR, including the resolved import paths.
int execute_wasm_stage1(const Options& opts, const SourceOverlay* overlay,
                        const ProjectImportContext& project, std::string_view kir,
                        const WasmSplitBuild* split, std::string_view stage1_snapshot) {
    if (kir.empty()) {
        const auto compiler = wasm_stage1_compiler();
        const auto opt = opts.opt_level == build::opt_size ? "s" : opts.opt_level == build::opt_min_size ? "z" :
            std::to_string(opts.opt_level >= 0 ? opts.opt_level : opts.release_opt ? 3 : 0);
        std::vector<std::string> args{opts.command == Options::Command::Build ? "build" : "check",
            opts.input_path, "--target=" + opts.target_triple, "--wasm-chunks=layered", "--opt=" + opt};
        if (opts.output_specified) args.insert(args.end(), {"-o", opts.output_path});
        if (!opts.wasm_static_manifest.empty()) args.push_back("--wasm-static-manifest=" + opts.wasm_static_manifest);
        if (!opts.wasm_base_url.empty()) args.push_back("--wasm-base-url=" + opts.wasm_base_url);
        if (opts.wasm_debug) args.push_back("--wasm-debug");
        for (const auto& [key, value] : opts.define_opts) args.push_back("-D" + key + "=" + value);
        std::vector<const char*> argv;
        for (const auto& arg : args) argv.push_back(arg.c_str());
        return static_cast<int>(keel_backend_run(compiler.c_str(), argv.data(), argv.size()));
    }

    const auto snapshot = stage1_snapshot.empty() ? analyze_with_stage1(opts.input_path, overlay, false)
                                                  : parse_stage1_snapshot(stage1_snapshot);
    if (!snapshot || snapshot->files.empty()) throw std::runtime_error("cannot resolve Stage-1 WASM package graph");
    const auto input = fs::weakly_canonical(fs::absolute(opts.input_path));
    const auto resolve = [&](const fs::path& path) { return fs::weakly_canonical(input.parent_path() / path); };
    std::map<fs::path, std::string> owners;
    std::map<std::string, build::WasmPackage> packages;
    build::WasmTraceSymbols trace;
    const auto trace_root = wasm_project_root(opts.input_path, project);
    WasmBaseInputs base(opts.target_triple);
    const auto std_core = std::string(build::WasmChunkPlan::std_core);
    base.add_standard(std_core, packages);
    for (const auto& file : snapshot->files) {
        const auto path = resolve(file.path);
        auto name = file.package.empty() ? path.stem().string() : file.package;
        if (name == wasm_core_package) name = std_core;
        if (file.package.empty())
            std::ranges::replace_if(name, [](unsigned char c) {
                return !((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_');
            }, '_');
        const auto virtual_file = overlay ? overlay->find(path.string()) : SourceOverlay::const_iterator{};
        auto source = overlay && virtual_file != overlay->end() ? virtual_file->second : read_wasm_input(path);
        owners.emplace(path, name);
        if (build::is_wasm_standard_package(name)) {
            const auto& bundled = base.standard_package(name);
            const auto found = bundled.sources.find(path.filename().string());
            if (found == bundled.sources.end() || found->second != source)
                throw std::runtime_error("modified bundled WASM package `" + name + "`");
            base.add_standard(name, packages);
        } else {
            if (opts.wasm_trace) {
                const auto relative = trace_source_path(path, trace_root);
                if (!relative.empty()) trace.source_hashes[relative] = build::blake3_hex(source);
            }
            auto& package = packages[name];
            package.name = name;
            package.sources.emplace(path.filename().string(), std::move(source));
        }
    }
    const auto& entry = owners.at(input);
    for (const auto& file : snapshot->files) {
        const auto path = resolve(file.path);
        const auto& name = owners.at(path);
        if (build::is_wasm_base_package(name)) continue;
        auto& package = packages.at(name);
        for (const auto& import : file.imports) {
            const auto provider = owners.find(resolve(import.resolved_path));
            if (provider == owners.end() || provider->second == name) continue;
            if (opts.wasm_trace) trace.imports.push_back({trace_source_path(path, trace_root), name,
                                                        provider->second, import.is_lazy});
            auto& imports = import.is_lazy ? package.lazy_imports : package.eager_imports;
            imports.push_back(provider->second);
        }
    }

    kir::TypePool types;
    ir::IrModule program;
    codegen::KirModuleContracts effects;
    codegen::KirSourceLocationTable locations;
    std::string error;
    if (!codegen::deserialize_kir_module(kir, types, program, error, &locations, &effects))
        throw std::runtime_error(error);
    WasmChunkSymbols symbols{.stage1_abi = true};
    for (auto& function : program.functions) {
        if (function.is_extern) continue;
        const auto location = locations.functions.find(function.name);
        if (location == locations.functions.end()) continue;
        const auto path = resolve(location->second.file);
        const auto owner = owners.find(path);
        if (owner == owners.end()) continue;
        function.package_name = owner->second;
        const bool standard = build::is_wasm_standard_package(owner->second);
        const bool gc_wrapper = base.archives.contains("gc") && wasm_gc_method(function.name);
        const bool published = location->second.is_pub;
        if (standard && (!published || gc_wrapper || !wasm_stage1_package_function(function.name))) continue;
        symbols.owners.emplace(function.name, owner->second);
        if (published) symbols.published.insert(function.name);
    }
    const auto references = [&](const auto& predicate) {
        return std::ranges::any_of(snapshot->references, [&](const auto& ref) {
            const auto owner = owners.find(resolve(ref.file));
            return owner != owners.end() && !build::is_wasm_base_package(owner->second) &&
                (predicate(ref.name) || predicate(ref.target_name));
        });
    };
    std::vector<std::string> packs;
    if (base.archives.contains("debug") && (opts.wasm_debug || references([](std::string_view name) {
            return name == "keel_async_backtrace_format" || name.starts_with("keel_rt_audit_");
        }))) packs.emplace_back("keel_rt_debug");
    if (base.archives.contains("gc") && references([](std::string_view name) {
            return name.starts_with("LocalGcMgr") || name.starts_with("keel_local_gc_");
        })) packs.emplace_back("keel_rt_gc");

    std::vector<build::WasmPackage> inputs;
    for (auto& [name, package] : packages) {
        if (!build::is_wasm_base_package(name)) {
            package.sources.emplace("@frontend", "stage1.v2");
            if (opts.wasm_debug) package.sources.emplace("@wasm-debug", "1");
            package.eager_imports.insert(package.eager_imports.end(), packs.begin(), packs.end());
            if (const auto contract = effects.wasm_package_contracts.find(name);
                contract != effects.wasm_package_contracts.end()) {
                package.semantic_fingerprint = build::blake3_hex(base.abi + contract->second);
            } else {
                package.semantic_fingerprint = build::WasmChunkPlanner::chunk_key(base.abi, 0, package.sources, {});
            }
        }
        inputs.push_back(std::move(package));
    }
    inputs.push_back(base.runtime(build::WasmChunkPlan::runtime));
    for (const auto& pack : packs) inputs.push_back(base.runtime(pack));
    auto plan = build::WasmChunkPlanner::plan(entry, base.abi, opts.opt_level, std::move(inputs));
    if (opts.wasm_trace) {
        populate_trace_layout(trace, plan);
        if (opts.target_triple == wasm32_target_triple && opts.extra_libs.empty()) {
            const ScratchDirectory baseline(build::current_cache_zones().scratch, "keel-wasm-trace-layout-");
            build_wasm_program(plan, program, symbols, baseline.path, trace_root, base, opts, effects);
            measure_trace_layout(trace, plan, baseline.path);
        }
        for (const auto& fn : program.functions) {
            if (fn.is_extern || fn.from_metadata || fn.package_name.empty() || !plan.chunks.contains(fn.package_name))
                continue;
            const auto& loc = locations.functions.at(fn.name);
            const auto effect = effects.may_suspend.find(fn.name);
            auto file = trace_source_path(resolve(loc.file), trace_root);
            if (file.empty()) file = fs::path(loc.file).filename().generic_string();
            trace.functions.push_back({.name = fn.name, .package = fn.package_name, .file = std::move(file),
                .line = loc.first.line, .no_suspend = effect != effects.may_suspend.end() && !effect->second,
                .is_pub = loc.is_pub});
        }
        build_wasm_trace(program, trace, opts, {.opt_level = opts.opt_level, .verify_llvm = true,
            .target_triple = opts.target_triple, .wasm_debug = opts.wasm_debug, .contracts = &effects}, &locations,
            opts.keep_object);
        return 0;
    }
    if (!opts.wasm_static_manifest.empty()) {
        const auto manifest = build::WasmStaticManifest::parse(read_wasm_input(opts.wasm_static_manifest));
        plan.apply_static_manifest(manifest, base.target, opts.wasm_base_url);
    }
    if (split) apply_wasm_split_layout(plan, *split);
    if (opts.command == Options::Command::Check) {
        prepare_wasm_chunk_abi(plan, program, symbols, effects);
        std::cout << plan.importmap_json();
        return 0;
    }
    const auto root = project.root.empty() ? fs::current_path() : fs::path(project.root);
    const auto destination = opts.output_specified ? fs::path(opts.output_path) : root / "keel-out/wasm";
    build_wasm_program(plan, program, symbols, destination, root, base, opts, std::move(effects));
    return split ? finish_wasm_split(plan, destination, *split) : 0;
}

int finish_observed_build(const Options& opts, const std::string& output, const ProjectImportContext& project,
                           const SourceOverlay* overlay, std::span<const codegen::CoroFrameEvidence> frames,
                           const codegen::KirSourceLocationTable* locations = nullptr) {
    const auto snapshot = observation_snapshot(opts.input_path, overlay);
    const auto sema = common::JsonReader(snapshot).read();
    for (const auto& diagnostic : sema.at("diagnostics").items())
        if (diagnostic.at("severity").text() == "error") throw std::runtime_error(std::string(diagnostic.source));
    const auto root = wasm_project_root(opts.input_path, project);
    build::ObsManifest manifest;
    manifest.anchor_mode = "explicit";
    manifest.target = opts.target_triple.empty()
        ? std::string(native_target_arch) + "-" + std::string(native_target_os) : opts.target_triple;
    manifest.build_id = codegen::executable_build_id(output);
    if (manifest.build_id.empty()) manifest.build_id = "blake3:" + build::blake3_hex(read_wasm_input(output));

    auto package = root.filename().string();
    if (const auto& files = sema.at("files").items(); !files.empty())
        package = files.front().at("package").text(package);
    if (package.empty()) package = "program";
    build::PathVirtualizer paths;
    const auto prefix = "/keel-ws/" + package;
    paths.add_mapping(root.generic_string(), prefix);
    const auto virtual_file = [&](const std::string& path) {
        if (build::obs_detail::virtual_path(path)) return path;
        const auto absolute = fs::weakly_canonical(fs::path(opts.input_path).parent_path() / path).generic_string();
        auto result = paths.virtualize(absolute);
        return build::obs_detail::virtual_path(result) ? result : prefix + "/" + fs::path(path).filename().generic_string();
    };
    std::set<uint32_t> ids;
    for (const auto& anchor : sema.at("obs_anchors").items()) {
        const auto tier = anchor.at("tier").number<unsigned>().value_or(1);
        if (tier == 2) continue;
        const auto id = anchor.at("site_id").number<uint32_t>();
        if (!id || !ids.insert(*id).second) continue;
        manifest.sites.push_back({.site_id = *id, .tier = tier, .symbol = anchor.at("qualified_name").text(),
            .virtual_file = virtual_file(anchor.at("file").text(opts.input_path)),
            .line = anchor.at("line").number<uint32_t>().value_or(0)});
    }
    for (const auto& frame : frames) {
        build::ObsSite site{.tier = 0, .symbol = frame.symbol, .virtual_file = virtual_file(opts.input_path),
            .generic_specialization = frame.generic_specialization,
            .coro_frame_bytes = frame.frame_bytes, .stackful_fallback = frame.stackful_fallback};
        if (frame.frame_bytes) site.coro_frame_includes_header_align = true;
        if (locations) {
            const auto loc = locations->functions.find(frame.symbol);
            if (loc != locations->functions.end()) {
                site.virtual_file = virtual_file(loc->second.file);
                site.line = loc->second.first.line;
            }
        }
        const auto& symbols = sema.at("symbols").items();
        const auto specialization = std::string_view(frame.generic_specialization);
        const auto name = specialization.empty() ? std::string_view(frame.symbol)
                                                 : specialization.substr(0, specialization.find('['));
        const auto symbol = std::ranges::find_if(symbols, [&](const common::Json& row) {
            if (row.at("kind").text() != "fn") return false;
            if (row.at("qualified_name").text() == frame.symbol) return true;
            if (row.at("name").text() != name) return false;
            if (site.line == 0) return specialization.empty();
            return virtual_file(row.at("file").text()) == site.virtual_file &&
                (specialization.empty() || row.at("line").number<uint32_t>() == site.line);
        });
        if (symbol != symbols.end()) {
            site.symbol = symbol->at("qualified_name").text();
            site.virtual_file = virtual_file(symbol->at("file").text());
            site.line = symbol->at("line").number<uint32_t>().value_or(site.line);
        }
        const auto id = build::blake3_hex("coro-frame\n" + site.virtual_file + "\n" + frame.symbol);
        std::from_chars(id.data(), id.data() + 8, site.site_id, 16);
        while (site.site_id == 0 || !ids.insert(site.site_id).second) ++site.site_id;
        manifest.sites.push_back(std::move(site));
    }
    const auto manifest_path = output + ".obs-manifest.json";
    if (!write_atomic(manifest_path, manifest.to_json())) throw std::runtime_error("cannot write " + manifest_path);
    if (!opts.verify_perf_lock) return 0;

    auto lock = build::KeelPerfLock::from_json(read_wasm_input(root / "keel.perf-lock.json"));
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
    const auto opt = build_opt_name(opts.opt_level >= 0 ? opts.opt_level : opts.release_opt ? 3 : 0);
    for (const auto& frame : lock.check_frames(manifest, manifest.target, opt)) {
        if (frame.passed) continue;
        std::cerr << "perf-lock: " << frame.symbol << ": " << frame.status;
        if (frame.coro_frame_bytes) std::cerr << " (" << *frame.coro_frame_bytes << " B)";
        std::cerr << '\n';
        passed = false;
    }
    return passed ? 0 : 1;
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

int link_observed_kir(const Options& options, const ProjectImportContext& project, const SourceOverlay& overlay,
                      const char* kir, const char* output, const char* keep_object, const char* libraries,
                      bool self_link, bool release_symbols) {
    kir::TypePool types;
    ir::IrModule module;
    codegen::KirModuleContracts contracts;
    codegen::KirSourceLocationTable locations;
    std::vector<codegen::CoroFrameEvidence> frames;
    std::string error;
    if (!codegen::deserialize_kir_module(kir, types, module, error, &locations, &contracts))
        throw std::runtime_error(error);
    const ScratchDirectory scratch(build::current_cache_zones().scratch, "keel-observed-");
    const auto object = *keep_object ? std::string(keep_object) : (scratch.path / "program.o").string();
    auto link = self_link ? codegen::LlvmBackend::bootstrap_link_libraries() : std::vector<std::string>{};
    std::istringstream requested(libraries);
    for (std::string library; std::getline(requested, library);)
        if (!library.empty()) link.push_back(std::move(library));
#if defined(__linux__)
    link.emplace_back(options.native_linker == build::NativeLinker::Mold ? "-Wl,--build-id" : "--build-id");
#endif
    codegen::LlvmBackend backend;
    const codegen::CodegenOptions codegen_options{.release_opt = options.release_opt,
        .opt_level = options.opt_level, .verify_llvm = true,
        .contracts = &contracts, .release_symbols = release_symbols ? codegen::CodegenOptions::ReleaseSymbols::LineTables :
            codegen::CodegenOptions::ReleaseSymbols::None, .coro_frame_evidence = &frames,
        .linkage = self_link ? codegen::LinkageMode::Static : options.linkage,
        .use_mold = options.native_linker == build::NativeLinker::Mold};
    if (!backend.compile_object(module, object, error, codegen_options, &locations) ||
        !codegen::LlvmBackend::link_executable(object, output, error, link, codegen_options))
        throw std::runtime_error(error);
    return finish_observed_build(options, output, project, &overlay, frames, &locations);
}

void print_probe_status(std::string_view status, std::string_view data) {
    std::cout << "{\"schema_version\":1,\"build_id\":null,\"status\":" << json_string(status)
              << ",\"coverage\":{\"window\":null,\"dropped\":0,\"missing\":[\"probe_capture\"]},\"data\":"
              << data << "}\n";
}

ProbeLinkResult link_probe_kir(const ProjectImportContext& project, const SourceOverlay& overlay,
                              std::size_t input_count, const char* input, const char* kir, const char* text,
                              const char* libraries, const std::string& compiler, std::string_view coro_mode,
                              const std::string& executable, const std::string& object) {
    try {
        const auto spec = build::parse_ephemeral_probe(text);
        if (!spec)
            return {.status = 2, .failure = "denied", .data = R"({"reason":"invalid probe specification"})"};
        if (input_count != 1) throw std::runtime_error("specify a single probe fixture source file");
        const auto snapshot = observation_snapshot(input, &overlay);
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
        const auto root = wasm_project_root(input, project);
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
        if (toolchain.empty()) toolchain = build::blake3_hex(read_wasm_input(compiler));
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
            if (!shadow->store_object(read_wasm_input(object))) throw std::runtime_error("cannot publish the local shadow CGU");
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
        auto build_id = codegen::executable_build_id(executable);
        if (build_id.empty()) build_id = "blake3:" + build::blake3_hex(read_wasm_input(executable));
        return {.build_id = std::move(build_id), .max_hits = spec->max_hits(),
                .fields = static_cast<unsigned>(spec->capture().size())};
    } catch (const std::exception& error) {
        return {.status = 1, .failure = "unavailable", .data = "{\"reason\":" + json_string(error.what()) + "}"};
    }
}

// The bootstrap seed still uses the callback-based probe runner.
int64_t run_probe_kir(const ProjectImportContext& project, const SourceOverlay& overlay,
                      std::size_t input_count, const char* input, const char* kir, const char* text,
                      const char* libraries, const std::string& compiler, std::string_view coro_mode,
                      const RunProbeProgram& run) {
    try {
        const ScratchDirectory scratch(build::current_cache_zones().scratch, "keel-probe-");
        const auto object = (scratch.path / "probe.o").string();
        const auto executable = (scratch.path / (std::string("program") + keel_host_executable_suffix())).string();
        const auto result = link_probe_kir(project, overlay, input_count, input, kir, text, libraries,
                                           compiler, coro_mode, executable, object);
        if (result.status) {
            print_probe_status(result.failure, result.data);
            return result.status;
        }
        const auto hits_path = (scratch.path / "hits").string();
        const auto stdout_path = (scratch.path / "stdout").string();
        const auto start = keel_monotonic_now_ns();
        const auto status = run(executable, hits_path, stdout_path);
        const auto end = keel_monotonic_now_ns();
        build::EphemeralProbeRecorder<KEEL_EPHEMERAL_PROBE_HITS> recorder(result.max_hits);
        std::ifstream hits(hits_path, std::ios::binary);
        keel_ephemeral_probe_hit_t hit{};
        while (hits.read(reinterpret_cast<char*>(&hit), sizeof(hit))) {
            if (hit.count != result.fields || hit.count > KEEL_EPHEMERAL_PROBE_FIELDS)
                throw std::runtime_error("invalid ephemeral probe record");
            if (!recorder.record(hit.mono_ns, std::span(hit.values).first(hit.count))) break;
        }
        auto report = recorder.json(result.build_id, start, end);
        report.pop_back();
        std::cout << report << ",\"process\":{\"exit_code\":" << status << ",\"output\":"
                  << json_string(read_binary_file(stdout_path, 1024 * 1024)) << "}}\n";
        return status;
    } catch (const std::exception& error) {
        print_probe_status("unavailable", "{\"reason\":" + json_string(error.what()) + "}");
        return 1;
    }
}

}  // namespace host_detail
