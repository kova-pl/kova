#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"
#include "keel/kir/ir.hpp"
#include "keel/common/diag.hpp"
#include "keel/common/target.hpp"

#include <llvm/Support/Program.h>
#if KEEL_TEST_LEGACY_STAGE0
#include "keel/comptime/eval.hpp"
#include "keel/driver/loader.hpp"
#include "keel/ir/lower.hpp"
#include "keel/sema/checker.hpp"
#endif

#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <sstream>
#include <string>
#include <string_view>

#if defined(_WIN32)
#include <process.h>
#define KEEL_GETPID _getpid
#else
#include <unistd.h>
#define KEEL_GETPID getpid
#endif

namespace {

int failures = 0;

void check(bool condition, const std::string& label) {
    std::cout << (condition ? "PASS " : "FAIL ") << label << '\n';
    if (!condition) ++failures;
}

std::string read_text(const std::filesystem::path& path) {
    std::ifstream input(path, std::ios::binary);
    std::ostringstream contents;
    contents << input.rdbuf();
    return contents.str();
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

int build_kir(const std::string& kir, const std::filesystem::path& executable, int level = 0) {
    return static_cast<int>(keel_backend_link_kir_ex(
        kir.c_str(), executable.string().c_str(), nullptr, level, 0, nullptr, 0, 0));
}

int build_static_kir(const std::string& kir, const std::filesystem::path& executable, int level) {
    keel::codegen::CodegenOptions options;
    options.opt_level = level;
    options.linkage = keel::codegen::LinkageMode::Static;
    return static_cast<int>(keel::codegen::link_native_kir(
        kir.c_str(), executable.string().c_str(), nullptr, false, nullptr, false, options));
}

std::string_view function_body(std::string_view ir, std::string_view name) {
    const auto start = ir.find(std::string(name) + "(");
    if (start == std::string_view::npos) return {};
    const auto end = ir.find("\n}", start);
    if (end == std::string_view::npos) return {};
    return ir.substr(start, end - start);
}

#if KEEL_TEST_LEGACY_STAGE0
struct SourceResult {
    bool ok = false;
    std::string ir;
    std::filesystem::path executable;
    std::string error;
};

SourceResult build_source(const std::filesystem::path& source, const std::filesystem::path& work,
                          std::string_view name, int level, bool link,
                          std::string_view triple = {}, bool layered = false) {
    SourceResult result;
    result.executable = work / name;
    keel::DiagEngine diag;
    keel::driver::LoadedProgram program;
    (void)keel::driver::ModuleLoader(diag).load(source.string(), program);
    if (diag.has_errors()) {
        if (!program.sources.empty()) diag.emit_human(*program.sources.front(), std::cerr);
        result.error = "load failed";
        return result;
    }
    keel::comptime::ComptimeEngine(program.ast, diag).run_annotation_pipeline(program.merged_file);
    keel::sema::Checker checker(program.ast, diag);
    for (const auto& head : program.imported_impls) checker.register_external_impl(head);
    auto sema = checker.check(program.merged_file);
    if (diag.has_errors()) {
        if (!program.sources.empty()) diag.emit_human(*program.sources.front(), std::cerr);
        result.error = "sema failed";
        return result;
    }
    auto module = keel::ir::Lowerer(program.ast, sema).lower(program.merged_file);
    keel::codegen::LlvmBackend backend;
    const keel::codegen::CodegenOptions opts{
        .opt_level = level, .shared_library = layered, .target_triple = std::string(triple)};
    if (!backend.emit_llvm_ir(module, result.ir, result.error, opts)) return result;
    if (!link) {
        result.ok = true;
        return result;
    }
    const auto object = work / (std::string(name) + ".o");
    if (!backend.compile_object(module, object.string(), result.error, opts)) return result;
    using Backend = keel::codegen::LlvmBackend;
    const auto dest = result.executable.string();
    const bool linked = triple.empty() ? Backend::link_executable(object.string(), dest, result.error)
                                       : Backend::link_wasm({object.string()}, dest, result.error, opts);
    if (!linked) return result;
    std::error_code ignored;
    std::filesystem::remove(object, ignored);
    result.ok = true;
    return result;
}
#endif

constexpr std::string_view kArrayKir = R"KIR(KIR 2
STRUCT $array.i64.4
ATTR struct $array.i64.4 c_array 4 (i64)
STRUCT $array.u8.3
ATTR struct $array.u8.3 c_array 3 (u8)
STRUCT $array.i64.4096
ATTR struct $array.i64.4096 c_array 4096 (i64)
FN main i64
LET base struct:$array.i64.4 (ARRAY_LIT $array.i64.4 (int 10) (int 20) (int 30) (int 40))
EXPR (call print_i64 (ARRAY_GET (var base) (int 2)))
LET updated struct:$array.i64.4 (ARRAY_WITH (var base) (int 1) (int 77))
EXPR (call print_i64 (ARRAY_GET (var updated) (int 1)))
EXPR (call print_i64 (ARRAY_GET (var base) (int 1)))
ARRAY_SET (var base) (int 3) (int 99)
EXPR (call print_i64 (ARRAY_GET (var base) (int 3)))
LET repeated struct:$array.u8.3 (ARRAY_REPEAT $array.u8.3 (scalar u8 7))
EXPR (call print_i64 (cast i64 (ARRAY_GET (var repeated) (int 0))))
LET big struct:$array.i64.4096 (ARRAY_REPEAT $array.i64.4096 (int 0))
ARRAY_SET (var big) (int 4095) (int 5)
EXPR (call print_i64 (ARRAY_GET (var big) (int 4095)))
RET (int 0)
ENDFN
)KIR";

void test_kir_native_arrays(const std::filesystem::path& work) {
    const auto executable = work / "arrays";
    const auto built = build_kir(std::string(kArrayKir), executable);
    check(built == 0, "native KIR array program compiles and links");
    if (built != 0) return;
    std::string output;
    const int code = run_and_capture(executable, output);
    check(code == 0, "native KIR array program exits cleanly");
    check(output == "30\n77\n20\n99\n7\n5\n",
          "ARRAY_LIT/REPEAT/GET/WITH/SET preserve value semantics");

    constexpr std::string_view mismatch = R"KIR(KIR 2
STRUCT $array.i64.2
ATTR struct $array.i64.2 c_array 2 (i64)
FN main i64
LET a struct:$array.i64.2 (ARRAY_LIT $array.i64.2 (int 1))
RET (int 0)
ENDFN
)KIR";
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    std::string error;
    const bool parsed = keel::codegen::deserialize_kir_module(mismatch, types, module, error);
    check(!parsed && error.find("wrong element count") != std::string::npos,
          "ARRAY_LIT rejects a short element list");
}

