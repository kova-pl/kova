#include "keel/driver/driver.hpp"
#include "c_interop.hpp"
#include "semantic_tooling.hpp"

#include "keel/codegen/llvm_backend.hpp"
#include "keel/common/diag.hpp"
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
#include <sstream>
#include <string_view>

namespace keel::driver {
namespace {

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
        << "  keelc check <file.keel> [--syntax-only] [--format=json] [--dump-ast] [--dump-ir] [--emit-llvm]\n"
        << "  keelc build <file.keel> [-o <output>] [--emit-llvm] [--dump-ir] [optimization]\n"
        << "  keelc build --emit-c-header <out.h> <file.keel>\n"
        << "  keelc emit-header <file.keel> -o <out.h>\n"
        << "  keelc bindgen <file.h> [-o <out.keel>]\n"
        << "  keelc doc     <file.keel> [--json] [-o <output>]\n"
        << "  keelc lint    <file.keel> [--format=json]\n"
        << "  keelc inspect <file.keel>\n"
        << "  keelc run   <file.keel> [--emit-llvm] [--dump-ir] [optimization]\n"
        << "  keelc fmt   <file.keel> [--check]\n"
        << "Optimization: -O0 (default), -O2, -O3, or --opt=0/2/3.\n"
        << "  --release selects -O3 unless an explicit level is supplied.\n";
}

}  // namespace

const sema::BmetaSummary* SemanticAnalysis::bmeta() const {
    if (!semantics || diagnostics.has_errors()) return nullptr;
    std::call_once(bmeta_once_, [&] {
        bmeta_.emplace(sema::BmetaEmitter::emit(program.merged_file, program.ast, *semantics));
    });
    return &*bmeta_;
}

SemanticQuerySession::Engine::Publication SemanticQuerySession::analyze(
    const std::string& entry, SemanticQueryOptions options, std::stop_token subscriber) {
    if (subscriber.stop_requested()) return {};
    const auto revision = engine_.reserve_revision();
    auto pending = std::make_shared<SemanticAnalysis>();
    ModuleLoader loader(pending->diagnostics, subscriber);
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

int execute(const Options& opts) {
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
    if (opts.command == Options::Command::Init) {
        std::string name = opts.input_path.empty() ? "keel_app" : opts.input_path;
        std::string err;
        if (!build::init_package(".", name, opts.init_mode, err)) {
            std::cerr << "error: " << err << "\n";
            return 1;
        }
        if (opts.init_mode != "work") {
            const auto path = opts.init_mode == "lib" ? "src/lib.keel" : "src/main.keel";
            std::ostringstream source;
            {
                std::ifstream input(path);
                source << input.rdbuf();
            }
            std::ofstream output(path);
            output << Formatter::insert_return_arrows(SourceFile(path, source.str()));
            if (!output) {
                std::cerr << "error: cannot write " << path << "\n";
                return 1;
            }
        }
        return 0;
    }
    Options eff = opts;
    if (eff.command != Options::Command::Fmt && eff.input_path.empty() && std::filesystem::exists("keel.mod")) {
        std::ifstream mf("keel.mod");
        std::ostringstream mb;
        mb << mf.rdbuf();
        build::Manifest mod;
        std::string err;
        if (!build::parse_keel_mod(mb.str(), mod, err)) {
            std::cerr << "error: " << err << "\n";
            return 1;
        }
        build::TargetTriple triple;
        if (!build::TargetTriple::parse(eff.target_triple, triple)) {
            std::cerr << "error: invalid target triple `" << eff.target_triple << "`\n";
            return 1;
        }
        triple.system_libs = eff.system_libs;
        if (!build::validate_links_native_unique({mod}, err)) {
            std::cerr << "error: " << err << "\n";
            return 1;
        }
        if (std::filesystem::exists("build.keel") && !eff.eject_build) {
            std::ifstream bf("build.keel");
            std::ostringstream bbuf;
            bbuf << bf.rdbuf();
            build::StepDag step_dag;
            build::BuildOptions bopts;
            build::BuildEvalResult eval_res;
            if (!build::evaluate_build_keel(bbuf.str(), mod, triple.str(), step_dag, bopts, eval_res, err)) {
                std::cerr << "error: " << err << "\n";
                return 1;
            }
            if (eff.build_help) {
                std::cout << bopts.render_help();
                return 0;
            }
            for (const auto& [k, v] : eff.define_opts) {
                if (!bopts.apply_flag(k, v, err)) {
                    std::cerr << "error: " << err << "\n";
                    return 1;
                }
            }
            std::filesystem::create_directories(".keel-cache");
            {
                std::ofstream cfg_out(".keel-cache/build_cfg.keel");
                cfg_out << Formatter::insert_return_arrows(SourceFile("build_cfg.keel", bopts.emit_build_cfg_keel()));
            }
            {
                std::ofstream key_out(".keel-cache/graph.key");
                key_out << eval_res.graph_key.to_hex() << "\n";
            }
            eff.input_path = eval_res.entry_source;
        } else {
            auto dag = build::synthesize_default_dag(".", mod);
            if (eff.eject_build) {
                std::ofstream bf("build.keel");
                bf << Formatter::insert_return_arrows(SourceFile("build.keel", build::eject_build_keel(mod, dag)));
                return 0;
            }
            eff.input_path = !dag.entry_bin.empty() ? dag.entry_bin : dag.entry_lib;
        }
        if (eff.output_path == "a.out" && !mod.name.empty()) {
            std::filesystem::create_directories("keel-out/bin");
            eff.output_path = "keel-out/bin/" + mod.name;
        }
    }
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
    const auto [snapshot, analysis] = compiler.analyze(eff.input_path, std::move(query));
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
            write_interop_output(path, CHeader(sema_res).emit(prog));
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

    namespace fs = std::filesystem;
    const fs::path obj_path = eff.command == Options::Command::Build
        ? fs::path(eff.output_path + ".stage0.o") : fs::current_path() / ".keelc_stage0.o";
    std::string err;
    if (!backend.compile_object(ir_mod, obj_path.string(), err, codegen_opts)) {
        std::cerr << "error[E0301]: " << err << "\n";
        return 1;
    }

    std::string bin_path = eff.output_path;
    bool temp_bin = false;
    if (opts.command == Options::Command::Run || opts.command == Options::Command::Test) {
#if defined(_WIN32)
        bin_path = (fs::current_path() / ".keelc_run_bin.exe").string();
#else
        bin_path = (fs::current_path() / ".keelc_run_bin").string();
#endif
        temp_bin = true;
    }

    if (std::ranges::any_of(ir_mod.functions, [](const auto& fn) {
            return fn.is_extern && fn.name == "keel_backend_compile_kir";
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

    if (opts.command == Options::Command::Run || opts.command == Options::Command::Test) {
        const std::string run_cmd = "\"" + bin_path + "\"";
        const int rc = std::system(run_cmd.c_str());
        if (temp_bin) fs::remove(bin_path, ec);
        return rc == 0 ? 0 : 1;
    }
    return 0;
}

}  // namespace keel::driver
