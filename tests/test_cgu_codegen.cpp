#include "keel/build/registry.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/codegen/target_abi.hpp"
#include "keel/codegen/kir_analysis.hpp"
#include "keel/common/target.hpp"
#if KEEL_TEST_LEGACY_STAGE0
#include "keel/frontend/lexer.hpp"
#include "keel/frontend/parser.hpp"
#include "keel/ir/lower.hpp"
#endif

#include <llvm/Object/ObjectFile.h>
#include <llvm/Support/Error.h>

#include <bit>
#include <cstdlib>
#include <charconv>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <string_view>
#include <vector>

#if defined(_WIN32)
#include <process.h>
#define KEEL_GETPID _getpid
#else
#include <unistd.h>
#define KEEL_GETPID getpid
#endif

extern "C" const char* keel_backend_last_timings_json(void);

namespace {

int failures = 0;

void check(bool condition, const std::string& label) {
    std::cout << (condition ? "PASS " : "FAIL ") << label << '\n';
    if (!condition) ++failures;
}

int64_t json_integer(std::string_view json, std::string_view key) {
    const auto needle = "\"" + std::string(key) + "\":";
    const auto position = json.find(needle);
    if (position == std::string_view::npos) return -1;
    const auto start = position + needle.size();
    const auto end = json.find_first_of(",}", start);
    if (end == std::string_view::npos) return -1;
    int64_t value = 0;
    const auto text = json.substr(start, end - start);
    const auto result = std::from_chars(text.data(), text.data() + text.size(), value);
    if (result.ec != std::errc{}) return -1;
    return value;
}

std::string read_text(const std::filesystem::path& path) {
    std::ifstream input(path, std::ios::binary);
    std::ostringstream contents;
    contents << input.rdbuf();
    return contents.str();
}

#if KEEL_TEST_LEGACY_STAGE0
void test_modal_reference_llvm() {
    const keel::SourceFile source("modal_codegen.keel", R"(
enum Choice { Value(i64), Empty }
fn query(a: ref Choice, b: ref mut Choice, c: ref frozen Choice, optional: Option[ref Choice]) -> i64 {
    return match a { Choice.Value(n) => n, Choice.Empty => 0 }
}
fn overwrite(value: ref mut Choice, alias: ref mut Choice) -> i64 {
    return match *value {
        Choice.Value(n) => { *alias = Choice.Empty; n },
        Choice.Empty => 0,
    }
}
)");
    keel::DiagEngine diagnostics;
    keel::AstContext ast;
    const auto tokens = keel::Lexer(source, diagnostics).tokenize();
    const auto file = keel::Parser(source, tokens, ast, diagnostics).parse_file();
    if (diagnostics.has_errors()) {
        diagnostics.emit_human(source, std::cerr);
        check(false, "Stage-0 parses modal references");
        return;
    }
    const auto sema = keel::sema::Checker(ast, diagnostics).check(file);
    if (diagnostics.has_errors()) {
        diagnostics.emit_human(source, std::cerr);
        check(false, "Stage-0 checks modal references");
        return;
    }
    const auto module = keel::ir::Lowerer(ast, sema).lower(file);
    std::string ir, error;
    keel::codegen::LlvmBackend backend;
    check(backend.emit_llvm_ir(module, ir, error), "modal LLVM verifies " + error);
    check(ir.find("ptr nonnull %a, ptr nonnull %b, ptr nonnull %c, ptr %optional") != std::string::npos,
          "all managed reference capabilities use nonnull pointers and Option keeps its null niche");
    check(ir.find("!nonnull") != std::string::npos && ir.find("RefCell") == std::string::npos &&
              ir.find("keel_chunk_mgr_validate") == std::string::npos,
          "normal reference reads carry nonnull metadata with no runtime generation guard");
    check(ir.find("match.snapshot") != std::string::npos && ir.find("pattern.enum") != std::string::npos,
          "enum match snapshots the tag and payload into stack storage");
}

void test_cleanup_llvm() {
    const keel::SourceFile source("cleanup_codegen.keel", R"(
struct Resource { id: i64 }
impl Resource { fn destroy(self) { print_i64(self.id) } }
fn release(consume: bool) -> Result[void, i64] {
    using let resource = Resource { id: 1 }
    errdefer print_i64(2)
    if consume { resource.destroy(); return Err(3) }
    return Ok(void)
}
fn normal() { errdefer print_i64(9) }
)");
    keel::DiagEngine diagnostics;
    keel::AstContext ast;
    const auto tokens = keel::Lexer(source, diagnostics).tokenize();
    const auto file = keel::Parser(source, tokens, ast, diagnostics).parse_file();
    const auto sema = keel::sema::Checker(ast, diagnostics).check(file);
    if (diagnostics.has_errors()) {
        diagnostics.emit_human(source, std::cerr);
        check(false, "Stage-0 checks cleanup codegen fixture");
        return;
    }
    const auto module = keel::ir::Lowerer(ast, sema).lower(file);
    keel::codegen::LlvmBackend backend;
    std::string llvm, error;
    check(backend.emit_llvm_ir(module, llvm, error), "cleanup LLVM verifies " + error);
    check(llvm.find("alloca { ptr, ptr, ptr, i32, i32 }") != std::string::npos &&
          llvm.find("call void @keel_cleanup_push") != std::string::npos &&
          llvm.find("call void @keel_cleanup_disarm") != std::string::npos &&
          llvm.find("call zeroext i1 @keel_task_is_canceled") != std::string::npos &&
          llvm.find("call void @keel_cleanup_unwind_to") != std::string::npos,
          "using and errdefer use intrusive runtime cleanup nodes");
    check(llvm.find("landingpad") == std::string::npos && llvm.find("@malloc(") == std::string::npos &&
          llvm.find("nounwind") != std::string::npos, "cleanup thunks use stack storage and nounwind");
}
#endif

void test_cleanup_kir_compatibility() {
    const std::string word = "EXT keel_cleanup_push void i64 i32 i64 i64\n";
    const std::string typed = "EXT keel_cleanup_push void i64 i32 (fnptr:((i64),(i32)):(void)) i64\n";
    constexpr std::string_view callbacks = R"(FN cleanup void context:i64 reason:i32
ENDFN
FN main i64
EXPR (call keel_cleanup_push (int 0) (scalar i32 1) (FN_ADDR (fnptr:((i64),(i32)):(void)) cleanup) (int 0))
EXPR (call keel_cleanup_push (int 0) (scalar i32 3) (int 0) (int 0))
RET (int 0)
ENDFN
)";
    for (const auto& declarations : {word + typed, typed + word}) {
        keel::kir::TypePool types;
        keel::ir::IrModule module;
        std::string error;
        const bool parsed = keel::codegen::deserialize_kir_module("KIR 2\n" + declarations +
            std::string(callbacks), types, module, error);
        check(parsed, "KIR accepts both runtime cleanup declarations in either order " + error);
        if (!parsed) continue;
        std::string llvm;
        check(keel::codegen::LlvmBackend().emit_llvm_ir(module, llvm, error), "paired cleanup LLVM verifies " + error);
        check(llvm.contains("declare void @keel_cleanup_push(i64, i32, i64, i64)") &&
              llvm.contains("ptrtoint (ptr @keel_fn_cleanup to i64)"),
              "mixed cleanup declarations normalize to the existing word ABI");
    }