void test_array_bounds_and_constant_fold(const std::filesystem::path& work) {
    constexpr std::string_view oob = R"KIR(KIR 2
STRUCT $array.i64.4
ATTR struct $array.i64.4 c_array 4 (i64)
FN get i64 index:i64
LET values struct:$array.i64.4 (ARRAY_LIT $array.i64.4 (int 1) (int 2) (int 3) (int 4))
RET (ARRAY_GET (var values) (var index))
ENDFN
FN main i64
EXPR (call print_i64 (call get (int 9)))
RET (int 0)
ENDFN
)KIR";
    const auto executable = work / "array-oob";
    const auto built = build_kir(std::string(oob), executable, 0);
    check(built == 0, "runtime array bounds probe compiles");
    if (built == 0) {
        std::string output;
        const int code = run_and_capture(executable, output);
        check(code != 0 && output.find("fixed array index is out of bounds") != std::string::npos,
              "runtime out-of-bounds array access traps");
    }

    constexpr std::string_view folded = R"KIR(KIR 2
STRUCT $array.i64.4
ATTR struct $array.i64.4 c_array 4 (i64)
FN main i64
LET values struct:$array.i64.4 (ARRAY_LIT $array.i64.4 (int 4) (int 5) (int 6) (int 7))
RET (ARRAY_GET (var values) (int 2))
ENDFN
)KIR";
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    std::string error;
    if (!keel::codegen::deserialize_kir_module(folded, types, module, error)) {
        check(false, "constant-index array KIR parses: " + error);
        return;
    }
    std::string ir;
    keel::codegen::LlvmBackend backend;
    check(backend.emit_llvm_ir(module, ir, error, {.opt_level = 3}), "constant-index array IR emits: " + error);
    const auto main_body = function_body(ir, "@keel_fn_main");
    check(!main_body.empty() && main_body.find("keel_trap") == std::string_view::npos,
          "constant in-bounds index folds the bounds trap away");
}

void test_packed_struct_array_alignment(const std::filesystem::path& work) {
    constexpr std::string_view packed = R"KIR(KIR 2
STRUCT $array.i64.4
ATTR struct $array.i64.4 c_array 4 (i64)
STRUCT Packed pad:u8 arr:struct:$array.i64.4
ATTR struct Packed repr packed
FN main i64
LET p struct:Packed (struct Packed pad=(scalar u8 7) arr=(ARRAY_LIT $array.i64.4 (int 10) (int 20) (int 30) (int 40)))
EXPR (call print_i64 (ARRAY_GET (field (var p) arr 1) (int 1)))
ARRAY_SET (field (var p) arr 1) (int 2) (int 77)
EXPR (call print_i64 (ARRAY_GET (field (var p) arr 1) (int 2)))
RET (int 0)
ENDFN
)KIR";

    keel::kir::TypePool types;
    keel::ir::IrModule module;
    std::string error;
    if (!keel::codegen::deserialize_kir_module(packed, types, module, error)) {
        check(false, "packed struct array KIR parses: " + error);
        return;
    }
    std::string ir;
    keel::codegen::LlvmBackend backend;
    check(backend.emit_llvm_ir(module, ir, error, {.opt_level = 0}),
          "packed struct array IR emits: " + error);
    const auto main_body = function_body(ir, "@keel_fn_main");
    bool load_align1 = false;
    bool store_align1 = false;
    std::istringstream lines{std::string(main_body)};
    for (std::string line; std::getline(lines, line);) {
        if (line.find("load i64") != std::string::npos && line.find("align 1") != std::string::npos)
            load_align1 = true;
        if (line.find("store i64") != std::string::npos && line.find("align 1") != std::string::npos)
            store_align1 = true;
    }
    check(load_align1, "ARRAY_GET inside @packed struct lowers to an aligned-1 load");
    check(store_align1, "ARRAY_SET inside @packed struct lowers to an aligned-1 store");

    const auto executable = work / "packed-array";
    const auto built = build_kir(std::string(packed), executable);
    check(built == 0, "packed struct array program compiles and links");
    if (built != 0) return;
    std::string output;
    const int code = run_and_capture(executable, output);
    check(code == 0 && output == "20\n77\n", "packed struct array program runs cleanly");
}

