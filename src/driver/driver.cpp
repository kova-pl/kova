#include <cstdint>

#include "keel/driver/driver.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/driver/ai_context.hpp"
#include "check_tool.hpp"
#include "c_interop.hpp"
#include "doc_tool.hpp"
#include "fmt_tool.hpp"
#include "lint_tool.hpp"
#include "lsp.hpp"
#include "semantic_tooling.hpp"

#include "keel/codegen/llvm_backend.hpp"
#include "keel/build/tidy.hpp"
#include "keel/common/diag.hpp"
#include "keel/build/fetch.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/manifest.hpp"
#include "keel/build/options.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/comptime/eval.hpp"
#include "keel/driver/query_session.hpp"
#include "keel/frontend/formatter.hpp"
#include "keel/ir/analysis.hpp"
#include "keel/ir/lower.hpp"
#include "keel/sema/bmeta.hpp"
#include "keel/sema/checker.hpp"

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <memory>
#include <random>
#include <sstream>
#include <string_view>

#if defined(_WIN32)
#include <fcntl.h>
#include <io.h>
#include <windows.h>
#elif defined(__APPLE__)
#include <mach-o/dyld.h>
#else
#include <unistd.h>
#endif

namespace keel::driver {
namespace {

std::string current_executable_path(const char* argv0) {
    std::string resolved;
#if defined(_WIN32)
    std::wstring buffer(32768, L'\0');
    const auto length = GetModuleFileNameW(nullptr, buffer.data(),
                                           static_cast<DWORD>(buffer.size()));
    if (length != 0 && length < buffer.size()) {
        buffer.resize(length);
        const auto bytes = WideCharToMultiByte(CP_UTF8, 0, buffer.data(), static_cast<int>(buffer.size()),
                                               nullptr, 0, nullptr, nullptr);
        if (bytes > 0) {
            resolved.resize(static_cast<std::size_t>(bytes));
            WideCharToMultiByte(CP_UTF8, 0, buffer.data(), static_cast<int>(buffer.size()),
                                resolved.data(), bytes, nullptr, nullptr);
        }
    }
#elif defined(__APPLE__)
    std::uint32_t size = 0;
    _NSGetExecutablePath(nullptr, &size);
    if (size != 0) {
        std::vector<char> buffer(size, '\0');
        if (_NSGetExecutablePath(buffer.data(), &size) == 0) {
            buffer.resize(std::char_traits<char>::length(buffer.data()));
            resolved.assign(buffer.begin(), buffer.end());
        }
    }
#else
    std::vector<char> buffer(4096);
    for (;;) {
        const auto length = ::readlink("/proc/self/exe", buffer.data(), buffer.size());
        if (length < 0) break;
        if (static_cast<std::size_t>(length) < buffer.size()) {
            resolved.assign(buffer.data(), static_cast<std::size_t>(length));
            break;
        }
        buffer.resize(buffer.size() * 2);
    }
#endif
    if (resolved.empty() && argv0 && *argv0) resolved = argv0;
    if (resolved.empty()) return {};
    std::error_code error;
    const auto absolute = std::filesystem::absolute(resolved, error);
    if (!error) return absolute.lexically_normal().string();
    return resolved;
}

bool is_check_positional(const std::string_view argument) {
    return !argument.empty() && !argument.starts_with('-');
}

bool check_uses_host_tool(int argc, char** argv) {
    bool watch_or_all = false;
    int positionals = 0;
    for (int i = 2; i < argc; ++i) {
        const std::string_view argument = argv[i] ? argv[i] : "";
        if (argument == "--") {
            for (++i; i < argc; ++i) {
                const std::string_view input = argv[i] ? argv[i] : "";
                if (is_check_positional(input)) ++positionals;
            }
            break;
        }
        if (argument == "--all-targets" || argument == "--watch" || argument == "--watch-once" ||
            argument.starts_with("--watch-cycles=") || argument == "..." ||
            argument.ends_with("/..."))
            watch_or_all = true;
        if (argument == "-o" || argument == "--format") {
            ++i;
            continue;
        }
        if (is_check_positional(argument)) {
            ++positionals;
            std::error_code error;
            if (std::filesystem::is_directory(argument, error) &&
                !std::filesystem::is_regular_file(std::filesystem::path(argument) / "keel.mod", error))
                watch_or_all = true;
        }
    }
    return watch_or_all || positionals > 1;
}

std::string dispatch_executable_path(int argc, char** argv) {
    const char* invoked = argc > 0 ? argv[0] : nullptr;
    const auto actual = current_executable_path(invoked);
    if (actual.empty()) return {};
    return actual;
}

// A dereference is an access to a one-field record at offset zero. Apply that
// view only at the access itself so nullable pointers keep their own layout
// in aggregates such as Option[*T].
void prepare_pointer_lowering(AstContext& ast, sema::SemaResult& semantics) {
    auto& types = semantics.types;
    const auto original_size = types.size();
    std::vector<sema::SemTypeId> deref_view(original_size, sema::kInvalidType);
    for (sema::SemTypeId id = 0; id < original_size; ++id) {
        const auto* pointer = types.raw_pointer(id);
        if (!pointer) continue;
        const auto pointee = pointer->pointee;
        types.get(id).kind = sema::HeapRefSem{pointee, true};
        if (pointee == types.void_type()) continue;
        sema::StructTypeSem storage;
        storage.name = "__keel_deref_" + std::to_string(id);
        storage.fields.push_back({"value", pointee, true});
        deref_view[id] = types.make_heap_ref(types.add({std::move(storage)}));
    }
    const auto original_exprs = ast.exprs.size();
    for (uint32_t i = 0; i < original_exprs; ++i) {
        const auto& expr = ast.exprs.get(i);
        const auto* unary = std::get_if<UnaryExpr>(&expr.kind);
        if (!unary || unary->op != TokenKind::Star) continue;
        const auto operand = unary->operand;
        const auto view = ast.add_expr({expr.span, CastExpr{operand, {}}});
        const auto record_view = [&](auto& expression_types) {
            const auto source = expression_types.find(operand.index);
            if (source != expression_types.end() && source->second < deref_view.size() &&
                deref_view[source->second] != sema::kInvalidType)
                expression_types[view.index] = deref_view[source->second];
        };
        record_view(semantics.expr_types);
        for (auto& [name, expression_types] : semantics.mono_expr_types) record_view(expression_types);
        ast.exprs.get(i).kind = FieldExpr{view, "value", {}};
    }
}

void synthesize_test_runner(LoadedProgram& prog) {
    std::vector<DeclId> extra_decls;
    std::vector<StmtId> main_stmts;
    struct CollectedTest { std::string name; ExprId body; Span span; };
    std::vector<CollectedTest> collected;
    for (auto did : prog.merged_file.decls) {
        const auto& d = prog.ast.decls.get(did.index);
        if (auto* td = std::get_if<TestDecl>(&d.kind)) {
            collected.push_back(CollectedTest{td->name, td->body, d.span});
        }
    }
    for (const auto& ct : collected) {
        std::string fn_name = "__keel_test_" + std::to_string(extra_decls.size());
        FnDecl tf;
        tf.is_pub = false;
        tf.name = fn_name;
        tf.body = ct.body;
        DeclId tfd = prog.ast.add_decl(DeclNode{ct.span, std::move(tf), "", "", std::nullopt});
        extra_decls.push_back(tfd);
        ExprId callee = prog.ast.add_expr(ExprNode{ct.span, IdentExpr{{fn_name}, {}}});
        ExprId call = prog.ast.add_expr(ExprNode{ct.span, CallExpr{callee, {}}});
        main_stmts.push_back(prog.ast.add_stmt(StmtNode{ct.span, ExprStmt{call}}));
        ExprId pcallee = prog.ast.add_expr(ExprNode{ct.span, IdentExpr{{"println"}, {}}});
        ExprId msg = prog.ast.add_expr(ExprNode{ct.span, StringExpr{"\"[PASS] " + ct.name + "\""}});
        ExprId pcall = prog.ast.add_expr(ExprNode{ct.span, CallExpr{pcallee, {msg}}});
        main_stmts.push_back(prog.ast.add_stmt(StmtNode{ct.span, ExprStmt{pcall}}));
    }
    for (auto ed : extra_decls) prog.merged_file.decls.push_back(ed);
    // Add the synthetic runner entry point.
    ExprId zero = prog.ast.add_expr(ExprNode{Span{}, IntExpr{"0"}});
    main_stmts.push_back(prog.ast.add_stmt(StmtNode{Span{}, ReturnStmt{zero}}));
    ExprId mblk = prog.ast.add_expr(ExprNode{Span{}, BlockExpr{false, std::move(main_stmts), ExprId{}}});
    TypeId i64_ty = prog.ast.add_type(TypeNode{Span{}, NamedType{{"i64"}, {}}});
    FnDecl mfn;
    mfn.name = "main";
    mfn.ret_type = i64_ty;
    mfn.body = mblk;
    prog.merged_file.decls.push_back(prog.ast.add_decl(DeclNode{Span{}, std::move(mfn), "", "", std::nullopt}));
}

comptime::ComptimeConfig semantic_config() {
    comptime::ComptimeConfig config;
    if (const auto* previews = std::getenv("KEEL_PREVIEWS")) {
        std::string_view enabled(previews);
        while (!enabled.empty()) {
            const auto comma = enabled.find(',');
            if (const auto item = enabled.substr(0, comma); !item.empty())
                config.enabled_previews.emplace(item);
            if (comma == std::string_view::npos) break;
            enabled.remove_prefix(comma + 1);
        }
    }
    return config;
}

void append_framed(std::string& bytes, std::string_view value) {
    bytes += std::to_string(value.size()) + ":";
    bytes += value;
}

sema::InputHashes semantic_inputs(const SemanticAnalysis& analysis, const SemanticQueryOptions& options) {
    const auto& program = analysis.program;
    sema::InputHashes inputs;
    for (const auto& source : program.sources)
        inputs.emplace("file:" + source->path(), sema::content_hash(source->text()));

    // Import resolution is rechecked against the filesystem for each request.
    // Record the merge order and any failed lookups as part of the dependency key.
    std::string resolution;
    append_framed(resolution, std::to_string(program.loaded_paths.size()));
    for (const auto& path : program.loaded_paths) append_framed(resolution, path);
    append_framed(resolution, std::to_string(analysis.diagnostics.diagnostics().size()));
    for (const auto& diagnostic : analysis.diagnostics.diagnostics()) {
        append_framed(resolution, diagnostic.code);
        append_framed(resolution, diagnostic.message);
        append_framed(resolution, diagnostic.hint);
        append_framed(resolution, std::to_string(diagnostic.span.offset));
        append_framed(resolution, std::to_string(diagnostic.span.length));
        append_framed(resolution, std::to_string(static_cast<unsigned>(diagnostic.severity)));
    }
    inputs.emplace("imports", sema::content_hash(resolution));

    std::string config;
    for (const bool flag : {options.syntax_only, options.dump_ast, options.synthesize_tests, options.local_lints})
        config += flag ? '1' : '0';
    append_framed(config, options.target_triple);
    append_framed(config, options.config.target_os);
    append_framed(config, options.config.target_arch);
    append_framed(config, std::to_string(options.config.pointer_width));
    append_framed(config, std::to_string(options.config.max_steps));
    append_framed(config, std::to_string(options.config.max_depth));
    std::vector<std::string_view> previews(options.config.enabled_previews.begin(), options.config.enabled_previews.end());
    std::ranges::sort(previews);
    for (const auto preview : previews) append_framed(config, preview);
    inputs.emplace("options", sema::content_hash(config));
    return inputs;
}

void print_usage(std::ostream& out) {
    out << "Usage:\n"
        << "  keelc check <file|dir|./...> [--all-targets] [--watch|--watch-once] [--watch-cycles=N]\n"
        << "  keelc check <file.keel> [--syntax-only] [--format=json] [--dump-ast] [--dump-ir] [--emit-llvm]\n"
        << "  keelc init  [dir]\n"
        << "  keelc fetch [project_dir] [--update] [--offline]\n"
        << "  keelc lsp\n"
        << "  keelc build [dir_or_file] [-o <output>] [--emit-llvm] [--dump-ir] [optimization]\n"
        << "  keelc build --emit-c-header <out.h> <file.keel>\n"
        << "  keelc emit-header <file.keel> -o <out.h>\n"
        << "  keelc bindgen <file.h> [-o <out.keel>]\n"
        << "  keelc doc     [file|dir] [--html] [--json] [-o <output>]\n"
        << "  keelc lint    [file|dir|./...] [--fix] [--format=json] [--deny-warnings]\n"
        << "                [--ai-hints|--strict-ai] [--baseline <path>|--no-baseline]\n"
        << "                [--ack <finding_id> --reason \"...\"] [--ack-all --reason \"...\"]\n"
        << "                [--update-baseline] [--show-acked]\n"
        << "  keelc tidy    [project_dir] [--check] [--format=json]\n"
        << "  keelc cache   [info|gc|verify|clean] [--global-cache-dir <dir>] [--format=json]\n"
        << "  keelc inspect <file.keel>\n"
        << "  keelc inspect ai-context <file.keel> [--symbol <name>] [--format=json]\n"
        << "  keelc run   [dir_or_file] [--emit-llvm] [--dump-ir] [optimization]\n"
        << "  keelc test  [dir_or_file] [--doc]\n"
        << "  keelc fmt   <file.keel> [--check] [--stdin] [--diff]\n"
        << "Optimization: -O0 (default), -O2, -O3, or --opt=0/2/3.\n"
        << "  --release selects -O3 unless an explicit level is supplied.\n";
}

namespace fs = std::filesystem;

int execute_impl(const Options& options, const ModuleLoader::Overlay* overlay);

int fetch_cli(int argc, char** argv) {
    fs::path project;
    build::FetchOptions options;
    for (int i = 2; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--update") options.update = true;
        else if (arg == "--offline") options.offline = true;
        else if (arg == "--help" || arg == "-h") {
            std::cout << "Usage: keelc fetch [project_dir] [--update] [--offline]\n";
            return 0;
        } else if (project.empty() && !arg.empty() && !arg.starts_with('-')) {
            project = arg;
        } else {
            std::cerr << "invalid fetch argument: " << arg << '\n';
            return 2;
        }
    }
    std::string error;
    if (build::fetch_dependencies(project.empty() ? fs::path(".") : project, options, error)) return 0;
    std::cerr << "error: " << error << '\n';
    return 1;
}

ModuleLoader::Overlay dependency_overlay(const fs::path& project,
                                          const std::vector<build::DependencySource>& dependencies) {
    ModuleLoader::Overlay overlay;
    std::map<fs::path, fs::path> mapped;
    const auto mount = [&](const fs::path& relative, const fs::path& source,
                           const std::string& forwarding_import = {}) {
        const auto target = project / "src" / relative;
        // Local project files keep the normal import precedence.
        if (fs::is_regular_file(target)) return;
        const auto [prior, inserted] = mapped.emplace(target, source);
        if (!inserted && prior->second != source)
            throw std::runtime_error("ambiguous dependency module " + relative.generic_string());
        if (!inserted) return;
        if (!forwarding_import.empty()) {
            overlay.emplace(fs::weakly_canonical(target).string(), "import " + forwarding_import + "\n");
            return;
        }
        std::ifstream input(source, std::ios::binary);
        if (!input) throw std::runtime_error("cannot open dependency source " + source.string());
        std::ostringstream text;
        text << input.rdbuf();
        if (input.bad()) throw std::runtime_error("cannot read dependency source " + source.string());
        overlay.emplace(fs::weakly_canonical(target).string(), std::move(text).str());
    };
    for (const auto& dep : dependencies) {
        const auto source = dep.root / "src";
        if (fs::is_directory(source)) {
            for (const auto& file : fs::recursive_directory_iterator(source)) {
                if (file.is_regular_file() && file.path().extension() == ".keel")
                    mount(fs::path(dep.alias) / file.path().lexically_relative(source), file.path());
            }
        }
        for (const auto& entry : {source / "lib.keel", source / (dep.package + ".keel"),
                                  dep.root / (dep.package + ".keel"), source / "main.keel"}) {
            if (!fs::is_regular_file(entry)) continue;
            // Give the entry the same virtual directory as its sibling modules.
            const auto leaf = entry.parent_path() == source ? entry.stem().string() : "__keel_fetch_entry";
            mount(fs::path(dep.alias) / (leaf + ".keel"), entry);
            mount(dep.alias + ".keel", entry, dep.alias + "." + leaf);
            break;
        }
    }
    return overlay;
}

ModuleLoader::Overlay load_project_overlay(const fs::path& root, build::Manifest& manifest) {
    std::vector<build::DependencySource> dependencies;
    std::string error;
    if (!build::load_dependency_sources(root, manifest, dependencies, error)) throw std::runtime_error(error);
    return dependency_overlay(root, dependencies);
}

class ScratchDirectory {
public:
    ScratchDirectory(const fs::path& parent, std::string_view prefix) {
        std::random_device random;
        for (int i = 0; i < 16; ++i) {
            auto candidate = parent / (std::string(prefix) + std::to_string(random()));
            if (fs::create_directory(candidate)) {
                path = std::move(candidate);
                return;
            }
        }
        throw std::runtime_error("cannot create temporary directory under " + parent.string());
    }