    const auto rejected = [&](const std::string& kir, std::string_view message) {
        keel::kir::TypePool types;
        keel::ir::IrModule module;
        std::string error;
        return !keel::codegen::deserialize_kir_module("KIR 2\n" + kir, types, module, error) &&
            error.contains(message);
    };
    check(rejected(word + word, "duplicate function"), "identical cleanup declarations still diagnose duplicates");
    check(rejected(word + "EXT keel_cleanup_push void i64 i32 (fnptr:((i32),(i32)):(void)) i64\n",
                   "duplicate function"), "cleanup compatibility requires the exact callback signature");
    check(rejected(typed + std::string(callbacks), "expected"),
          "the typed cleanup declaration alone rejects word callback operands");
}

void test_isolate_kir_validation() {
    const std::string body = R"KIR(STRUCT Receiver value:i64
STRUCT TrapPcs
ATTR struct TrapPcs c_array 8 usize
STRUCT TrapInfo kind:enum:TrapKind message:str pcs:struct:TrapPcs pc_count:u32 holding_shared_lock:bool
FN body i64 self:struct:Receiver
RET (field (var self) value 0)
ENDFN
FN main i64
EXPR (ISOLATE res:i64:struct:TrapInfo body (struct Receiver value=(int 1)))
RET (int 0)
ENDFN
)KIR";
    const auto validate = [](std::string_view kir, std::string_view expected_error, std::string_view label) {
        keel::sema::TypePool types;
        keel::ir::IrModule module;
        std::string error;
        const bool parsed = keel::codegen::deserialize_kir_module(kir, types, module, error);
        check(parsed == expected_error.empty() && error.contains(expected_error), std::string(label) + " " + error);
    };
    const auto kir = "KIR 2\nENUM TrapKind RuntimeTrap ExplicitPanic\n" + body;
    validate(kir, "", "KIR ISOLATE accepts a by-value receiver and unit trap kinds");
    validate(kir + "ATTR fn body borrow_mut_self\n", "incompatible isolate body signature body",
             "KIR ISOLATE rejects a borrowed mutable receiver");
    validate("KIR 2\nENUM TrapKind RuntimeTrap ExplicitPanic(ref:Receiver)\n" + body,
             "isolate trap kind variants must be payload-free", "KIR ISOLATE rejects a trap kind with a payload");
}

