#include "keel/build/global_cache.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/codegen/llvm_backend.hpp"

#include <llvm/AsmParser/Parser.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/Module.h>
#include <llvm/Object/BuildID.h>
#include <llvm/Object/MachO.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/Support/SourceMgr.h>

#include <algorithm>
#include <filesystem>
#include <iostream>
#include <stdexcept>

namespace {
namespace fs = std::filesystem;
using keel::codegen::CodegenOptions;
using keel::codegen::KirSourceLocationTable;
using keel::codegen::LlvmBackend;

void require(bool condition, const std::string& message) {
    if (!condition) throw std::runtime_error(message);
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

std::string nested_kir(const fs::path& root) {
    const auto workspace_file = (root / "app" / "src" / "main.keel").generic_string();
    const auto package_file = (root / "dep" / "lib" / "calc.keel").generic_string();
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

std::string test_release_metadata(const fs::path& root, const fs::path& object) {
    const auto kir = nested_kir(root);
    keel::sema::TypePool types;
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
    require(LlvmBackend::run_executable(executable.string(), error) == 101,
            "stripped executable failed to run its controlled trap: " + error);
    return executable;
}
#endif
}  // namespace

int main() {
    try {
        const TestDirectory work;
        const auto object = work.path / "optimized.o";
        const auto first = test_release_metadata(work.path / "checkout-a", object);
        const auto second = test_release_metadata(work.path / "checkout-b", work.path / "other.o");
        require(first == second, "optimized objects differ across virtualized worktrees");
#if !defined(_WIN32)
        test_release_sidecar(work.path, object);
#endif
        std::cout << "Release line tables and sidecar tests passed\n";
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
