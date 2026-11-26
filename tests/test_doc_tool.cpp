#include "doc_tool.hpp"

#include "keel/sema/json.hpp"

#include <chrono>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#else
#include <unistd.h>
#endif

// The private Stage-0 test binary does not self-host Stage-1. The bridge keeps a
// weak reference to this generated symbol so the same driver library can link
// without embedding the full self-hosted compiler.
extern "C" const char* keel_fn_stage1_analyze_snapshot(const char*, int64_t, int64_t) {
    return nullptr;
}

namespace {

namespace fs = std::filesystem;

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
}

#ifndef KEELC_FIXTURE_DIR
#define KEELC_FIXTURE_DIR "tests/fixtures"
#endif

struct Captured {
    int status = 0;
    std::string out;
    std::string err;
};

template <typename Fn>
Captured capture(Fn&& fn) {
    std::ostringstream out;
    std::ostringstream err;
    auto* old_out = std::cout.rdbuf(out.rdbuf());
    auto* old_err = std::cerr.rdbuf(err.rdbuf());
    struct Restore {
        std::streambuf* out;
        std::streambuf* err;
        ~Restore() {
            std::cout.rdbuf(out);
            std::cerr.rdbuf(err);
        }
    } restore{old_out, old_err};
    const int status = fn();
    return {status, out.str(), err.str()};
}

Captured run_doc(const std::vector<std::string>& arguments) {
    std::vector<std::string> storage{"keelc", "doc"};
    storage.insert(storage.end(), arguments.begin(), arguments.end());
    std::vector<char*> argv;
    argv.reserve(storage.size());
    for (auto& argument : storage) argv.push_back(argument.data());
    return capture([&] { return keel::driver::run_doc_cli(static_cast<int>(argv.size()), argv.data()); });
}

Captured run_doctest(const fs::path& input, const fs::path& compiler) {
    std::vector<std::string> storage{"keelc", "test", "--doc", input.string()};
    std::vector<char*> argv;
    argv.reserve(storage.size());
    for (auto& argument : storage) argv.push_back(argument.data());
    return capture([&] {
        return keel::driver::run_doctest_cli(static_cast<int>(argv.size()), argv.data(), compiler.string());
    });
}

std::string read(const fs::path& path) {
    std::ifstream input(path, std::ios::binary);
    require(static_cast<bool>(input), "could not read " + path.string());
    std::ostringstream text;
    text << input.rdbuf();
    return text.str();
}

void write(const fs::path& path, std::string_view contents) {
    std::error_code error;
    fs::create_directories(path.parent_path(), error);
    std::ofstream output(path, std::ios::binary);
    output.write(contents.data(), static_cast<std::streamsize>(contents.size()));
    require(static_cast<bool>(output), "could not write " + path.string());
}

bool contains(std::string_view text, std::string_view needle) {
    return text.find(needle) != std::string_view::npos;
}

class TempDirectory {
public:
    TempDirectory() {
        std::error_code error;
        auto base = fs::temp_directory_path(error);
        if (error) base = fs::current_path(error);
        path = base / ("keel-doc-test-" + std::to_string(
#if defined(_WIN32)
            _getpid()
#else
            static_cast<long long>(getpid())
#endif
            ) + "-" + std::to_string(
                static_cast<unsigned long long>(std::chrono::steady_clock::now().time_since_epoch().count())));
        fs::create_directories(path, error);
        require(fs::is_directory(path), "could not create temporary directory");
    }

    ~TempDirectory() {
        std::error_code error;
        fs::remove_all(path, error);
    }

    TempDirectory(const TempDirectory&) = delete;
    TempDirectory& operator=(const TempDirectory&) = delete;

    fs::path path;
};

void set_compiler_environment(const fs::path& compiler) {
#if defined(_WIN32)
    _putenv_s("KEELC", compiler.string().c_str());
#else
    setenv("KEELC", compiler.string().c_str(), 1);
#endif
}

const keel::sema::Json* find_symbol(const keel::sema::Json& root, std::string_view name,
                                    std::string_view kind = {}) {
    if (root.at("name").text() == name && (kind.empty() || root.at("kind").text() == kind)) return &root;
    for (const auto& member : root.at("members").items()) {
        if (const auto* found = find_symbol(member, name, kind)) return found;
    }
    return nullptr;
}

const keel::sema::Json* find_top_symbol(const keel::sema::Json& payload, std::string_view name) {
    for (const auto& symbol : payload.at("symbols").items()) {
        if (symbol.at("name").text() == name) return &symbol;
    }
    return nullptr;
}