std::string build_synthetic_kir(bool mutate_helper) {
    std::ostringstream kir;
    kir << "KIR 2\n";
    for (int function = 0; function < 200; ++function) {
        kir << "FN helper_" << function << " i64 x:i64\n";
        for (int step = 0; step < 50; ++step) {
            int value = step + 1;
            if (mutate_helper && function == 97 && step == 0) value += 1;
            kir << "LET v" << step << " i64 (bin + "
                << (step == 0 ? "(var x)" : "(var v" + std::to_string(step - 1) + ")")
                << " (int " << value << "))\n";
        }
        if (function + 1 < 200)
            kir << "RET (call helper_" << (function + 1) << " (var v49))\n";
        else
            kir << "RET (var v49)\n";
        kir << "ENDFN\n";
    }
    kir << "FN main i64\n";
    kir << "LET result i64 (call helper_0 (int 1))\n";
    kir << "EXPR (call print_i64 (var result))\n";
    kir << "RET (int 0)\n";
    kir << "ENDFN\n";
    return kir.str();
}

std::string build_located_kir(std::string_view file, int shifted_function = -1,
                              int line_delta = 0) {
    std::ostringstream kir;
    kir << "KIR 2\n";
    kir << "; @file 0 \"" << file << "\"\n";
    constexpr int kFunctions = 64;
    for (int function = 0; function < kFunctions; ++function) {
        const int declaration_line = 1000 + function * 10;
        const int statement_line = declaration_line + 2;
        const int shifted_line = function == shifted_function
            ? statement_line + line_delta
            : statement_line;
        kir << "; @loc 0 " << declaration_line << " 1\n";
        kir << "FN helper_" << function << " i64 x:i64\n";
        kir << "; @loc 0 " << shifted_line << " 2\n";
        kir << "LET v i64 (bin + (var x) (int " << (function + 1) << "))\n";
        if (function + 1 < kFunctions)
            kir << "RET (call helper_" << (function + 1) << " (var v))\n";
        else
            kir << "RET (var v)\n";
        kir << "ENDFN\n";
    }
    kir << "FN main i64\n";
    kir << "LET result i64 (call helper_0 (int 1))\n";
    kir << "RET (var result)\n";
    kir << "ENDFN\n";
    return kir.str();
}

int run_and_capture(const std::filesystem::path& executable, std::string& output) {
    const auto capture = executable.string() + ".stdout";
    const auto command = "\"" + executable.string() + "\" > \"" + capture + "\" 2>&1";
    const int raw = std::system(command.c_str());
#if defined(_WIN32)
    const int code = raw;
#else
    const int code = raw == -1 ? -1 : (raw >> 8) & 0xff;
#endif
    output = read_text(capture);
    std::error_code error;
    std::filesystem::remove(capture, error);
    return code;
}

struct LinkResult {
    int code = -1;
    int64_t total = 0;
    int64_t hits = 0;
    int64_t misses = 0;
    double codegen_ms = 0;
    std::string timings;
};

LinkResult build_kir(const std::string& kir, const std::filesystem::path& executable,
                     const char* keep_object, int level = 0, bool retain_debug = false,
                     bool verify_llvm = false) {
    const int code = static_cast<int>(keel_backend_link_kir_ex(
        kir.c_str(), executable.string().c_str(), keep_object, level, 0, nullptr, verify_llvm ? 1 : 0,
        retain_debug ? 1 : 0));
    LinkResult result;
    result.code = code;
    result.timings = keel_backend_last_timings_json();
    result.total = json_integer(result.timings, "cgu_total");
    result.hits = json_integer(result.timings, "cgu_hits");
    result.misses = json_integer(result.timings, "cgu_misses");
    result.codegen_ms = static_cast<double>(json_integer(result.timings, "llvm_codegen_us")) / 1000.0;
    return result;
}