void test_cross_module_stackless(const std::filesystem::path& work) {
    using namespace keel::codegen;
    constexpr std::string_view provider = R"KIR(KIR 2
PACKAGE "provider"
EXT keel_coro_yield void
FN sync_increment i32 x:i32
RET (intop wrapping_add (var x) (scalar i32 1))
ENDFN
ATTR fn sync_increment no_suspend
FN compute i32 x:i32
EXPR (call keel_coro_yield)
EXPR (call keel_coro_yield)
RET (call sync_increment (var x))
ENDFN
ATTR fn compute may_suspend
)KIR";
    constexpr std::string_view consumer = R"KIR(KIR 2
PACKAGE "consumer"
EXT compute i32 i32
ATTR fn compute may_suspend
FN run i32 x:i32
RET (intop wrapping_add (call compute (var x)) (scalar i32 1))
ENDFN
ATTR fn run may_suspend
)KIR";
    const CodegenOptions opts{.opt_level = 0, .target_triple = std::string(keel::wasm32_target_triple)};
    const auto compile = [&](std::string_view kir, const std::string& object, std::string& llvm,
                             const WasmChunkLinkage* chunk = nullptr) {
        keel::kir::TypePool types;
        keel::ir::IrModule module;
        KirModuleContracts contracts;
        std::string error;
        auto options = opts;
        options.shared_library = chunk != nullptr;
        options.contracts = &contracts;
        LlvmBackend backend;
        const bool parsed = deserialize_kir_module(kir, types, module, error, nullptr, &contracts);
        contracts.wasm_chunk = chunk;
        const bool ok = parsed && backend.emit_llvm_ir(module, llvm, error, options) &&
            backend.compile_object(module, object, error, options);
        check(ok, "separate stackless object " + std::filesystem::path(object).filename().string() + " " + error);
        return ok;
    };

    const auto provider_object = (work / "provider.o").string();
    const auto consumer_object = (work / "consumer.o").string();
    std::string provider_ir, consumer_ir;
    if (!compile(provider, provider_object, provider_ir) ||
        !compile(consumer, consumer_object, consumer_ir)) return;
    check(provider_ir.contains("define i32 @keel_sl_fn_compute(ptr") &&
          consumer_ir.contains("declare i32 @keel_sl_fn_compute(ptr, ptr, i32, ptr)") &&
          consumer_ir.contains("call i32 @keel_sl_fn_compute(") &&
          provider_ir.contains("define i32 @keel_fn_sync_increment(i32") &&
          !provider_ir.contains("@keel_sl_fn_sync_increment"),
          "suspendable imports and definitions share the poll ABI while sync calls stay direct");

    std::string error;
    const auto binary = (work / "cross-stackless.wasm").string();
    const bool linked = LlvmBackend::link_wasm({consumer_object, provider_object}, binary, error, opts,
        {"--import-undefined", "--export-table", "--export=__heap_base", "--export=keel_sl_fn_run"});
    check(linked, "separately lowered stackless objects link with embedded wasm-ld " + error);
    if (!linked) return;
    auto layered = opts;
    layered.shared_library = true;
    const WasmChunkLinkage provider_abi{.package = "provider", .exports = {"compute"}};
    const WasmChunkLinkage consumer_abi{.package = "consumer", .exports = {"run"}};
    const auto provider_pic = (work / "provider-pic.o").string();
    const auto consumer_pic = (work / "consumer-pic.o").string();
    if (!compile(provider, provider_pic, provider_ir, &provider_abi) ||
        !compile(consumer, consumer_pic, consumer_ir, &consumer_abi)) return;
    const auto provider_chunk = (work / "provider.wasm").string();
    const auto consumer_chunk = (work / "consumer.wasm").string();
    const bool chunks_linked = LlvmBackend::link_wasm({provider_pic}, provider_chunk, error, layered) &&
        LlvmBackend::link_wasm({consumer_pic}, consumer_chunk, error, layered);
    check(chunks_linked, "the same stackless symbols link into independent shared Wasm chunks " + error);
    if (!chunks_linked) return;

    const auto node = llvm::sys::findProgramByName("node");
    if (!node) {
        std::cout << "SKIP live stackless polling (node unavailable)\n";
        return;
    }
    const auto script = (work / "check-stackless.cjs").string();
    {
        std::ofstream js(script);
        js << R"JS(
const assert = require("node:assert/strict");
const fs = require("node:fs");
(async () => {
    let exports, next, allocations = 0, frees = 0, wakes = 0;
    const live = new Map();
    const memory = () => new DataView(exports.memory.buffer);
    const word = address => memory().getUint32(address, true);
    const fail = () => { throw Error("unexpected current-task allocation"); };
    const frame = (slab, size) => {
        assert.equal(slab, 88);
        const ptr = next;
        next = (ptr + size + 15) & ~15;
        live.set(ptr, size);
        allocations++;
        return ptr;
    };
    const env = {
        keel_async_slab_alloc: frame,
        keel_async_slab_free: (slab, ptr, size) => {
            assert.equal(slab, 88);
            assert.equal(live.get(ptr), size);
            live.delete(ptr);
            frees++;
        },
        keel_async_frame_alloc: fail, keel_async_frame_free: fail,
        keel_async_frame_push() {}, keel_async_frame_pop() {}, keel_async_frame_set_point() {},
        keel_sl_yield_arm: () => { wakes++; return 1; },
        keel_sl_coro_step: handle => {
            const resume = word(handle);
            if (resume) exports.__indirect_function_table.get(resume)(handle);
            return word(handle) === 0 ? 0 : 1;
        },
        keel_sl_coro_destroy: handle => {
            if (handle) exports.__indirect_function_table.get(word(handle + 4))(handle);
        }
    };
    ({instance: {exports}} = await WebAssembly.instantiate(fs.readFileSync(process.argv[2]), {env}));
    const exercise = (run, slot) => {
        next = (slot + 31) & ~15;
        allocations = frees = wakes = 0;
        const poll = () => run(88, 99, 40, slot);
        assert.equal(poll(), 1);
        const continuation = word(slot);
        assert.notEqual(continuation, 0);
        assert.equal(poll(), 1);
        assert.equal(word(slot), continuation);
        assert.equal(poll(), 0);
        assert.equal(word(slot), 1);
        assert.equal(word(slot + 4), 42);
        assert.equal(poll(), 0);
        assert.equal(word(slot + 4), 42);
        assert.equal(allocations, 2);
        assert.equal(frees, 2);
        assert.equal(wakes, 2);

        memory().setUint32(slot, 0, true);
        assert.equal(poll(), 1);
        env.keel_sl_coro_destroy(word(slot));
        memory().setUint32(slot, 0, true);
        assert.equal(allocations, 4);
        assert.equal(frees, 4);
        assert.equal(live.size, 0);
    };
    exercise(exports.keel_sl_fn_run, Number(exports.__heap_base.value));

    const sharedMemory = new WebAssembly.Memory({initial: 4});
    const sharedTable = new WebAssembly.Table({initial: 64, element: "anyfunc"});
    const stack = new WebAssembly.Global({value: "i32", mutable: true}, 32768);
    exports = {memory: sharedMemory, __indirect_function_table: sharedTable};
    const loadChunk = async (path, __memory_base, __table_base) => {
        const {instance} = await WebAssembly.instantiate(fs.readFileSync(path), {
            env: {...env, ...exports, __memory_base, __table_base, __stack_pointer: stack}
        });
        instance.exports.__wasm_apply_data_relocs?.();
        instance.exports.__wasm_call_ctors?.();
        return instance.exports;
    };
    const provider = await loadChunk(process.argv[3], 1024, 1);
    env.keel_sl_fn_compute = (slab, ctx, value, slot) => {
        assert.equal(ctx, 99);
        return provider.keel_sl_fn_compute(slab, ctx, value, slot);
    };
    const consumer = await loadChunk(process.argv[4], 2048, 16);
    exercise(consumer.keel_sl_fn_run, 65536);
})().catch(error => { console.error(error); process.exitCode = 1; });
)JS";
    }
    const int status = llvm::sys::ExecuteAndWait(*node, {*node, script, binary, provider_chunk, consumer_chunk},
                                                 std::nullopt, {}, 30, 0, &error);
    check(status == 0, "Node resumes across shared chunks and frees frames on completion and cancellation " + error);
}