    ScratchDirectory(const ScratchDirectory&) = delete;
    ScratchDirectory& operator=(const ScratchDirectory&) = delete;
    ~ScratchDirectory() { std::error_code ec; fs::remove_all(path, ec); }

    fs::path path;
};

void init_project(const Options& options) {
    const auto root = options.input_path.empty() ? fs::current_path() : fs::absolute(options.input_path);
    const auto canonical = fs::weakly_canonical(root);
    auto name = (canonical.has_filename() ? canonical.filename() : canonical.parent_path().filename()).string();
    for (auto& c : name) {
        if (!(c >= 'a' && c <= 'z') && !(c >= 'A' && c <= 'Z') &&
            !(c >= '0' && c <= '9')) c = '_';
    }
    if (!build::valid_package_name(name)) name = "keel_app";
    const auto source = options.init_mode == "lib" ? "src/lib.keel" : "src/main.keel";
    std::vector<fs::path> files;
    if (options.init_mode == "work") files = {"keel.work"};
    else files = {"keel.mod", source, "tests/main_test.keel"};
    for (const auto& file : files) {
        if (fs::exists(fs::symlink_status(root / file))) {
            throw std::runtime_error("package initialization would overwrite " + (root / file).string());
        }
    }
    fs::create_directories(root);
    const ScratchDirectory scratch(root, ".keel-init-");
    const auto& staging = scratch.path;
    std::string error;
    if (!build::init_package(staging.string(), name, options.init_mode, error))
        throw std::runtime_error(error);
    if (options.init_mode != "work") {
        std::ifstream input(staging / source);
        std::ostringstream contents;
        contents << input.rdbuf();
        input.close();
        write_interop_output((staging / source).string(),
            Formatter::insert_return_arrows(SourceFile(source, contents.str())));
        fs::create_directory(staging / "tests");
        write_interop_output((staging / "tests/main_test.keel").string(),
            "test \"arithmetic\" {\n    assert_eq(2 + 2, 4)\n}\n");
    }
    for (const auto& file : files) fs::create_directories((root / file).parent_path());
    std::size_t published = 0;
    try {
        for (const auto& file : files) {
            fs::copy_file(staging / file, root / file);
            ++published;
        }
    } catch (...) {
        std::error_code ec;
        for (std::size_t i = 0; i < published; ++i) fs::remove(root / files[i], ec);
        throw;
    }
}

std::string resolve_project_entry(const Options& options, const fs::path& root,
                                  const build::Manifest& mod, const build::DefaultStepDag& layout) {
    std::string error;
    if (!build::validate_links_native_unique({mod}, error)) throw std::runtime_error(error);
    build::TargetTriple triple;
    if (!build::TargetTriple::parse(options.target_triple, triple))
        throw std::runtime_error("invalid target triple `" + options.target_triple + "`");
    triple.system_libs = options.system_libs;

    std::string entry;
    if (fs::exists(root / "build.keel") && !options.eject_build) {
        std::ifstream input(root / "build.keel");
        std::ostringstream source;
        source << input.rdbuf();
        build::StepDag dag;
        build::BuildOptions build_options;
        build::BuildEvalResult evaluation;
        if (!build::evaluate_build_keel(source.str(), mod, triple.str(), dag, build_options, evaluation, error))
            throw std::runtime_error(error);
        if (options.build_help) {
            std::cout << build_options.render_help();
            return {};
        }
        for (const auto& [key, value] : options.define_opts) {
            if (!build_options.apply_flag(key, value, error)) throw std::runtime_error(error);
        }
        fs::create_directories(root / ".keel-cache");
        write_interop_output((root / ".keel-cache/build_cfg.keel").string(), Formatter::insert_return_arrows(
            SourceFile("build_cfg.keel", build_options.emit_build_cfg_keel())));
        write_interop_output((root / ".keel-cache/graph.key").string(), evaluation.graph_key.to_hex() + "\n");
        if (!evaluation.entry_source.empty()) entry = (root / evaluation.entry_source).string();
    } else {
        if (options.eject_build) {
            write_interop_output((root / "build.keel").string(), Formatter::insert_return_arrows(
                SourceFile("build.keel", build::eject_build_keel(mod, layout))));
            return {};
        }
        entry = layout.entry_bin.empty() ? layout.entry_lib : layout.entry_bin;
    }
    if (entry.empty()) throw std::runtime_error("project has no entry source");
    return entry;
}

int execute_project(Options options, const fs::path& root) {
    build::Manifest mod;
    const auto overlay = load_project_overlay(root, mod);

    // Build scripts and applications use paths relative to the project root.
    struct RestoreDirectory {
        fs::path path = fs::current_path();
        ~RestoreDirectory() { std::error_code ec; fs::current_path(path, ec); }
    } restore;
    if (options.output_specified || options.output_path != "a.out")
        options.output_path = fs::absolute(options.output_path).string();
    if (!options.c_header_path.empty()) options.c_header_path = fs::absolute(options.c_header_path).string();
    fs::current_path(root);
    const auto layout = build::synthesize_default_dag(".", mod);
    if (options.command == Options::Command::Test) {
        if (layout.test_files.empty()) throw std::runtime_error("no tests/*_test.keel files found");
        int result = 0;
        for (const auto& test : layout.test_files) {
            options.input_path = test;
            if (const auto status = execute_impl(options, &overlay); status != 0) result = status;
        }
        return result;
    }
    options.input_path = resolve_project_entry(options, ".", mod, layout);
    if (options.input_path.empty()) return 0;
    if (options.command == Options::Command::Build && options.output_path == "a.out" &&
        !options.output_specified) {
        fs::create_directories("keel-out/bin");
        options.output_path = "keel-out/bin/" + mod.name;
#if defined(_WIN32)
        options.output_path += ".exe";
#endif
    }
    return execute_impl(options, &overlay);
}

}  // namespace

bool check_uses_host_tool_cli(int argc, char** argv) {
    return check_uses_host_tool(argc, argv);
}

const sema::BmetaSummary* SemanticAnalysis::bmeta() const {
    if (!semantics || diagnostics.has_errors()) return nullptr;
    std::call_once(bmeta_once_, [&] {
        bmeta_.emplace(sema::BmetaEmitter::emit(program.merged_file, program.ast, *semantics));
    });
    return &*bmeta_;
}

SemanticQuerySession::Engine::Publication SemanticQuerySession::analyze(
    const std::string& entry, SemanticQueryOptions options, std::stop_token subscriber,
    const ModuleLoader::Overlay* overlay) {
    if (subscriber.stop_requested()) return {};
    const auto revision = engine_.reserve_revision();
    auto pending = std::make_shared<SemanticAnalysis>();
    ModuleLoader loader(pending->diagnostics, subscriber, overlay);
    (void)loader.load(entry, pending->program);
    if (subscriber.stop_requested()) return {};

    const auto& sources = pending->program.sources;
    const auto& primary = sources.empty() ? entry : sources.front()->path();
    auto inputs = semantic_inputs(*pending, options);
    inputs.emplace("entry", sema::content_hash(primary));
    std::vector<std::string> dependencies;
    for (const auto& input : inputs) dependencies.push_back(input.first);
    auto snapshot = engine_.capture(revision, std::move(inputs));
    const auto key = "sema:" + primary;

    const auto analysis = engine_.query(snapshot, key, dependencies,
        [pending = std::move(pending), options = std::move(options)](const sema::QuerySnapshot&) mutable {
            auto& program = pending->program;
            auto& diagnostics = pending->diagnostics;
            if (options.dump_ast) {
                std::ostringstream out;
                dump_ast(program.ast, program.merged_file, out);
                pending->parsed_ast = std::move(out).str();
            }
            if (!diagnostics.has_errors() && !options.syntax_only) {
                DiagEngine annotations;
                comptime::ComptimeEngine ct(program.ast, annotations, std::move(options.config));
                ct.run_annotation_pipeline(program.merged_file);
                append_annotation_diagnostics(diagnostics, annotations);
                if (!diagnostics.has_errors()) {
                    if (options.synthesize_tests) synthesize_test_runner(program);
                    sema::Checker checker(program.ast, diagnostics, options.local_lints);
                    for (const auto& head : program.imported_impls) checker.register_external_impl(head);
                    pending->semantics.emplace(checker.check(program.merged_file));
                }
            }
            return std::shared_ptr<const SemanticAnalysis>(std::move(pending));
        }, subscriber);

    if (!analysis || subscriber.stop_requested()) return {};
    engine_.publish(snapshot, analysis);
    return {std::move(snapshot), analysis};
}

int run_cli(int argc, char** argv) {
    if (argc < 2) {
        print_usage(std::cerr);
        return 2;
    }

    Options opts;
    const std::string_view sub = argv[1];
    if (sub == "fetch") return fetch_cli(argc, argv);
    if (sub == "tidy") return build::run_tidy_cli(argc, argv);
    if (sub == "cache") return build::run_cache_cli(argc, argv);
    if (sub == "fmt") return run_fmt_cli(argc, argv);
    if (sub == "doc") return run_doc_cli(argc, argv);
    if (sub == "inspect" && argc >= 3 &&
        std::string_view(argv[2] ? argv[2] : "") == "ai-context") {
        return run_inspect_ai_context_cli(argc, argv);
    }
    if (sub == "lint") {
        const auto executable = dispatch_executable_path(argc, argv);
        std::error_code error;
        if (!executable.empty() && std::filesystem::is_regular_file(executable, error))
            return run_lint_cli(argc, argv);
    }
    if (sub == "test") {
        bool doc_test = false;
        for (int i = 2; i < argc; ++i) {
            const std::string_view argument = argv[i] ? argv[i] : "";
            if (argument == "--") break;
            if (argument == "--doc") {
                doc_test = true;
                break;
            }
        }
        if (doc_test)
            return run_doctest_cli(argc, argv, current_executable_path(argc > 0 ? argv[0] : nullptr));
    }
    if (sub == "check" && check_uses_host_tool(argc, argv))
        return run_check_cli(argc, argv, current_executable_path(argc > 0 ? argv[0] : nullptr));
    if (sub == "check") opts.command = Options::Command::Check;
    else if (sub == "build") opts.command = Options::Command::Build;
    else if (sub == "run") opts.command = Options::Command::Run;
    else if (sub == "test") opts.command = Options::Command::Test;
    else if (sub == "fmt") opts.command = Options::Command::Fmt;
    else if (sub == "init") opts.command = Options::Command::Init;
    else if (sub == "emit-header") opts.command = Options::Command::EmitHeader;
    else if (sub == "bindgen") opts.command = Options::Command::Bindgen;
    else if (sub == "doc") opts.command = Options::Command::Doc;
    else if (sub == "lint") opts.command = Options::Command::Lint;
    else if (sub == "inspect") opts.command = Options::Command::Inspect;
    else if (sub == "lsp") opts.command = Options::Command::Lsp;
    else {
        std::cerr << "unknown command: " << sub << "\n";
        print_usage(std::cerr);
        return 2;
    }

    int start_i = 2;
    if (argc >= 3 && std::string_view(argv[2]).size() > 0 && argv[2][0] != '-') {
        opts.input_path = argv[2];
        start_i = 3;
    }
    for (int i = start_i; i < argc; ++i) {
        const std::string_view arg = argv[i];
        if (arg == "--syntax-only") {
            opts.syntax_only = true;
        } else if (arg == "--format=json" || arg == "--json") {
            opts.json_diag = true;
        } else if (arg == "--dump-ast") {
            opts.dump_ast = true;
        } else if (arg == "--dump-ir") {
            opts.dump_ir = true;
        } else if (arg == "--emit-llvm") {
            opts.emit_llvm = true;
        } else if (arg == "--check") {
            opts.fmt_check = true;
        } else if (opts.input_path.empty() && !arg.empty() && !arg.starts_with('-')) {
            opts.input_path = arg;
        } else if (arg == "--emit-c-header" && opts.command == Options::Command::Build && i + 1 < argc) {
            opts.c_header_path = argv[++i];
        } else if (arg == "--emit-bmeta") {
            opts.emit_bmeta = true;
        } else if (arg == "--emit-mgr-graph") {
            opts.emit_mgr_graph = "mermaid";
        } else if (arg.starts_with("--emit-mgr-graph=")) {
            opts.emit_mgr_graph = std::string(arg.substr(17));
        } else if (arg == "--eject-build") {
            opts.eject_build = true;
        } else if (arg == "--release") {
            opts.release_opt = true;
        } else if (arg == "-O0" || arg == "-O2" || arg == "-O3" ||
                   arg == "--opt=0" || arg == "--opt=2" || arg == "--opt=3") {
            opts.opt_level = arg.back() - '0';
        } else if (arg == "--help" || arg == "-h") {
            opts.build_help = true;
        } else if (arg == "--system-libs") {
            opts.system_libs = true;
        } else if (arg.starts_with("--seed=")) {
            opts.test_seed = std::stoull(std::string(arg.substr(7)));
        } else if (arg.starts_with("--target=")) {
            opts.target_triple = std::string(arg.substr(9));
        } else if (arg.starts_with("--link-lib=")) {
            opts.extra_libs.push_back(std::string(arg.substr(11)));
        } else if (arg.starts_with("-D") && arg.size() > 2) {
            std::string_view kv = arg.substr(2);
            size_t eq = kv.find('=');
            if (eq != std::string_view::npos) {
                opts.define_opts.emplace_back(std::string(kv.substr(0, eq)), std::string(kv.substr(eq + 1)));
            } else {
                opts.define_opts.emplace_back(std::string(kv), "true");
            }
        } else if (arg == "--lib") {
            opts.init_mode = "lib";
        } else if (arg == "--bin") {
            opts.init_mode = "bin";
        } else if (arg == "--work") {
            opts.init_mode = "work";
        } else if (arg == "-o" && i + 1 < argc) {
            opts.output_path = argv[++i];
            opts.output_specified = true;
        } else {
            std::cerr << "unknown option: " << arg << "\n";
            print_usage(std::cerr);
            return 2;
        }
    }
    return execute(opts);
}

namespace {

int execute_impl(const Options& opts, const ModuleLoader::Overlay* overlay) {
    if (opts.command == Options::Command::Lsp) {
#if defined(_WIN32)
        const auto input_mode = _setmode(_fileno(stdin), _O_BINARY);
        const auto output_mode = _setmode(_fileno(stdout), _O_BINARY);
#endif
        SemanticQueryOptions query;
        query.config = semantic_config();
        query.target_triple = opts.target_triple;
        const auto result = LanguageServer(std::cin, std::cout, std::move(query)).run();
#if defined(_WIN32)
        if (input_mode != -1) _setmode(_fileno(stdin), input_mode);
        if (output_mode != -1) _setmode(_fileno(stdout), output_mode);
#endif
        return result;
    }
    const bool has_output = opts.output_specified || opts.output_path != "a.out";
    if (opts.command == Options::Command::Bindgen) {
        try {
            std::ifstream input(opts.input_path, std::ios::binary);
            if (!input) throw std::runtime_error("cannot open C header `" + opts.input_path + "`");
            std::ostringstream source;
            source << input.rdbuf();
            if (input.bad()) throw std::runtime_error("cannot read C header `" + opts.input_path + "`");
            const SourceFile header(opts.input_path, source.str());
            const auto bindings = CBindings(header).emit();
            if (has_output) write_interop_output(opts.output_path, bindings);
            else std::cout << bindings;
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }
    if (opts.command == Options::Command::EmitHeader && (!has_output || opts.input_path.empty())) {
        print_usage(std::cerr);
        return 2;
    }
    try {
        if (opts.command == Options::Command::Init) {
            init_project(opts);
            return 0;
        }
        const bool project_command = opts.command == Options::Command::Build ||
            opts.command == Options::Command::Run || opts.command == Options::Command::Test;
        if (project_command && !overlay) {
            const bool directory = opts.input_path.empty() || fs::is_directory(opts.input_path);
            const auto input = opts.input_path.empty() ? fs::current_path() : fs::weakly_canonical(opts.input_path);
            auto root = directory ? input : fs::absolute(input).parent_path();
            for (;;) {
                if (fs::is_regular_file(root / "keel.mod")) {
                    if (directory) return execute_project(opts, root);
                    build::Manifest manifest;
                    const auto project_overlay = load_project_overlay(root, manifest);
                    return execute_impl(opts, &project_overlay);
                }
                if (root == root.parent_path()) break;
                root = root.parent_path();
            }
            if (directory) throw std::runtime_error("no keel.mod found");
        }
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
    Options eff = opts;
    if (eff.command == Options::Command::Fmt) {
        std::error_code error;
        if (!std::filesystem::is_regular_file(eff.input_path, error)) {
            std::cerr << "error: cannot read source file `" << eff.input_path << "`\n";
            return 2;
        }
        std::ifstream ifs(eff.input_path, std::ios::binary);
        if (!ifs) { std::cerr << "error: cannot open `" << eff.input_path << "`\n"; return 2; }
        std::string orig;
        char bytes[8192];
        while (ifs.read(bytes, sizeof(bytes)) || ifs.gcount()) orig.append(bytes, ifs.gcount());
        if (!ifs.eof() || ifs.bad()) {
            std::cerr << "error: cannot read `" << eff.input_path << "`\n";
            return 2;
        }
        SourceFile sf(eff.input_path, orig);
        DiagEngine diagnostics;
        auto formatted = Formatter::format(sf, diagnostics);
        if (!formatted) {
            diagnostics.emit_human(sf, std::cerr);
            return 2;
        }
        if (*formatted == orig) return 0;
        if (opts.fmt_check) return 1;
        std::ofstream ofs(eff.input_path, std::ios::binary);
        ofs << *formatted;
        ofs.close();
        if (!ofs) {
            std::cerr << "error: cannot write `" << eff.input_path << "`\n";
            return 2;
        }
        return 0;
    }
    SemanticQueryOptions query;
    query.config = semantic_config();
    query.target_triple = eff.target_triple;
    query.syntax_only = opts.syntax_only;
    query.dump_ast = opts.dump_ast;
    query.synthesize_tests = eff.command == Options::Command::Test;
    query.local_lints = eff.command == Options::Command::Lint || eff.command == Options::Command::Inspect;
    static SemanticQuerySession compiler;
    const auto [snapshot, analysis] = compiler.analyze(eff.input_path, std::move(query), {}, overlay);
    const auto& prog = analysis->program;
    DiagEngine diag = analysis->diagnostics;
    const SourceFile fallback_src(eff.input_path, "");
    const SourceFile& primary_src = prog.sources.empty() ? fallback_src : *prog.sources.front();
    const auto report_diagnostics = [&] {
        emit_diagnostics(prog, primary_src, diag, opts.json_diag, opts.json_diag ? std::cout : std::cerr);
    };

    if (opts.dump_ast) std::cout << analysis->parsed_ast;
    if (eff.command == Options::Command::Inspect) {
        const auto* sema = analysis->semantics ? &*analysis->semantics : nullptr;
        SemanticTooling(prog, sema, primary_src).inspect(std::cout, diag, snapshot->id);
        return diag.has_errors() ? 1 : 0;
    }
    if (!analysis->semantics || diag.has_errors()) {
        if (opts.json_diag || diag.has_errors()) report_diagnostics();
        return diag.has_errors() ? 1 : 0;
    }
    const auto& sema_res = *analysis->semantics;

    if (!diag.diagnostics().empty() && !opts.json_diag) report_diagnostics();

    if (eff.command == Options::Command::Doc) {
        const SemanticTooling tooling(prog, &sema_res, primary_src);
        try {
            if (has_output) {
                std::ostringstream docs;
                tooling.doc(docs, opts.json_diag);
                write_interop_output(opts.output_path, docs.str());
            } else {
                tooling.doc(std::cout, opts.json_diag);
            }
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }

    if (eff.command == Options::Command::EmitHeader || !eff.c_header_path.empty()) {
        try {
            const auto& path = eff.c_header_path.empty() ? eff.output_path : eff.c_header_path;
            write_interop_output(path, CHeader(sema_res.types).emit(prog, sema_res));
            return 0;
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }

    if (opts.emit_bmeta) {
        if (const auto* summary = analysis->bmeta()) std::cout << summary->canonical_json;
    }

    // Native pointer lowering uses a private copy of the checked snapshot.
    std::optional<AstContext> native_ast;
    std::optional<sema::SemaResult> native_sema;
    for (sema::SemTypeId type = 0; type < sema_res.types.size(); ++type) {
        if (!sema_res.types.raw_pointer(type)) continue;
        native_ast.emplace(prog.ast);
        native_sema.emplace(sema_res);
        prepare_pointer_lowering(*native_ast, *native_sema);
        break;
    }
    ir::Lowerer lowerer(native_ast ? *native_ast : prog.ast, native_sema ? *native_sema : sema_res);
    auto ir_mod = lowerer.lower(prog.merged_file);
    for (auto& fn : ir_mod.functions) {
        const auto* symbol = sema_res.symbols.lookup_fn(fn.name);
        if (fn.from_metadata && symbol && symbol->extern_abi == "c") fn.from_metadata = false;
    }

    if (opts.dump_ir) {
        ir::dump_ir(ir_mod, std::cout);
    }

    // 3.5 TIR Static Analysis Gate (Last-Use, CFG, local sub_mgr escape E0240, mgr-graph)
    {
        ir::TirAnalyzer tir_analyzer(diag);
        auto tir_res = tir_analyzer.analyze(ir_mod);
        if (!opts.emit_mgr_graph.empty()) {
            if (opts.emit_mgr_graph == "json") std::cout << tir_res.mgr_graph.to_json();
            else if (opts.emit_mgr_graph == "dot") std::cout << tir_res.mgr_graph.to_dot();
            else std::cout << tir_res.mgr_graph.to_mermaid();
        }
        if (diag.has_errors()) {
            report_diagnostics();
            return 1;
        }
    }

    // 4. Static LLVM 23 + Embedded LLD 23 Backend
    codegen::LlvmBackend backend;
    const codegen::CodegenOptions codegen_opts{.release_opt = opts.release_opt, .opt_level = opts.opt_level};
    if (opts.emit_llvm) {
        std::string llvm_ir;
        std::string err;
        if (!backend.emit_llvm_ir(ir_mod, llvm_ir, err, codegen_opts)) {
            std::cerr << "error[E0300]: " << err << "\n";
            return 1;
        }
        std::cout << llvm_ir;
    }

    if (opts.command == Options::Command::Check || opts.command == Options::Command::Lint) {
        if (opts.json_diag) report_diagnostics();
        return 0;
    }

    const bool launch = eff.command == Options::Command::Run || eff.command == Options::Command::Test;
    std::optional<ScratchDirectory> scratch;
    if (launch) {
        try {
            scratch.emplace(fs::current_path(), ".keel-run-");
        } catch (const std::exception& error) {
            std::cerr << "error: " << error.what() << '\n';
            return 1;
        }
    }
    const fs::path obj_path = launch ? scratch->path / "program.o" : fs::path(eff.output_path + ".stage0.o");
    std::string err;
    if (!backend.compile_object(ir_mod, obj_path.string(), err, codegen_opts)) {
        std::cerr << "error[E0301]: " << err << "\n";
        return 1;
    }

    std::string bin_path = eff.output_path;
    if (launch) {
#if defined(_WIN32)
        bin_path = (scratch->path / "program.exe").string();
#else
        bin_path = (scratch->path / "program").string();
#endif
    }

    if (std::ranges::any_of(ir_mod.functions, [](const auto& fn) {
            return fn.is_extern && (fn.name == "keel_backend_compile_kir" || fn.name == "keel_backend_link_kir");
        })) {
        for (auto& lib : codegen::LlvmBackend::bootstrap_link_libraries()) {
            if (std::ranges::find(eff.extra_libs, lib) == eff.extra_libs.end()) eff.extra_libs.push_back(std::move(lib));
        }
    }
    const bool linked = codegen::LlvmBackend::link_executable(obj_path.string(), bin_path, err, eff.extra_libs);
    std::error_code ec;
    fs::remove(obj_path, ec);
    if (!linked) {
        std::cerr << "error[E0302]: " << err << "\n";
        return 1;
    }

    if (launch) {
        const int rc = codegen::LlvmBackend::run_executable(bin_path, err);
        if (rc < 0 && !err.empty()) std::cerr << "error: " << err << '\n';
        return rc == 0 ? 0 : 1;
    }
    return 0;
}

}  // namespace

int execute(const Options& opts) {
    return execute_impl(opts, nullptr);
}

namespace {

struct HostProject {
    std::vector<std::string> inputs;
    std::string root;
    std::string cwd;
    std::string output;
    ModuleLoader::Overlay overlay;
};

HostProject& host_project(int64_t handle) {
    return *reinterpret_cast<HostProject*>(static_cast<uintptr_t>(handle));
}

thread_local std::string host_project_error;

}  // namespace

extern "C" int64_t keel_host_dispatch_tool(int argc, char** argv) {
    if (argc < 2) return 2;
    const std::string_view command = argv[1];
    constexpr std::string_view tools[] = {
        "init", "fetch", "bindgen", "fmt", "lint", "doc", "inspect", "lsp", "tidy", "cache", "check", "test",
    };
    if (std::ranges::find(tools, command) == std::end(tools)) return 2;
    try {
        if (command == "check")
            return run_check_cli(argc, argv, current_executable_path(argc > 0 ? argv[0] : nullptr));
        return run_cli(argc, argv);
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what() << '\n';
        return 1;
    }
}

extern "C" const char* keel_host_executable_suffix() {
#if defined(_WIN32)
    return ".exe";
#else
    return "";
#endif
}

extern "C" const char* keel_host_os() {
#if defined(_WIN32)
    return "windows";
#elif defined(__APPLE__)
    return "macos";
#else
    return "linux";
#endif
}

extern "C" const char* keel_host_arch() {
#if defined(__aarch64__) || defined(_M_ARM64)
    return "aarch64";
#else
    return "x86_64";
#endif
}

extern "C" int64_t keel_host_create_output_directory(const char* path) {
    std::error_code error;
    fs::create_directories(fs::path(path).parent_path(), error);
    if (error) std::cerr << "error: " << error.message() << '\n';
    return error ? 1 : 0;
}

extern "C" int64_t keel_host_resolve_project(const char* input, const char* command, const char* target,
                                             int64_t system_libs, int64_t eject, int64_t help,
                                             const char* definitions) {
    try {
        auto project = std::make_unique<HostProject>();
        const auto path = *input ? fs::weakly_canonical(fs::absolute(input)) : fs::current_path();
        const bool directory = !*input || fs::is_directory(path);
        auto root = directory ? path : path.parent_path();
        while (!fs::is_regular_file(root / "keel.mod")) {
            if (root == root.parent_path()) {
                root.clear();
                break;
            }
            root = root.parent_path();
        }
        if (root.empty() && directory) throw std::runtime_error("no keel.mod found");
        build::Manifest manifest;
        if (!root.empty()) project->overlay = load_project_overlay(root, manifest);
        project->root = root.generic_string();
        const std::string_view action(command);
        if (!directory) {
            project->inputs.push_back(path.generic_string());
        } else {
            project->cwd = project->root;
            const auto layout = build::synthesize_default_dag(root.string(), manifest);
            if (action == "test") {
                const auto& entry = layout.entry_bin.empty() ? layout.entry_lib : layout.entry_bin;
                if (!entry.empty()) project->inputs.push_back(fs::path(entry).generic_string());
                for (const auto& test : layout.test_files) project->inputs.push_back(fs::path(test).generic_string());
                if (project->inputs.empty()) throw std::runtime_error("no project test sources found");
            } else {
                Options options;
                if (*target) options.target_triple = target;
                options.system_libs = system_libs != 0;
                options.eject_build = eject != 0;
                options.build_help = help != 0;
                std::istringstream flags(definitions);
                for (std::string flag; std::getline(flags, flag);) {
                    const auto equal = flag.find('=');
                    options.define_opts.emplace_back(flag.substr(0, equal),
                        equal == std::string::npos ? "true" : flag.substr(equal + 1));
                }
                const auto entry = resolve_project_entry(options, root, manifest, layout);
                if (!entry.empty()) project->inputs.push_back(fs::path(entry).generic_string());
            }
            if (action == "build" && !project->inputs.empty()) {
                project->output = (root / "keel-out/bin" /
                    (manifest.name + keel_host_executable_suffix())).generic_string();
            }
        }
        return static_cast<int64_t>(reinterpret_cast<uintptr_t>(project.release()));
    } catch (const std::exception& error) {
        host_project_error = error.what();
        return 0;
    }
}

extern "C" const char* keel_host_project_error() { return host_project_error.c_str(); }

extern "C" void keel_host_close_project(int64_t handle) { delete &host_project(handle); }

extern "C" int64_t keel_host_project_input_count(int64_t handle) {
    return static_cast<int64_t>(host_project(handle).inputs.size());
}

extern "C" const char* keel_host_project_input(int64_t handle, int64_t index) {
    return host_project(handle).inputs.at(static_cast<size_t>(index)).c_str();
}

extern "C" const char* keel_host_project_output(int64_t handle) { return host_project(handle).output.c_str(); }
extern "C" const char* keel_host_project_root(int64_t handle) { return host_project(handle).root.c_str(); }
extern "C" const char* keel_host_project_cwd(int64_t handle) { return host_project(handle).cwd.c_str(); }

extern "C" const char* keel_host_source_path(int64_t handle, const char* candidate) {
    if (!handle) return "";
    thread_local std::string path;
    std::error_code error;
    const auto absolute = fs::weakly_canonical(candidate, error);
    if (error || !host_project(handle).overlay.contains(absolute.string())) return "";
    path = absolute.generic_string();
    return path.c_str();
}

extern "C" const char* keel_host_source_text(int64_t handle, const char* path) {
    if (!handle) return "";
    const auto& overlay = host_project(handle).overlay;
    const auto found = overlay.find(fs::path(path).make_preferred().string());
    return found == overlay.end() ? "" : found->second.c_str();
}

}  // namespace keel::driver