LinkResult build_shared_kir(const std::string& kir, const std::filesystem::path& library,
                            const char* keep_object, int level = 0, bool retain_debug = false) {
    const int code = static_cast<int>(keel_backend_link_shared_kir_ex(
        kir.c_str(), library.string().c_str(), keep_object, level, 0, nullptr, 0,
        retain_debug ? 1 : 0));
    LinkResult result;
    result.code = code;
    result.timings = keel_backend_last_timings_json();
    result.total = json_integer(result.timings, "cgu_total");
    result.hits = json_integer(result.timings, "cgu_hits");
    result.misses = json_integer(result.timings, "cgu_misses");
    result.codegen_ms = static_cast<double>(json_integer(result.timings, "llvm_codegen_us")) / 1000.0;
    return result;
}

void test_cgu_context_slot_types(const std::filesystem::path& work) {
#if defined(_WIN32)
    _putenv_s("KEEL_CGU_COUNT", "2");
#else
    setenv("KEEL_CGU_COUNT", "2", 1);
#endif
    // main is in shard 0 and context_leaf hashes to shard 1.
    const auto kir = [](std::string_view main_type, std::string_view leaf_type) {
        return "KIR 2\nFN main i64\nEXPR (ctx_get 917 " + std::string(main_type) +
            ")\nRET (call context_leaf)\nENDFN\nFN context_leaf i64\nEXPR (ctx_get 917 " +
            std::string(leaf_type) + ")\nRET (int 0)\nENDFN\n";
    };
    const auto conflicting = kir("bool", "i64");
    check(build_kir(conflicting, work / "cold-context-conflict", nullptr).code == 2,
          "cold KIR rejects conflicting inferred context slot types");
    const auto warmup = build_kir(kir("i64", "i64"), work / "context-warmup", nullptr);
    check(warmup.code == 0 && warmup.misses == 2, "valid inferred types populate both CGUs");
    check(build_kir(conflicting, work / "partial-context-conflict", nullptr).code == 2,
          "partial CGU hits still reject conflicting inferred context slot types");
    const auto alternate = build_kir(kir("bool", "bool"), work / "context-alternate", nullptr);
    check(alternate.code == 0 && alternate.misses == 2, "a different consistent slot type populates both CGUs");
    check(build_kir(conflicting, work / "all-hit-context-conflict", nullptr).code == 2,
          "CGU hits from different builds still reject conflicting inferred context slot types");
#if defined(_WIN32)
    _putenv_s("KEEL_CGU_COUNT", "");
#else
    unsetenv("KEEL_CGU_COUNT");
#endif
}

#if defined(__APPLE__)
std::vector<std::string> debug_map_objects(const std::filesystem::path& executable) {
    const auto capture = executable.string() + ".nm";
    const auto command = "nm -ap \"" + executable.string() + "\" > \"" + capture + "\" 2>&1";
    (void)std::system(command.c_str());
    const auto text = read_text(capture);
    std::error_code error;
    std::filesystem::remove(capture, error);

    std::vector<std::string> objects;
    std::istringstream lines(text);
    for (std::string line; std::getline(lines, line);) {
        const auto marker = line.find(" OSO ");
        if (marker == std::string::npos) continue;
        auto path = line.substr(marker + 5);
        while (!path.empty() && (path.back() == '\r' || path.back() == ' ' || path.back() == '\t'))
            path.pop_back();
        const auto start = path.find_first_not_of(" \t");
        if (start == std::string::npos) continue;
        objects.push_back(path.substr(start));
    }
    return objects;
}
#endif

bool has_global_symbol(const std::filesystem::path& object, std::string_view suffix) {
    auto binary = llvm::object::createBinary(object.string());
    if (!binary) {
        llvm::consumeError(binary.takeError());
        return false;
    }
    const auto* file = llvm::dyn_cast<llvm::object::ObjectFile>(binary->getBinary());
    if (!file) return false;
    for (const auto symbol : file->symbols()) {
        auto name = symbol.getName();
        if (!name) {
            llvm::consumeError(name.takeError());
            continue;
        }
        auto flags = symbol.getFlags();
        if (!flags) {
            llvm::consumeError(flags.takeError());
            continue;
        }
        if (name->ends_with(suffix) && (*flags & llvm::object::SymbolRef::SF_Global))
            return true;
    }
    return false;
}