void test_wasm_libc_declarations() {
    constexpr std::string_view kir = R"KIR(KIR 2
EXT malloc i64 i64
EXT calloc i64 i64 i64
EXT memcpy i64 i64 i64 i64
EXT memmove i64 i64 i64 i64
FN alloc_copy i64 n:i64
LET src i64 (call malloc (var n))
LET dst i64 (call calloc (int 1) (var n))
EXPR (call memcpy (var dst) (var src) (var n))
RET (call memmove (var dst) (var src) (var n))
ENDFN
)KIR";
    keel::kir::TypePool types;
    keel::ir::IrModule module;
    std::string error;
    if (!keel::codegen::deserialize_kir_module(kir, types, module, error)) {
        check(false, "legacy libc fixture parses " + error);
        return;
    }
    for (const auto triple : {keel::wasm32_target_triple, keel::wasm64_target_triple}) {
        const std::string word = triple == keel::wasm32_target_triple ? "i32" : "i64";
        std::string ir;
        const bool ok = keel::codegen::LlvmBackend().emit_llvm_ir(module, ir, error,
            {.target_triple = std::string(triple)});
        check(ok && ir.contains("@malloc(" + word + ")") &&
              ir.contains("@calloc(" + word + ", " + word + ")") &&
              ir.contains("@memcpy(ptr, ptr, " + word + ")") &&
              ir.contains("@memmove(ptr, ptr, " + word + ")"),
              std::string(triple) + " adapts legacy libc declarations to C size_t " + error);
    }
}