void test_markdown(const fs::path& package_dir, const fs::path& library) {
    const auto single = run_doc({library.string()});
    require(single.status == 0, "single-file Markdown failed: " + single.err);
    for (const auto* marker : {"# doc_demo_pkg", "## Point", "### origin", "### mirrored",
                               "struct Point", "Horizontal coordinate.", "fn apply_twice",
                               "fn slice_label", "@pure", "@no_alloc", "@no_suspend",
                               "**Variants**", "Ready", "Running(i64)", "Finished { code: i64 }",
                               "impl Describe for Point", "**Deprecated since 1.2.**",
                               "type Pair", "const ORIGIN_X", "## legacy"}) {
        require(contains(single.out, marker), "single-file Markdown missing `" + std::string(marker) + "`");
    }
    require(!contains(single.out, "private_helper"), "Markdown leaked a private helper");

    const auto directory = run_doc({package_dir.string()});
    require(directory.status == 0, "directory Markdown failed: " + directory.err);
    for (const auto* marker : {"## Module lib", "## Module utils", "Utility helpers",
                               "fn clamp", "fn shout", "struct Label", "make_label"}) {
        require(contains(directory.out, marker), "directory Markdown missing `" + std::string(marker) + "`");
    }

    TempDirectory temp;
    const auto output = temp.path / "markdown";
    const auto written = run_doc({package_dir.string(), "-o", output.string()});
    require(written.status == 0, "Markdown directory output failed: " + written.err);
    for (const auto* name : {"INDEX.md", "lib.md", "utils.md"}) {
        require(fs::is_regular_file(output / name), std::string("missing Markdown file ") + name);
    }
    const auto index = read(output / "INDEX.md");
    require(contains(index, "[lib](lib.md)") && contains(index, "[utils](utils.md)"),
            "Markdown index does not link both modules");
    require(contains(read(output / "lib.md"), "# doc_demo_pkg / lib"), "per-module Markdown title is wrong");
    require(contains(read(output / "utils.md"), "# doc_demo_pkg / utils"), "utils Markdown title is wrong");

    const auto file_output = temp.path / "single.md";
    require(run_doc({library.string(), "-o", file_output.string()}).status == 0,
            "single-file Markdown output failed");
    require(contains(read(file_output), "## Point"), "single-file Markdown output is incomplete");
}

void test_json(const fs::path& package_dir, const fs::path& library, const TempDirectory& temp) {
    const auto json = run_doc({package_dir.string(), "--json"});
    require(json.status == 0, "JSON documentation failed: " + json.err);
    const auto root = keel::sema::JsonReader(json.out).read();
    require(root.at("schema_major").number<int>() == 1, "bdoc schema_major must be 1");
    require(root.at("schema_minor").number<int>() == 0, "bdoc schema_minor must be 0");
    require(root.at("kind").text() == "bdoc", "documentation JSON kind must be bdoc");
    const auto& payload = root.at("payload");
    require(payload.at("package").text() == "doc_demo_pkg", "bdoc package name is wrong");
    require(contains(payload.at("package_doc").text(), "Doc Demo Package"), "bdoc package doc is missing");

    const auto* point = find_top_symbol(payload, "Point");
    require(point && point->at("kind").text() == "struct" && point->at("public").flag(),
            "Point struct is missing from bdoc");
    for (const auto* member : {"x", "y", "origin", "mirrored"}) {
        require(find_symbol(*point, member) != nullptr, "Point bdoc member missing `" + std::string(member) + "`");
    }
    const auto* origin = find_symbol(*point, "origin", "function");
    require(origin && origin->at("effect_mask").number<int>() == 7,
            "origin must retain @pure @no_alloc @no_suspend effect mask");
    const auto* status = find_top_symbol(payload, "Status");
    require(status && find_symbol(*status, "Ready") && find_symbol(*status, "Running") &&
            find_symbol(*status, "Finished"), "enum variants are missing from bdoc");
    const auto* describe = find_top_symbol(payload, "Describe");
    require(describe && find_symbol(*describe, "Output") && find_symbol(*describe, "describe"),
            "trait methods and associated types are missing from bdoc");
    const auto* legacy = find_top_symbol(payload, "legacy");
    require(legacy && legacy->at("deprecated").at("since").text() == "1.2" &&
            legacy->at("deprecated").at("note").text() == "Use `fresh` instead" &&
            legacy->at("deprecated").at("replace_with").text() == "fresh",
            "deprecation metadata is missing from bdoc");

    const auto output = temp.path / "doc.bdoc";
    const auto written = run_doc({library.string(), "--json", "-o", output.string()});
    require(written.status == 0, "JSON file output failed: " + written.err);
    const auto single = run_doc({library.string(), "--format=json"});
    require(single.status == 0 && read(output) == single.out,
            "JSON file output must match stdout for the same input");
}