void test_semantic_ids_and_open_world() {
    using keel::codegen::keel_semantic_type_id_64;
    const auto emit = [](const std::string& kir) {
        keel::kir::TypePool types;
        keel::ir::IrModule module;
        std::string llvm, error;
        const bool ok = keel::codegen::deserialize_kir_module(kir, types, module, error) &&
            keel::codegen::LlvmBackend().emit_llvm_ir(module, llvm, error,
                {.target_triple = std::string(keel::wasm32_target_triple)});
        check(ok, "semantic identity fixture emits LLVM " + error);
        return llvm;
    };
    const std::string widget = "STRUCT widget.Item value:i64\n"
                               "ATTR struct widget.Item package_fingerprint \"widget-fp\"\n";
    const std::string spare = "STRUCT spare.Other value:i32\n";
    const auto first = emit("KIR 2\nPACKAGE \"caller\"\n" + widget + spare + R"KIR(
CTX_SLOT first "widget-fp" "widget.slot"
CTX_KEY first i64
FN value i64
RET (CTX_ID first)
ENDFN
)KIR");
    const auto second = emit("KIR 2\nPACKAGE \"callee\"\n" + spare + widget + R"KIR(
FN value i64
RET (CTX_ID other)
ENDFN
CTX_KEY other i64
CTX_SLOT other "widget-fp" "widget.slot"
)KIR");
    const auto signed_id = [](uint64_t id) { return std::to_string(std::bit_cast<int64_t>(id)); };
    const auto type_id = keel_semantic_type_id_64("widget-fp", "widget.Item");
    const auto metadata = "i64 8, i64 8, i64 " + signed_id(type_id);
    const auto slot = "ret i64 " + signed_id(keel_semantic_type_id_64("widget-fp", "widget.slot"));
    const auto digest = keel::build::blake3_hex("widget-fp::widget.Item");
    check(type_id == std::stoull(digest.substr(0, 16), nullptr, 16),
          "the semantic ID is the first eight BLAKE3 digest bytes");
    check(type_id > UINT32_MAX && first.contains(metadata) && second.contains(metadata) &&
          first.contains(slot) && second.contains(slot) &&
          type_id != keel_semantic_type_id_64("other-fp", "widget.Item"),
          "type metadata and context slot IDs are independent of package and declaration order");

    const std::string kir = R"KIR(KIR 2
STRUCT Widget n:i64
TRAIT Hidden get()->i64
TRAIT Published get()->i64
ATTR trait Hidden private
ATTR trait Published public
VTABLE widget_hidden Hidden Widget get
VTABLE widget_pub Published Widget get
FN get i64 self:heap:Widget
RET (int 42)
ENDFN
FN private_call i64 value:dyn:Hidden
RET (dyn_call Hidden 0 i64 (var value))
ENDFN
FN public_call i64 value:dyn:Published
RET (dyn_call Published 0 i64 (var value))
ENDFN
)KIR";
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    keel::codegen::KirModuleContracts contracts;
    std::string error;
    const bool ok = keel::codegen::deserialize_kir_module(kir, types, module, error, nullptr, &contracts);
    check(ok, "private and public trait KIR parses " + error);
    if (!ok) return;
    const auto summary = keel::ir::analyze_context_devirt(module, true, contracts.private_traits);
    check(summary.open_world && !summary.closed_world && summary.direct_call_targets.size() == 1 &&
          summary.monomorphic_targets.contains("Hidden") &&
          !summary.monomorphic_targets.contains("Published"),
          "chunk analysis devirtualizes its private trait and preserves public dispatch");
    const auto legacy = keel::ir::analyze_context_devirt(module, true);
    check(legacy.direct_call_targets.empty(), "unclassified traits remain open across chunk boundaries");
}

void test_wasm_cgu_cache(const std::filesystem::path& work) {
    std::string kir = "KIR 2\nFN main i64\nRET (call part0)\nENDFN\n";
    for (int i = 0; i < 16; ++i)
        kir += "FN part" + std::to_string(i) + " i64\nRET (int 42)\nENDFN\n";
    const auto native = build_kir(kir, work / "target-native", nullptr);
    check(native.code == 0 && native.total >= 2 && native.misses == native.total,
          "native CGUs populate the target-specific cache");
    for (const auto triple : {keel::wasm32_target_triple, keel::wasm64_target_triple}) {
        const auto path = (work / (std::string(triple) + ".wasm")).string();
        const auto build = [&] {
            return keel_backend_link_wasm_kir(kir.c_str(), path.c_str(), nullptr, 0,
                                              triple.data(), 0, nullptr);
        };
        const auto cold = build();
        const std::string cold_stats = keel_backend_last_timings_json();
        check(cold == 0 && json_integer(cold_stats, "cgu_total") == native.total &&
              json_integer(cold_stats, "cgu_misses") == native.total,
              std::string(triple) + " links with zero cross-target hits");
        const auto warm = build();
        const std::string warm_stats = keel_backend_last_timings_json();
        check(warm == 0 && json_integer(warm_stats, "cgu_hits") == native.total &&
              read_text(path).starts_with(std::string_view("\0asm", 4)),
              std::string(triple) + " links again from its own cached objects");
    }
}