#if KEEL_TEST_LEGACY_STAGE0
void test_wasm_layout_and_execution(const std::filesystem::path& work) {
    const auto source = work / "portable.keel";
    {
        std::ofstream output(source);
        output << R"KEL(
struct Defaults { value: i32 = 17 }
enum Choice { Hit(i32), Miss }

fn slice_length(values: []u8) -> i64 { return values.len() }

@export(symbol: "answer")
fn answer() -> i32 {
    let value = Defaults {}
    let choice = Choice.Hit(value.value + 25)
    return match choice { Choice.Hit(n) => n, Choice.Miss => 0 }
}

@export(symbol: "length")
fn length() -> i64 {
    let bytes: []u8 = []
    return slice_length(bytes)
}

@export(symbol: "word")
fn word(x: usize) -> usize { return x }
)KEL";
    }
    const auto wasm32 = build_source(source, work, "portable32.wasm", 2, true, keel::wasm32_target_triple);
    const auto wasm64 = build_source(source, work, "portable64.wasm", 2, true, keel::wasm64_target_triple);
    const auto wasi = build_source(source, work, "portable-wasip2.wasm", 2, true, keel::wasip2_target_triple);
    const auto chunk = build_source(source, work, "portable-chunk.wasm", 2, true, keel::wasm32_target_triple, true);
    for (const auto* result : {&wasm32, &wasm64, &wasi, &chunk}) {
        check(result->ok && read_text(result->executable).starts_with(std::string_view("\0asm", 4)),
              "embedded LLD links " + result->executable.filename().string() + " " + result->error);
    }
    check(wasm32.ir.contains("i32 @word(i32") && wasm32.ir.contains("{ ptr, i32 }") &&
          wasm64.ir.contains("i64 @word(i64") && wasm64.ir.contains("{ ptr, i64 }"),
          "LLVM word and slice fields track the target pointer width");
    check(wasi.ir.contains("wasm32-unknown-wasip2"), "WASIp2 spelling normalizes to LLVM's triple");

    constexpr const char* slice_kir = R"KIR(KIR 2
STRUCT $array.u8.4
ATTR struct $array.u8.4 c_array 4 (u8)
FN length i64
LET bytes struct:$array.u8.4 (ARRAY_LIT $array.u8.4 (scalar u8 1) (scalar u8 2) (scalar u8 3) (scalar u8 4))
LET middle slice:u8 (ARRAY_SUB (var bytes) (int 1) (int 3))
RET (SLICE_LEN (var middle))
ENDFN
ATTR fn length export "length"
)KIR";
    const auto slice_path = (work / "slice.wasm").string();
    const auto slice_status = keel_backend_link_wasm_kir(slice_kir, slice_path.c_str(), nullptr, 2,
                                                         keel::wasm32_target_triple.data(), 0, nullptr);
    check(slice_status == 0, "KIR array subrange links on wasm32");
    if (!wasm32.ok || !wasm64.ok || !chunk.ok || slice_status != 0) return;
    const auto node = llvm::sys::findProgramByName("node");
    if (!node) {
        check(read_text(chunk.executable).contains("dylink.0"), "shared WebAssembly contains dylink.0");
        std::cout << "SKIP live WebAssembly execution (node unavailable)\n";
        return;
    }
    const auto script = work / "check-wasm.cjs";
    {
        std::ofstream js(script);
        js << R"JS(
const assert = require("node:assert/strict");
const fs = require("node:fs");
(async () => {
    // Probe Memory64 with a minimal module declaring one 64-bit memory.
    const memory64 = WebAssembly.validate(Uint8Array.of(0, 97, 115, 109, 1, 0, 0, 0, 5, 3, 1, 4, 1));
    for (const path of process.argv.slice(2, 4)) {
        if (path.endsWith("64.wasm") && !memory64) {
            console.log("SKIP live wasm64 execution (Node lacks Memory64)");
            continue;
        }
        const {instance} = await WebAssembly.instantiate(fs.readFileSync(path));
        assert.equal(instance.exports.answer(), 42);
        assert.equal(instance.exports.length(), 0n);
        if (path.endsWith("32.wasm")) assert.equal(instance.exports.word(19), 19);
        else assert.equal(instance.exports.word(0x1_0000_0001n), 0x1_0000_0001n);
    }
    const chunk = await WebAssembly.compile(fs.readFileSync(process.argv[4]));
    const {instance} = await WebAssembly.instantiate(fs.readFileSync(process.argv[5]));
    assert.equal(instance.exports.length(), 2n);
    assert.equal(WebAssembly.Module.customSections(chunk, "dylink.0").length, 1);
})().catch(error => { console.error(error); process.exitCode = 1; });
)JS";
    }
    const auto script_arg = script.string();
    const auto path32 = wasm32.executable.string();
    const auto path64 = wasm64.executable.string();
    const auto chunk_path = chunk.executable.string();
    std::string error;
    const int status = llvm::sys::ExecuteAndWait(*node, {*node, script_arg, path32, path64, chunk_path, slice_path},
                                                 std::nullopt, {}, 30, 0, &error);
    check(status == 0, "Node executes the standalone exports and validates the layered chunk " + error);
}
#endif