void test_html(const fs::path& package_dir, const TempDirectory& temp) {
    const auto site = temp.path / "site";
    const auto result = run_doc({package_dir.string(), "--html", "-o", site.string()});
    require(result.status == 0, "HTML documentation failed: " + result.err);
    for (const auto* name : {"index.html", "lib.html", "utils.html", "search-index.json", "style.css", "search.js"}) {
        require(fs::is_regular_file(site / name), std::string("missing HTML artifact ") + name);
    }
    const auto index = read(site / "index.html");
    const auto lib = read(site / "lib.html");
    const auto utils = read(site / "utils.html");
    require(contains(index, "id=\"search\"") && contains(index, "lib.html") && contains(index, "utils.html"),
            "HTML index is missing search or module navigation");
    require(contains(index, "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;"),
            "HTML did not entity-escape documentation");
    require(!contains(index, "<script>alert") && !contains(lib, "<script>alert"),
            "HTML documentation contains raw script markup");
    require(contains(lib, "&amp; &quot;quotes&quot;") && contains(lib, "&#39;apostrophes&#39;"),
            "HTML did not escape ampersands and quotes");
    for (const auto* marker : {"id=\"struct.Point\"", "id=\"fn.Point.origin\"", "id=\"enum.Status\"",
                               "id=\"trait.Describe\"", "class=\"kw\"", "class=\"effect\"",
                               "href=\"utils.html#struct.Label\"", "href=\"#struct.Point\""}) {
        require(contains(lib, marker), "lib.html missing `" + std::string(marker) + "`");
    }
    require(contains(utils, "id=\"struct.Label\"") && contains(utils, "id=\"fn.clamp\""),
            "utils.html is missing documented symbols");

    const auto search = keel::sema::JsonReader(read(site / "search-index.json")).read();
    bool point_entry = false;
    bool origin_entry = false;
    bool cross_module = false;
    for (const auto& entry : search.items()) {
        point_entry = point_entry || (entry.at("name").text() == "Point" &&
            entry.at("url").text() == "lib.html#struct.Point" &&
            entry.at("signature").text() == "struct Point");
        origin_entry = origin_entry || (entry.at("name").text() == "origin" &&
            entry.at("url").text() == "lib.html#fn.Point.origin");
        cross_module = cross_module || (entry.at("name").text() == "make_label" &&
            contains(entry.at("signature").text(), "Label"));
    }
    require(point_entry && origin_entry && cross_module,
            "search-index.json does not cover symbols, anchors, or cross-module types");
}

void test_doctests(const fs::path& package_dir, const fs::path& compiler, const TempDirectory& temp) {
    const auto result = run_doctest(package_dir, compiler);
    require(result.status == 0, "fixture doc-tests failed:\n" + result.out + result.err);
    require(contains(result.out, "running 6 doc-tests"), "doc-test runner did not discover all snippets");
    require(contains(result.out, "doc-test result: ok. 5 passed; 0 failed; 1 ignored"),
            "doc-test summary counts are wrong:\n" + result.out);
    require(contains(result.out, " ... ok\n") && contains(result.out, " ... ignored\n"),
            "doc-test status lines are missing");
    require(!contains(result.out, " ... FAILED"), "valid fixture reported a failed doc-test");

    const auto broken_dir = temp.path / "broken";
    const auto broken = broken_dir / "lib.keel";
    write(broken,
          "//! Broken documentation fixture.\n"
          "package broken\n"
          "\n"
          "/// ```keel\n"
          "/// let value: i64 = \"not an integer\"\n"
          "/// ```\n"
          "pub fn value() -> i64 { 1 }\n");
    const auto failure = run_doctest(broken, compiler);
    require(failure.status == 1, "broken doc-test must return exit status 1");
    require(contains(failure.out, "0 passed; 1 failed; 0 ignored") &&
            contains(failure.out, "doc-test result: FAILED"),
            "broken doc-test summary is wrong:\n" + failure.out);
}

}  // namespace

int main(int argc, char** argv) {
    if (argc < 2) {
        std::cerr << "usage: test_doc_tool <path-to-keelc> [fixtures-dir]\n";
        return 2;
    }
    try {
        const auto compiler = fs::absolute(argv[1]);
        require(fs::is_regular_file(compiler), "keelc executable does not exist: " + compiler.string());
        set_compiler_environment(compiler);

        fs::path fixtures = argc > 2 ? fs::path(argv[2]) : fs::path(KEELC_FIXTURE_DIR);
        const auto package_dir = fixtures / "doc_demo_pkg";
        const auto library = package_dir / "src" / "lib.keel";
        require(fs::is_regular_file(library), "fixture package is missing: " + library.string());

        TempDirectory temp;
        test_markdown(package_dir, library);
        test_json(package_dir, library, temp);
        test_html(package_dir, temp);
        test_doctests(package_dir, compiler, temp);
        std::cout << "test_doc_tool: PASS\n";
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "test_doc_tool: FAIL: " << error.what() << '\n';
        return 1;
    }
}