void test_kir_source_locations(const std::filesystem::path& work) {
    constexpr std::string_view kir = R"(KIR 2
; ordinary comments are ignored
; @file 0 "alpha.keel"
; @note ignored
; @loc 0 3 5
FN main i64
; @loc 0 7 9
LET x i64 (int 41)
; @loc 0 8 3
EXPR (call print_i64 (bin + (var x) (int 1)))
RET (int 0)
ENDFN
)";
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    keel::codegen::KirSourceLocationTable locations;
    std::string error;
    const bool parsed = keel::codegen::deserialize_kir_module(kir, types, module, error, &locations);
    check(parsed, "KIR comments with @file/@loc parse cleanly");
    if (!parsed) {
        std::cerr << error << '\n';
        return;
    }
    check(locations.files.size() == 1 && locations.files[0] == "alpha.keel",
          "@file records the source path");
    const auto function = locations.functions.find("main");
    check(function != locations.functions.end(), "@loc attaches to the current function");
    if (function != locations.functions.end()) {
        check(function->second.file == "alpha.keel", "function location resolves its file id");
        check(function->second.first.file_id == 0 && function->second.first.line == 3 &&
                  function->second.first.column == 5,
              "function keeps its declaration source location");
        check(function->second.instructions.size() == 2,
              "all function source locations are retained");
    }

    const auto executable = work / "loc-exec";
    const auto built = build_kir(std::string(kir), executable, nullptr);
    check(built.code == 0, "KIR with ignored comments compiles");
    if (built.code == 0) {
        std::string output;
        const int code = run_and_capture(executable, output);
        check(code == 0 && output == "42\n", "ignored KIR comments preserve execution semantics");
    }
}

void test_host_entry_symbols(const std::filesystem::path& work) {
    constexpr std::string_view kir = R"(KIR 2
FN stage1_analyze_snapshot str entry:str overlay:i64 lints:i64
RET (var entry)
ENDFN
FN stage1_analyzer_available i64
RET (int 1)
ENDFN
FN stage1_format_source str source:str path:str
RET (var source)
ENDFN
FN main i64
RET (int 0)
ENDFN
)";
    const auto object = work / "host-entry.o";
    const auto built = build_kir(std::string(kir), work / "host-entry", object.string().c_str(), 2, false, true);
    check(built.code == 0, "release KIR with host bridge entries compiles");
    if (built.code != 0) return;
    check(has_global_symbol(object, "keel_fn_stage1_analyze_snapshot"),
          "Stage-1 analyzer entry keeps external linkage");
    check(has_global_symbol(object, "keel_fn_stage1_analyzer_available"),
          "Stage-1 analyzer probe keeps external linkage");
    check(has_global_symbol(object, "keel_fn_stage1_format_source"),
          "Stage-1 formatter entry keeps external linkage");
    for (const auto name : {"keel_fn_stage1_analyze_snapshot", "keel_fn_stage1_format_source"}) {
        check(has_global_symbol(object, std::string(name) + ".value"),
              std::string(name) + " has a separate String implementation");
    }

    constexpr std::string_view mismatched_kir = R"(KIR 2
FN stage1_analyze_snapshot str entry:str overlay:u64 lints:i64
RET (var entry)
ENDFN
FN stage1_format_source void
ENDFN
FN main i64
RET (int 0)
ENDFN
)";
    const auto mismatched_object = work / "host-entry-mismatched.o";
    const auto mismatched = build_kir(std::string(mismatched_kir), work / "host-entry-mismatched",
                                      mismatched_object.string().c_str(), 2, false, true);
    check(mismatched.code == 0, "host entry names with mismatched signatures link normally");
    if (mismatched.code != 0) return;
    for (const auto name : {"keel_fn_stage1_analyze_snapshot", "keel_fn_stage1_format_source"}) {
        check(has_global_symbol(mismatched_object, name) &&
                  !has_global_symbol(mismatched_object, std::string(name) + ".value"),
              std::string(name) + " lowers without a host wrapper when its signature differs");
    }
}