void test_release_size_and_strip(const std::filesystem::path& work) {
    constexpr std::string_view hello = R"KIR(KIR 2
FN main i64
EXPR (call print_i64 (bin + (int 20) (int 22)))
RET (int 0)
ENDFN
)KIR";
    const auto debug_exe = work / "hello-debug";
    const auto release_exe = work / "hello-release";
    check(build_static_kir(std::string(hello), debug_exe, 0) == 0, "debug hello builds");
    check(build_static_kir(std::string(hello), release_exe, 3) == 0, "release hello builds");
    std::error_code error;
    const auto debug_size = std::filesystem::file_size(debug_exe, error);
    const auto release_size = std::filesystem::file_size(release_exe, error);
    check(!error && debug_size > 0 && release_size > 0 && release_size <= debug_size,
          "release binary is no larger than the debug binary");

    const auto text_size = [](const std::filesystem::path& binary) -> std::uintmax_t {
        const auto report = binary.string() + ".size";
#if defined(__APPLE__)
        const auto command = "size -m \"" + binary.string() + "\" > \"" + report + "\" 2>/dev/null";
#else
        const auto command = "size \"" + binary.string() + "\" > \"" + report + "\" 2>/dev/null";
#endif
        if (std::system(command.c_str()) != 0) return 0;
        std::istringstream lines(read_text(report));
        std::string line;
        std::uintmax_t value = 0;
        while (std::getline(lines, line)) {
#if defined(__APPLE__)
            const auto marker = line.find("Section __text:");
            if (marker == std::string::npos) continue;
            std::istringstream fields(line.substr(marker + 15));
            fields >> value;
#else
            const auto first = line.find_first_not_of(" \t\r");
            if (first == std::string::npos || line[first] < '0' || line[first] > '9') continue;
            std::istringstream fields(line.substr(first));
            fields >> value;
#endif
            break;
        }
        return value;
    };
    const auto debug_text = text_size(debug_exe);
    const auto release_text = text_size(release_exe);
    check(debug_text > 0 && release_text > 0 && release_text * 3 < debug_text * 2,
          "release executable text section is substantially smaller than the debug one");

#if !defined(_WIN32)
    const auto symbols = work / "release-symbols.txt";
    const auto command = "nm -gU \"" + release_exe.string() + "\" > \"" + symbols.string() + "\" 2>/dev/null";
    if (std::system(command.c_str()) == 0) {
        const auto text = read_text(symbols);
        check(text.find("keel_http") == std::string::npos &&
                  text.find("keel_sql") == std::string::npos &&
                  text.find("keel_tls") == std::string::npos,
              "unused runtime subsystems are stripped from the release binary");
    }
#endif
}

#if KEEL_TEST_LEGACY_STAGE0
void test_inline_select(const std::filesystem::path& work) {
    const auto source = work / "select.keel";
    {
        std::ofstream output(source);
        output << R"KEL(import std.sync

fn main() -> i64 {
    let a = Channel.create(1)
    defer a.destroy()
    let b = Channel.create(1)
    defer b.destroy()

    a.send(11) catch |_| { assert_eq(0, 1) }
    let first = select {
        recv(a) => |v| { v catch |_| { -1 } },
        recv(b) => |v| { v catch |_| { -2 } },
        send(b, 33) => 3,
        tick(0) => 4,
        canceled => 5,
    }
    assert_eq(first, 11)

    let sent = select {
        send(b, 44) => 1,
        tick(0) => 2,
    }
    assert_eq(sent, 1)
    assert_eq(b.recv() catch |_| { -1 }, 44)

    let ticked = select {
        recv(a) => |v| { v catch |_| { -1 } },
        tick(0) => 2,
    }
    assert_eq(ticked, 2)

    a.close()
    let closed = select {
        recv(a) => |v| { match v { Err(SyncErr.Closed) => 1, _ => 0 } },
        tick(0) => 2,
    }
    assert_eq(closed, 1)
    return 0
}
)KEL";
    }
    const auto release = build_source(source, work, "select-release", 3, true);
    check(release.ok, "select fixture builds at O3: " + release.error);
    check(release.ir.find("keel_abi_select_wait_inline_ex") != std::string::npos,
          "select lowering calls keel_abi_select_wait_inline_ex");
    check(release.ir.find("keel_abi_select_create") == std::string::npos,
          "select lowering avoids the heap select ABI");
    check(release.ir.find("keel_abi_select_set_") == std::string::npos,
          "select lowering avoids per-arm heap configuration calls");
    if (release.ok) {
        std::string output;
        check(run_and_capture(release.executable, output) == 0,
              "inline select recv/send/tick/canceled/closed dispatch runs");
    }
}

