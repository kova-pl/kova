#include "ui_build.hpp"
#include "ssr_initial_state.hpp"

#include "keel/obs/agent_stream.hpp"
#include "keel/view_backend/html_emitter.hpp"
#include "keel/view_backend/kview_wire.hpp"

#include <algorithm>
#include <iostream>
#include <set>

namespace keel::ui_tool {
namespace fs = std::filesystem;
namespace {

using view_backend::SsrBuffer;
using view_backend::SsrRenderResult;
using view_backend::ViewHirUnit;

constexpr auto check_usage = "usage: keel-ui check <source-or-dir> [--emit-view-hir=<path>] "
                             "[--emit-state-schemas=<path>] [--format=json] [--target=<triple>]\n";
constexpr auto build_usage = "usage: keel-ui build <source-or-dir> [--target=web|macos|linux|windows] "
                             "[-o <out>] [--emit-view-hir=<path>] [keelc build args...]\n";

struct Options {
    fs::path input, output, view_hir, schemas;
    std::string target;
    Arguments extra;
    bool json = false;
};

Options parse_options(const Arguments& args, bool build) {
    Options opts;
    for (size_t i = 0; i < args.size(); ++i) {
        const std::string_view arg = args[i];
        const auto value = [&] {
            const auto equal = arg.find('=');
            if (equal != arg.npos && equal + 1 < arg.size()) return arg.substr(equal + 1);
            throw std::invalid_argument("missing value for " + std::string(arg));
        };
        if (arg.starts_with("--emit-view-hir=")) opts.view_hir = value();
        else if (!build && arg.starts_with("--emit-state-schemas=")) opts.schemas = value();
        else if (arg.starts_with("--target=")) opts.target = value();
        else if (arg == "-o" && build && i + 1 < args.size()) opts.output = args[++i];
        else if (!build && (arg == "--format=json" || arg == "--json")) opts.json = true;
        else if (opts.input.empty() && !arg.starts_with('-')) opts.input = arg;
        else if (build) opts.extra.push_back(args[i]);
        else throw std::invalid_argument("unexpected argument '" + args[i] + "'");
    }
    if (opts.input.empty()) throw std::invalid_argument("expected a source file or directory");
    return opts;
}

void print_diagnostics(const std::vector<Diagnostic>& diagnostics, bool json) {
    obs::JsonValue::Array entries;
    for (const auto& d : diagnostics) {
        if (json) {
            using obs::JsonValue;
            entries.push_back(JsonValue::object({
                {"code", JsonValue::string(d.code)}, {"message", JsonValue::string(d.message)},
                {"file", JsonValue::string(d.file)}, {"severity", JsonValue::string(d.severity)},
                {"line", JsonValue::integer(d.line)}, {"col", JsonValue::integer(d.col)},
                {"end_line", JsonValue::integer(d.end_line)}, {"end_col", JsonValue::integer(d.end_col)},
            }));
        } else {
            if (!d.file.empty()) std::cerr << d.file << ':' << d.line << ':' << d.col << ": ";
            std::cerr << d.severity << '[' << d.code << "]: " << d.message << '\n';
        }
    }
    if (json)
        std::cout << obs::JsonValue::object({{"diagnostics", obs::JsonValue::array(std::move(entries))}}).serialize()
                  << '\n';
}

std::string compiler_target(const std::string& target) {
#if defined(__aarch64__) || defined(_M_ARM64)
    constexpr std::string_view arch = "aarch64";
#else
    constexpr std::string_view arch = "x86_64";
#endif
    if (target == "web") return "wasm32-unknown-unknown";
    if (target == "macos") return std::string(arch) + "-apple-darwin";
    if (target == "linux") return std::string(arch) + "-unknown-linux-gnu";
    if (target == "windows") return std::string(arch) + "-pc-windows-msvc";
    return target;
}

struct WebView {
    const ViewHirUnit& unit;
    view_backend::SsrCompiledView ssr;
    std::unique_ptr<SsrInitialState> initial;
    std::string html;
    bool rendered = false;
};
using WebViews = std::map<uint64_t, WebView>;

SsrRenderResult render_web_view(WebViews& views, WebView& view, std::set<uint64_t>& active) {
    if (view.rendered) return SsrRenderResult::Ok;
    if (!active.insert(view.unit.view_id).second) return SsrRenderResult::InvalidData;
    for (const auto& child : view.unit.child_imports) {
        const auto found = views.find(child.child_view_id);
        if (found == views.end()) return SsrRenderResult::InvalidData;
        const auto result = render_web_view(views, found->second, active);
        if (result != SsrRenderResult::Ok) return result;
    }
    active.erase(view.unit.view_id);

    using namespace view_backend;
    struct RenderContext {
        const WebViews& views;
        SsrDataSource initial;
    } context{views, view.initial ? view.initial->context().data : SsrDataSource{}};
    SsrDataSource data;
    data.context = &context;
    if (view.initial) {
        data.read_field = [](void* ctx, const FieldImport& field, const SsrRowScope* row) noexcept {
            const auto& initial = static_cast<const RenderContext*>(ctx)->initial;
            return initial.read_field(initial.context, field, row);
        };
        data.read_signal = [](void* ctx, uint64_t handle, const SsrRowScope* row, SsrValue& value) noexcept {
            const auto& initial = static_cast<const RenderContext*>(ctx)->initial;
            return initial.read_signal(initial.context, handle, row, value);
        };
    }
    data.render_child = [](void* ctx, const view_backend::ChildViewImport& child,
                           const view_backend::SsrRowScope*, SsrBuffer& buffer) noexcept {
        const auto& units = static_cast<const RenderContext*>(ctx)->views;
        const auto found = units.find(child.child_view_id);
        if (found == units.end()) return SsrRenderResult::InvalidData;
        return buffer.write(found->second.html) ? SsrRenderResult::Ok : SsrRenderResult::OutputRejected;
    };
    SsrBuffer sink([](void* ctx, std::string_view bytes) noexcept {
        try {
            static_cast<std::string*>(ctx)->append(bytes);
            return true;
        } catch (...) {
            return false;
        }
    }, &view.html);
    std::vector<char> scratch;
    for (;;) {
        const auto result = view_backend::render_ssr_stream(view.ssr, data, sink);
        if (result != SsrRenderResult::ScratchExhausted) {
            view.rendered = result == SsrRenderResult::Ok;
            return result;
        }
        scratch.resize(scratch.empty() ? 8192 : scratch.size() * 2);
        data.scratch = scratch;
        view.html.clear();
        sink.reset();
    }
}

void emit_web(const LowerResult& lowered, const fs::path& output, const fs::path& loader) {
    if (lowered.views.empty()) throw std::runtime_error("no views to build");
    WebViews views;
    std::set<uint64_t> children;
    for (const auto& unit : lowered.views) {
        std::unique_ptr<SsrInitialState> initial;
        if (const auto it = lowered.initial_values.find(unit.view_id); it != lowered.initial_values.end())
            initial = std::make_unique<SsrInitialState>(unit, it->second);
        auto ssr = compile_view_hir_to_ssr(unit, initial ? initial->context().options
                                                        : view_backend::SsrCompileOptions{});
        views.emplace(unit.view_id, WebView{unit, std::move(ssr), std::move(initial), {}});
        for (const auto& child : unit.child_imports) children.insert(child.child_view_id);
    }
    std::string html, css;
    std::set<uint64_t> active;
    std::vector<std::pair<std::string, std::vector<uint8_t>>> modules;
    for (auto& [id, view] : views) {
        if (render_web_view(views, view, active) != SsrRenderResult::Ok)
            throw std::runtime_error("cannot render SSR for " + view.unit.fn_name);
        if (!children.contains(id)) html += view.html;
        css += view.ssr.css();
        view_backend::KviewEncodeOptions options;
        options.html = view_backend::KviewHtml{{view.html}, {std::string(view.ssr.css())}};
        modules.emplace_back(std::to_string(id) + ".kview", encode_kview_module(view.unit, options));
    }

    fs::create_directories(output);
    for (const auto& [name, bytes] : modules)
        write_file(output / name, {reinterpret_cast<const char*>(bytes.data()), bytes.size()});
    write_file(output / "app.css", css);
    write_file(output / "index.html",
        "<!doctype html><html><head><meta charset=\"utf-8\">"
        "<link rel=\"stylesheet\" href=\"app.css\"></head><body>" + html + "</body></html>\n");
    fs::copy_file(loader, output / loader.filename(), fs::copy_options::overwrite_existing);
}

} // namespace

fs::path resume_loader(const KeelcClient& client) {
    const fs::path relative = "std/wasm/loader/keel-ui-resume.mjs";
    const auto installed = fs::weakly_canonical(client.executable()).parent_path().parent_path() / relative;
    if (fs::is_regular_file(installed)) return installed;
    return fs::path(KEEL_UI_SOURCE_ROOT) / relative;
}

int run_check(const KeelcClient& client, const Arguments& args) {
    if (std::ranges::find(args, "--help") != args.end() || std::ranges::find(args, "-h") != args.end()) {
        std::cout << check_usage;
        return 0;
    }
    const auto opts = parse_options(args, false);
    const ScratchDirectory scratch;
    const auto analysis = scratch.path() / "analysis.json";
    const auto result = client.check(opts.input, analysis, opts.target, {}, opts.json);
    if (result.status != 0) {
        if (opts.json) {
            std::cout << result.out;
            std::cerr << result.err;
        } else {
            std::cerr << result.out << result.err;
        }
        return result.status;
    }
    const auto lowered = lower_analysis_file(analysis);
    if (!lowered.ok()) {
        print_diagnostics(lowered.diagnostics, opts.json);
        return 1;
    }
    if (!opts.view_hir.empty()) write_file(opts.view_hir, lowered.view_hir_jsonl);
    if (!opts.schemas.empty()) write_file(opts.schemas, lowered.state_catalog.catalog_jsonl);
    return 0;
}

int run_build(const KeelcClient& client, const Arguments& args, const fs::path& tool_directory) {
    if (std::ranges::find(args, "--help") != args.end() || std::ranges::find(args, "-h") != args.end()) {
        std::cout << build_usage;
        return 0;
    }
    const auto opts = parse_options(args, true);
    const auto target = compiler_target(opts.target);
    const bool web = opts.target == "web";
    if (web || !opts.view_hir.empty()) {
        const ScratchDirectory scratch;
        const auto analysis = scratch.path() / "analysis.json";
        const auto result = client.check(opts.input, analysis, target);
        if (result.status != 0) {
            std::cerr << result.out << result.err;
            return result.status;
        }
        const auto lowered = lower_analysis_file(analysis);
        if (!lowered.ok()) {
            print_diagnostics(lowered.diagnostics, false);
            return 1;
        }
        if (web) emit_web(lowered, opts.output.empty() ? fs::path("keel-out/web") : opts.output, resume_loader(client));
        if (!opts.view_hir.empty()) write_file(opts.view_hir, lowered.view_hir_jsonl);
        if (web) return 0;
    }

    Arguments build{"build", opts.input.string()};
    if (!target.empty()) build.push_back("--target=" + target);
    if (!opts.output.empty()) {
        build.emplace_back("-o");
        build.push_back(opts.output.string());
    }
    auto runtime = tool_directory / "libkeel_kview_rt.a";
    if (!fs::is_regular_file(runtime)) runtime = tool_directory.parent_path() / "lib/libkeel_kview_rt.a";
    if (fs::is_regular_file(runtime)) build.push_back("--link-lib=" + runtime.string());
    build.insert(build.end(), opts.extra.begin(), opts.extra.end());
    const auto result = client.run(build);
    std::cout << result.out;
    std::cerr << result.err;
    return result.status;
}

} // namespace keel::ui_tool