void test_default_debug_cache(const std::filesystem::path& work,
                              const std::filesystem::path& cache,
                              const std::string& kir) {
    std::error_code error;
    std::filesystem::remove_all(cache, error);

    const auto executable = work / "debug-default";
    const auto cold = build_kir(kir, executable, nullptr, 0, true);
    check(cold.code == 0 && cold.total >= 8,
          "default Debug build activates sharded CGUs with retained objects");
    check(cold.hits == 0 && cold.misses == cold.total,
          "default Debug cold build compiles every retained CGU");

    const auto warm = build_kir(kir, executable, nullptr, 0, true);
    check(warm.code == 0 && warm.hits == warm.total && warm.misses == 0,
          "default Debug rebuild hits every retained CGU object");

#if defined(__APPLE__)
    const auto objects = debug_map_objects(executable);
    check(objects.size() >= 2, "default Debug executable carries per-CGU N_OSO entries");
    bool resolvable = !objects.empty();
    for (const auto& path : objects) {
        if (!std::filesystem::is_regular_file(path)) resolvable = false;
    }
    check(resolvable, "every default Debug N_OSO entry points at a persistent cached .o");
#else
    (void)executable;
#endif
}

void test_cgu_locations_key(const std::filesystem::path& work) {
    const auto base_kir = build_located_kir("/tmp/workspace-a/src/module.keel");
    const auto base = build_kir(base_kir, work / "located-base", nullptr, 0, true);
    check(base.code == 0 && base.total >= 2, "located Debug build activates CGUs");
    check(base.hits == 0 && base.misses == base.total,
          "located Debug cold build compiles every CGU");

    const auto relocated_kir = build_located_kir("/tmp/workspace-b/src/module.keel");
    const auto relocated = build_kir(relocated_kir, work / "located-relocated", nullptr, 0, true);
    check(relocated.code == 0 && relocated.hits == relocated.total && relocated.misses == 0,
          "identical relative paths and line numbers still hit 100% of CGUs across workspaces");

    const auto shifted_kir = build_located_kir("/tmp/workspace-a/src/module.keel", 7, 3);
    const auto shifted = build_kir(shifted_kir, work / "located-shifted", nullptr, 0, true);
    check(shifted.code == 0 && shifted.misses == 1 && shifted.hits == shifted.total - 1,
          "shifting one function's @loc line invalidates exactly its CGU");
}

}  // namespace