void test_invariant_and_context_hoisting(const std::filesystem::path& work) {
    const auto dyn_source = work / "dyn.keel";
    {
        std::ofstream output(dyn_source);
        output << R"KEL(trait Clock { fn now(self, offset: i64) -> i64 }
struct A { base: i64 }
struct B { base: i64 }
impl Clock for A { fn now(self, offset: i64) -> i64 { return self.base + offset } }
impl Clock for B { fn now(self, offset: i64) -> i64 { return self.base - offset } }
fn read(c: dyn Clock) -> i64 { return c.now(42) }
fn main() -> i64 {
    let a = A { base: 1 }
    let b = B { base: 2 }
    return read(a) + read(b)
}
)KEL";
    }
    const auto dyn = build_source(dyn_source, work, "dyn-release", 3, false);
    check(dyn.ok, "dyn fixture emits at O3: " + dyn.error);
    check(dyn.ir.find("vfn_ptr") != std::string::npos &&
              dyn.ir.find("!invariant.load") != std::string::npos,
          "dyn_call vtable slot loads carry !invariant.load");

    const auto context_source = work / "context.keel";
    {
        std::ofstream output(context_source);
        output << R"KEL(import std.task.{TaskMgr}
const KEY: Key[i64] = Key[i64] {}
@no_suspend fn step(acc: i64, value: i64, i: i64) -> i64 {
    return acc.wrapping_add(value) ^ i
}
@inline(never) @no_suspend fn contextual(limit: i64, seed: i64) -> i64 {
    let mut acc = seed
    for i in 0..limit {
        let value = context.get(KEY) orelse { return -1 }
        acc = step(acc, value, i)
    }
    return acc
}
@inline(never) @no_suspend fn trap_first(limit: i64, shift: i64) -> i64 {
    let mut acc = 1
    for i in 0..limit {
        let next = acc << shift
        let value = context.get(KEY) orelse { return -1 }
        acc = next ^ value
    }
    return acc
}
fn main() -> i64 {
    assert_eq(trap_first(0, 64), 1)
    let tasks = TaskMgr.local(1)
    match tasks.spawn(|| {
        with (KEY: 5) { assert_eq(contextual(4, 7), 31) }
    }) { .Ok(_) => void, .Err(_) => assert_eq(0, 1) }
    assert_eq(if tasks.join(0) { 1 } else { 0 }, 1)
    tasks.destroy()
    return 0
}
)KEL";
    }
    const auto context = build_source(context_source, work, "context-release", 3, false);
    check(context.ok, "context loop fixture emits at O3: " + context.error);
    check(context.ir.find("ctx.cached") != std::string::npos,
          "HoistContextLookupPass runs before late loop optimization");
}

void test_logical_short_circuit(const std::filesystem::path& work) {
    const auto source = work / "short_circuit.keel";
    {
        std::ofstream output(source);
        output << R"KEL(fn bump() -> bool {
    println("bump")
    return true
}
fn leaf(a: bool, b: bool) -> i64 {
    if a && b { return 1 }
    return 0
}
fn chain3(a: bool, b: bool, c: bool) -> i64 {
    if a && b && c { return 1 }
    return 0
}
fn mixed(a: bool, b: bool, c: bool) -> i64 {
    if (a || b) && c { return 1 }
    return 0
}
fn combo(a: bool, b: bool, c: bool, d: bool) -> i64 {
    if (a && b) || (c && d) { return 1 }
    return 0
}
fn main() -> i64 {
    let zero = 0
    let guarded_and = false && (100 / zero > 1)
    assert_eq(if guarded_and { 1 } else { 0 }, 0)
    let guarded_or = true || (100 / zero > 1)
    assert_eq(if guarded_or { 1 } else { 0 }, 1)

    let first = false && bump()
    assert_eq(if first { 1 } else { 0 }, 0)
    let second = true && bump()
    assert_eq(if second { 1 } else { 0 }, 1)
    let third = true || bump()
    assert_eq(if third { 1 } else { 0 }, 1)
    let fourth = false || bump()
    assert_eq(if fourth { 1 } else { 0 }, 1)

    assert_eq(leaf(false, false), 0)
    assert_eq(leaf(true, false), 0)
    assert_eq(leaf(false, true), 0)
    assert_eq(leaf(true, true), 1)
    assert_eq(chain3(true, true, false), 0)
    assert_eq(chain3(true, true, true), 1)
    assert_eq(mixed(true, false, false), 0)
    assert_eq(mixed(false, true, true), 1)

    for i in 0..16 {
        let a = (i & 1) != 0
        let b = (i & 2) != 0
        let c = (i & 4) != 0
        let d = (i & 8) != 0
        let want = if (i & 3) == 3 { 1 } else if (i & 12) == 12 { 1 } else { 0 }
        assert_eq(combo(a, b, c, d), want)
    }
    return 0
}
)KEL";
    }

    const auto debug = build_source(source, work, "short-circuit-debug", 0, true);
    check(debug.ok, "short-circuit fixture builds at O0 with DWARF 5 verification: " + debug.error);
    const auto main_body = function_body(debug.ir, "@keel_fn_main");
    check(main_body.find("phi i1") != std::string_view::npos,
          "&& and || lower to a short-circuit PHI instead of bitwise and/or");
    check(main_body.find("logic.and.rhs") != std::string_view::npos,
          "&& keeps the rhs in its own basic block");
    check(main_body.find("keel_trap") != std::string_view::npos,
          "the unevaluated rhs trap guard is still emitted for the short-circuited path");
    if (debug.ok) {
        std::string output;
        const int code = run_and_capture(debug.executable, output);
        check(code == 0, "false && trapped rhs and true || trapped rhs do not trap at O0" +
                             (code == 0 ? std::string() : " (exit " + std::to_string(code) + "): " + output));
        check(output == "bump\nbump\n",
              "false && bump(), true || bump() skip the call; true && bump(), false || bump() run it" +
                  (output == "bump\nbump\n" ? std::string() : ": " + output));
    }

    const auto release = build_source(source, work, "short-circuit-release", 3, true);
    check(release.ok, "short-circuit fixture builds at O3: " + release.error);
    if (release.ok) {
        std::string output;
        const int code = run_and_capture(release.executable, output);
        check(code == 0, "short-circuit guards and side-effect ordering hold at O3" +
                             (code == 0 ? std::string() : " (exit " + std::to_string(code) + "): " + output));
        check(output == "bump\nbump\n",
              "O3 keeps the same short-circuit side-effect order" +
                  (output == "bump\nbump\n" ? std::string() : ": " + output));
    }
}

void test_compact_result_returns(const std::filesystem::path& work) {
    const auto source = work / "result-returns.keel";
    {
        std::ofstream file(source);
        file << R"KEEL(enum Fault { Missing, Denied, }

@inline(.never)
fn result_leaf(code: i64) -> Result[i64, Fault] {
    if code == 1 { return Err(Fault.Missing) }
    if code == 2 { return Err(Fault.Denied) }
    return Ok(code)
}

@inline(.never)
fn result_forward(code: i64) -> Result[i64, Fault] {
    defer println("leave forward")
    return Ok(try result_leaf(code))
}

@inline(.never)
fn result_callback(code: i64) -> Result[i64, Fault] {
    return result_forward(code)
}

@inline(.never)
fn result_from_callback(code: i64, callback: fn(i64) -> Result[i64, Fault]) -> Result[i64, Fault] {
    return callback(code)
}

fn main() -> i64 {
    let value = result_forward(-9223372036854775807) catch |_| { 0 }
    assert_eq(value, -9223372036854775807)
    let missing = result_forward(1)
    assert_eq(match missing { Err(Fault.Missing) => 1, _ => 0 }, 1)
    let denied = result_forward(2)
    assert_eq(match denied { Err(Fault.Denied) => 1, _ => 0 }, 1)
    let indirect = result_from_callback(2, result_callback)
    assert_eq(match indirect { Err(Fault.Denied) => 1, _ => 0 }, 1)
    return 0
}
)KEEL";
    }

    const auto release = build_source(source, work, "result-returns", 3, true);
    check(release.ok, "Result return fixture builds at O3: " + release.error);
    if (!release.ok) return;
#if defined(__aarch64__) || (defined(__x86_64__) && !defined(_WIN32))
    check(release.ir.find("define { i64, i64 } @keel_fn_result_leaf(") != std::string::npos,
          "direct-only integer Result returns in two registers");
    check(release.ir.find("define { i64, i64 } @keel_fn_result_forward(") != std::string::npos,
          "try with cleanup retains the compact return ABI");
    check(release.ir.find("define { i1, i64, %enum.Fault } @keel_fn_result_callback(") != std::string::npos,
          "address-taken Result function keeps its callable ABI");
#endif
    std::string output;
    const int code = run_and_capture(release.executable, output);
    check(code == 0 && output == "leave forward\nleave forward\nleave forward\nleave forward\n",
          "direct and indirect Result calls preserve integer payloads, error tags and try cleanup: " + output);
}

#endif

}  // namespace

int main() {
    namespace fs = std::filesystem;
    const auto work = fs::temp_directory_path() /
        ("keel-llvm-perf-" + std::to_string(static_cast<long long>(KEEL_GETPID())));
    std::error_code error;
    fs::remove_all(work, error);
    fs::create_directories(work, error);

    test_kir_native_arrays(work);
    test_array_bounds_and_constant_fold(work);
    test_packed_struct_array_alignment(work);
    test_release_size_and_strip(work);
    test_wasm_libc_declarations();
    test_cross_module_stackless(work);
#if KEEL_TEST_LEGACY_STAGE0
    test_wasm_layout_and_execution(work);
    test_inline_select(work);
    test_invariant_and_context_hoisting(work);
    test_logical_short_circuit(work);
    test_compact_result_returns(work);
#endif

    fs::remove_all(work, error);
    if (failures != 0) {
        std::cerr << failures << " LLVM performance test(s) failed\n";
        return 1;
    }
    std::cout << "All LLVM performance tests passed\n";
    return 0;
}