int main() {
#if KEEL_TEST_LEGACY_STAGE0
    test_modal_reference_llvm();
    test_cleanup_llvm();
#endif

    test_cleanup_kir_compatibility();
    test_isolate_kir_validation();
    namespace fs = std::filesystem;
    const auto work = fs::temp_directory_path() /
        ("keel-cgu-test-" + std::to_string(static_cast<long long>(KEEL_GETPID())));
    std::error_code error;
    fs::remove_all(work, error);
    fs::create_directories(work, error);

    const auto cache = work / "global-cache";
#if defined(_WIN32)
    _putenv_s("KEEL_GLOBAL_CACHE_DIR", cache.string().c_str());
    _putenv_s("KEEL_CGU_COUNT", "");
#else
    setenv("KEEL_GLOBAL_CACHE_DIR", cache.string().c_str(), 1);
    unsetenv("KEEL_CGU_COUNT");
#endif

    test_kir_source_locations(work);
    test_host_entry_symbols(work);
    test_cgu_locations_key(work);
    test_cgu_context_slot_types(work);
    test_wasm_cgu_cache(work);
    test_semantic_ids_and_open_world();

    const auto original = build_synthetic_kir(false);
    const auto mutated = build_synthetic_kir(true);
    const auto single_exe = work / "single";
    const auto single_obj = work / "single.o";
    const auto sharded_exe = work / "sharded";
    const auto mutated_exe = work / "mutated";
    const auto mutated_single_exe = work / "mutated-single";
    const auto mutated_single_obj = work / "mutated-single.o";

    const auto single = build_kir(original, single_exe, single_obj.string().c_str());
    check(single.code == 0 && single.total == 0, "single-object Debug build succeeds without CGUs");
    std::string single_output;
    const int single_exit = single.code == 0 ? run_and_capture(single_exe, single_output) : -1;
    check(single_exit == 0 && !single_output.empty(), "single-object build runs");

    const auto cold = build_kir(original, sharded_exe, nullptr);
    check(cold.code == 0, "cold parallel CGU build succeeds");
    check(cold.total >= 8, "cold build uses at least 8 CGU shards");
    check(cold.hits == 0 && cold.misses == cold.total, "cold build compiles every shard");
    std::string sharded_output;
    const int sharded_exit = cold.code == 0 ? run_and_capture(sharded_exe, sharded_output) : -1;
    check(sharded_exit == single_exit && sharded_output == single_output,
          "sharded CGU output and exit code match the single-module build");

#if defined(_WIN32)
    _putenv_s("KEEL_CGU_COUNT", "4");
#else
    setenv("KEEL_CGU_COUNT", "4", 1);
#endif
    const auto shared = build_shared_kir(original, work / "sharded_lib", nullptr);
#if defined(_WIN32)
    _putenv_s("KEEL_CGU_COUNT", "");
#else
    unsetenv("KEEL_CGU_COUNT");
#endif
    check(shared.code == 0 && shared.total >= 2,
          "sharded CGU shared library links cross-shard symbols (code=" +
              std::to_string(shared.code) + ", total=" + std::to_string(shared.total) + ")");
#if defined(__APPLE__)
    const auto shared_symbols_path = work / "sharded_lib.symbols";
    (void)std::system(("nm -gU \"" + (work / "sharded_lib").string() + "\" > \"" +
                       shared_symbols_path.string() + "\" 2>&1")
                          .c_str());
    const auto shared_symbols = read_text(shared_symbols_path);
    check(shared_symbols.find("_main") == std::string::npos &&
              shared_symbols.find("_keel_fn_") == std::string::npos,
          "sharded shared library hides Keel implementation symbols");
#elif !defined(_WIN32)
    const auto shared_symbols_path = work / "sharded_lib.symbols";
    (void)std::system(("nm -D --defined-only \"" + (work / "sharded_lib").string() + "\" > \"" +
                       shared_symbols_path.string() + "\" 2>&1")
                          .c_str());
    const auto shared_symbols = read_text(shared_symbols_path);
    check(shared_symbols.find("main") == std::string::npos &&
              shared_symbols.find("keel_fn_") == std::string::npos,
          "sharded shared library hides Keel implementation symbols");
#endif

    const auto warm = build_kir(original, sharded_exe, nullptr);
    check(warm.code == 0 && warm.hits == warm.total && warm.misses == 0,
          "unchanged rebuild hits every CGU object");

    std::string relocated = original;
    relocated.insert(6, "; @file 0 \"/tmp/other-workspace/src/module.keel\"\n");
    const auto relocated_build = build_kir(relocated, work / "relocated", nullptr);
    check(relocated_build.code == 0 && relocated_build.hits == warm.total &&
              relocated_build.misses == 0,
          "location path changes reuse normalized CGU objects");

    const auto changed = build_kir(mutated, mutated_exe, nullptr);
    const auto mutated_single =
        build_kir(mutated, mutated_single_exe, mutated_single_obj.string().c_str());
    check(changed.code == 0 && mutated_single.code == 0,
          "mutated Debug builds succeed in sharded and single modes");
    check(changed.misses == 1 && changed.hits == changed.total - 1,
          "mutating one function recompiles exactly one CGU");
    check(changed.codegen_ms <= 180.0,
          "mutated CGU LLVM codegen stays <= 180ms (" + std::to_string(changed.codegen_ms) + "ms)");

    std::string changed_output;
    std::string changed_single_output;
    const int changed_exit = changed.code == 0 ? run_and_capture(mutated_exe, changed_output) : -1;
    const int changed_single_exit = mutated_single.code == 0
        ? run_and_capture(mutated_single_exe, changed_single_output) : -1;
    check(changed_exit == changed_single_exit && changed_output == changed_single_output,
          "mutated sharded build matches its single-module build");
    check(changed_output != single_output, "the one-function mutation changes program output");

    test_default_debug_cache(work, cache, original);

    std::cout << "CGU cold: total=" << cold.total << " hits=" << cold.hits
              << " misses=" << cold.misses << " codegen_ms=" << cold.codegen_ms << '\n';
    std::cout << "CGU single: total=" << single.total << " codegen_ms=" << single.codegen_ms << '\n';
    std::cout << "CGU warm: total=" << warm.total << " hits=" << warm.hits
              << " misses=" << warm.misses << " codegen_ms=" << warm.codegen_ms << '\n';
    std::cout << "CGU edit: total=" << changed.total << " hits=" << changed.hits
              << " misses=" << changed.misses << " codegen_ms=" << changed.codegen_ms << '\n';

    fs::remove_all(work, error);
    if (failures != 0) {
        std::cerr << failures << " CGU test(s) failed\n";
        return 1;
    }
    std::cout << "All CGU codegen tests passed\n";
    return 0;
}
