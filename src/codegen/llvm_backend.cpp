#include "keel/codegen/llvm_backend.hpp"
#include "llvm_stackless.hpp"
#include "keel/build/options.hpp"
#include "keel/build/ephemeral_probe.hpp"
#include "keel/build/wasm_chunks.hpp"
#include "keel/build/wasm_split.hpp"
#include "keel/build/global_cache.hpp"
#include "keel/build/step_dag.hpp"
#include "keel/build/cache_storage.hpp"
#include "keel/build/registry.hpp"
#include "keel/codegen/kir_backend.h"
#include "keel/codegen/target_abi.hpp"
#include "keel/common/literals.hpp"
#include "keel/common/target.hpp"
#include "../driver/c_interop.hpp"
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <sstream>
#include "keel/codegen/kir_analysis.hpp"
#include "keel/kir/template_ir.hpp"
#include "keel/runtime/rt_internal.h"
#include "keel/runtime/rt_types.h"
#include "keel/shim/link_timings.h"
#include "keel/shim/llvm_lld_shim.h"

#include <llvm/ADT/APFloat.h>
#include <llvm/ADT/StringExtras.h>
#include <llvm/ADT/StringSwitch.h>
#include <llvm/Analysis/AssumptionCache.h>
#include <llvm/BinaryFormat/Magic.h>
#include <llvm/Analysis/InlineCost.h>
#include <llvm/Analysis/LazyValueInfo.h>
#include <llvm/Analysis/LoopInfo.h>
#include <llvm/Analysis/ScalarEvolution.h>
#include <llvm/Analysis/ValueTracking.h>
#include <llvm/Config/llvm-config.h>
#include <llvm/IR/ConstantRange.h>
#include <llvm/IR/DIBuilder.h>
#include <llvm/Object/Archive.h>
#include <llvm/Object/COFF.h>
#include <llvm/Object/ELFObjectFile.h>
#include <llvm/Object/MachO.h>
#include <llvm/Object/Wasm.h>
#include <llvm/Support/BLAKE3.h>
#include <llvm/Support/MemoryBuffer.h>
#include <llvm/IR/Dominators.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/IntrinsicInst.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/MDBuilder.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/MC/TargetRegistry.h>
#include <llvm/Support/CodeGen.h>
#include <llvm/Support/Compression.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/ModRef.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/Program.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Target/TargetMachine.h>
#include <llvm/Target/TargetOptions.h>
#include <llvm/TargetParser/Host.h>
#include <llvm/TargetParser/Triple.h>
#include <llvm/Transforms/InstCombine/InstCombine.h>
#include <llvm/Transforms/IPO/DeadArgumentElimination.h>
#include <llvm/Transforms/Coroutines/CoroCleanup.h>
#include <llvm/Transforms/Coroutines/CoroEarly.h>
#include <llvm/Transforms/Coroutines/CoroElide.h>
#include <llvm/Transforms/Coroutines/CoroSplit.h>
#include <llvm/Transforms/Scalar/SimplifyCFG.h>
#include <llvm/Transforms/Utils/BasicBlockUtils.h>
#include <llvm/Transforms/Utils/Cloning.h>
#include <llvm/Transforms/Utils/Local.h>
#include <llvm/Transforms/Utils/LoopSimplify.h>
#include <lld/Common/Driver.h>

#include <bit>
#include <algorithm>
#include <atomic>
#include <charconv>
#include <chrono>
#include <cmath>
#include <cstddef>
#include <cstdlib>
#include <initializer_list>
#include <limits>
#include <memory>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <vector>

#if KEEL_HAS_LLD_WASM
LLD_HAS_DRIVER(wasm)
#endif

#if defined(__APPLE__)
LLD_HAS_DRIVER(macho)
#elif defined(_WIN32)
LLD_HAS_DRIVER(coff)
#else
LLD_HAS_DRIVER(elf)
#endif

namespace {

}

extern "C" void keel_backend_set_global_cache_dir(const char* path) {
    keel::build::set_cli_hot_cache(path ? path : "");
}

extern "C" int64_t keel_backend_configure_cache(const char* workspace, const char* global) {
    try {
        keel::build::set_cli_hot_cache(global);
        keel::build::set_cache_workspace(workspace);
        return 0;
    } catch (const std::exception& error) {
        fprintf(stderr, "error: %s\n", error.what());
        return 1;
    }
}

namespace keel::codegen {

const std::string* KirSourceLocationTable::file(uint32_t id) const noexcept {
    return id < files.size() ? &files[id] : nullptr;
}

namespace {

int64_t monotonic_now_ns() {
    return std::chrono::duration_cast<std::chrono::nanoseconds>(
               std::chrono::steady_clock::now().time_since_epoch())
        .count();
}

double elapsed_us(int64_t start_ns) {
    return static_cast<double>(monotonic_now_ns() - start_ns) / 1000.0;
}

}  // namespace

uint64_t target_abi_fingerprint(const TargetDescriptor& target) noexcept {
    uint64_t hash = 14695981039346656037ULL;
    const auto byte = [&](uint8_t value) {
        hash = (hash ^ value) * 1099511628211ULL;
    };
    const auto integer = [&](uint64_t value, unsigned width) {
        for (unsigned i = 0; i < width; ++i) {
            byte(static_cast<uint8_t>(value));
            value >>= 8;
        }
    };
    for (std::string_view field : {target.triple, target.os, target.arch, target.abi}) {
        integer(field.size(), 8);
        for (unsigned char value : field) byte(value);
    }
    integer(target.pointer_width, 2);
    byte(static_cast<uint8_t>(target.endian));
    integer(target.abi_version, 4);
    integer(target.kir_version, 4);
    return hash;
}

uint64_t keel_semantic_type_id_64(std::string_view package_fingerprint,
                                 std::string_view canonical_name) {
    return build::semantic_id_64(package_fingerprint, canonical_name);
}

bool is_abi_compatible(const TargetDescriptor& a, const TargetDescriptor& b) noexcept {
    return a == b;
}

namespace {

constexpr uint32_t kMaxUnicodeScalar = 0x10FFFF;
constexpr uint32_t kFirstSurrogate = 0xD800;
constexpr uint32_t kLastSurrogate = 0xDFFF;

TargetDescriptor describe_target(const llvm::Triple& triple, const llvm::DataLayout& layout) {
    constexpr uint32_t german_text_abi_version = 2;
    auto abi = triple.getEnvironmentName().str();
    if (triple.isMacOSX()) abi = triple.isAArch64() ? "darwin-aapcs64" : "darwin";
    if (triple.isOSLinux() && triple.isAArch64()) abi = "aapcs64-" + abi;
    if (triple.isOSLinux() && triple.getArch() == llvm::Triple::x86_64) abi = "sysv-" + abi;
    return {llvm::Triple::normalize(triple.str()), triple.isMacOSX() ? "macos" : triple.getOSName().str(),
            llvm::Triple::getArchTypeName(triple.getArch()).str(), std::move(abi),
            static_cast<uint16_t>(layout.getPointerSizeInBits()),
            layout.isLittleEndian() ? Endian::Little : Endian::Big, german_text_abi_version};
}

void ensure_targets_initialized() {
    static const bool init = [] {
        llvm::InitializeNativeTarget();
        llvm::InitializeNativeTargetAsmPrinter();
        llvm::InitializeNativeTargetAsmParser();
        LLVMInitializeWebAssemblyTargetInfo();
        LLVMInitializeWebAssemblyTarget();
        LLVMInitializeWebAssemblyTargetMC();
        LLVMInitializeWebAssemblyAsmPrinter();
        LLVMInitializeWebAssemblyAsmParser();
        return true;
    }();
    (void)init;
}

llvm::Triple normalized_target(std::string_view target_triple) {
    if (target_triple == wasip2_target_triple)
        target_triple = "wasm32-unknown-wasip2";
    if (!target_triple.empty()) return llvm::Triple(llvm::Triple::normalize(target_triple));

    llvm::Triple triple(llvm::Triple::normalize(llvm::sys::getDefaultTargetTriple()));
#if defined(__APPLE__)
    triple.setOSName("macosx" KEEL_MACOS_PROGRAM_MIN_VERSION);
#endif
    return triple;
}

std::unique_ptr<llvm::TargetMachine> create_target_machine(std::string_view target_triple,
                                                           llvm::OptimizationLevel level,
                                                           std::string& error_out,
                                                           std::string split_dwarf_file = {},
                                                           bool shared_library = false) {
    ensure_targets_initialized();
    auto triple = normalized_target(target_triple);
    std::string target_err;
    const auto* target = llvm::TargetRegistry::lookupTarget(triple, target_err);
    if (!target) {
        error_out = "LLVM lookupTarget failed: " + target_err;
        return nullptr;
    }
    const auto opt_level = level == llvm::OptimizationLevel::O3 ? llvm::CodeGenOptLevel::Aggressive
                           : level == llvm::OptimizationLevel::O0 ? llvm::CodeGenOptLevel::None
                                                                  : llvm::CodeGenOptLevel::Default;
    const std::string cpu = triple.isAArch64() && triple.isOSDarwin() ? "apple-m1" : "generic";
    llvm::TargetOptions options;
    const bool wasm = triple.isWasm();
    options.FunctionSections = wasm;
    options.DataSections = wasm;
    if (!split_dwarf_file.empty()) {
        options.MCOptions.SplitDwarfFile = std::move(split_dwarf_file);
        options.MCOptions.DwarfVersion = 5;
    }
    std::unique_ptr<llvm::TargetMachine> tm(
        target->createTargetMachine(triple, cpu, wasm ? "+bulk-memory,+sign-ext,+nontrapping-fptoint" : "",
                                    options, wasm && !shared_library ? llvm::Reloc::Static : llvm::Reloc::PIC_,
                                    std::nullopt, opt_level));
    if (!tm) error_out = "LLVM failed to create TargetMachine";
    return tm;
}

std::string find_first_existing(std::initializer_list<std::string> candidates) {
    for (const auto& c : candidates) {
        if (llvm::sys::fs::exists(c)) return c;
    }
    return {};
}

bool is_numeric_task_submission(std::string_view symbol) {
    return symbol == "keel_vthread_spawn_dispatch" || symbol == "keel_vthread_scope_spawn_dispatch";
}

template<class Type, class Ptr, class Declare>
void declare_select_abi(Type i64, Type void_type, Ptr ptr, Declare declare) {
    declare("keel_abi_select_create", i64, {i64});
    declare("keel_abi_select_set_recv", void_type, {i64, i64, i64});
    declare("keel_abi_select_set_send", void_type, {i64, i64, i64, i64});
    declare("keel_abi_select_set_tick", void_type, {i64, i64, i64});
    declare("keel_abi_select_set_canceled", void_type, {i64, i64});
    declare("keel_abi_select_wait", i64, {i64});
    declare("keel_abi_select_status", i64, {i64});
    declare("keel_abi_select_value", i64, {i64});
    declare("keel_abi_select_destroy", void_type, {i64});
    declare("keel_abi_select_wait_inline_ex", i64, {ptr, i64, ptr, ptr});
}

class LlvmLowerer {
public:
    LlvmLowerer(const ir::IrModule& mod, llvm::LLVMContext& ctx, const llvm::TargetMachine& tm, bool release_opt,
                bool verify_llvm, bool internalize, bool shared_library, const KirModuleContracts* contracts,
                int shard_index = -1,
                int shard_count = 1,
                const KirSourceLocationTable* locations = nullptr,
                std::string split_dwarf_file = {},
                bool line_tables = false,
                const build::PathVirtualizer* path_virtualizer = nullptr,
                const std::unordered_set<std::string>* native_dylib_symbols = nullptr,
                bool bridge_entry = false)
        : mod_(mod), tp_(*mod.types), ctx_(ctx), builder_(ctx), release_opt_(release_opt),
          internalize_(internalize), shared_library_(shared_library), verify_llvm_(verify_llvm),
          shard_index_(shard_index),
          shard_count_(shard_count), locations_(locations), contracts_(contracts),
          line_tables_(line_tables), path_virtualizer_(path_virtualizer),
          native_dylib_symbols_(native_dylib_symbols), bridge_entry_(bridge_entry) {
        if (release_opt) {
            const std::unordered_set<std::string> no_private_traits;
            devirt_ = ir::analyze_context_devirt(mod_, shared_library_,
                                                contracts ? contracts->private_traits : no_private_traits);
        }
        const auto& package = wasm_chunk() ? wasm_chunk()->package : mod.package_name;
        llvm_mod_ = std::make_unique<llvm::Module>(package.empty() ? "keel_module" : package, ctx_);
        llvm_mod_->setTargetTriple(tm.getTargetTriple());
        llvm_mod_->setDataLayout(tm.createDataLayout());
        const auto target = describe_target(llvm_mod_->getTargetTriple(), llvm_mod_->getDataLayout());
        llvm_mod_->addModuleFlag(llvm::Module::Error, "keel.abi.fingerprint",
                                 llvm::ConstantInt::get(i64_ty(), target_abi_fingerprint(target)));
        if (!release_opt_ || line_tables_) init_debug_info(std::move(split_dwarf_file));
    }

    std::unique_ptr<llvm::Module> build(std::string& error_out) {
        declare_runtime();
        declare_types();
        declare_functions();
        const auto task_adapters = bind_numeric_task_dispatch();
        emit_vtables();
        bool has_main = false;
        kir::SemTypeId main_ret = tp_.void_type();
        for (const auto& fn : mod_.functions) {
            if (fn.name == "main") {
                has_main = true;
                main_ret = fn.ret_type;
            }
            if (!function_is_external(fn)) emit_function(fn);
        }
        for (auto* adapter : task_adapters)
            if (adapter->use_empty()) adapter->eraseFromParent();

        if (has_main && !bridge_entry_ && !shared_library_ && !llvm_mod_->getTargetTriple().isWasm()) {
            emit_c_main_wrapper(main_ret);
        }
        promote_read_only_arrays();
        if (dib_) dib_->finalize();
        for (auto* fn : compact_result_candidates_) compact_result_return(*fn);

        if (verify_llvm_) {
            std::string verify_err;
            llvm::raw_string_ostream os(verify_err);
            if (llvm::verifyModule(*llvm_mod_, &os)) {
                error_out = "LLVM IR verification failed:\n" + verify_err;
                return nullptr;
            }
        }
        return std::move(llvm_mod_);
    }

    // Layout follows the same physical types and logical field paths as codegen.
    // The result is size/alignment followed by offset/size/alignment per field.
    std::string type_layout(kir::SemTypeId id) {
        auto* type = llvm_type(id);
        const auto& layout = llvm_mod_->getDataLayout();
        if (type->isVoidTy()) return "0 1";
        std::string result = std::to_string(layout.getTypeAllocSize(type).getFixedValue()) +
            " " + std::to_string(layout.getABITypeAlign(type).value());
        if (auto* structure = llvm::dyn_cast<llvm::StructType>(type)) {
            const auto* record = std::get_if<kir::StructTypeSem>(&tp_.get(id).kind);
            const auto paths = field_paths_.find(type);
            const auto count = record ? record->fields.size() : structure->getNumElements();
            for (unsigned i = 0; i < count; ++i) {
                uint64_t offset = 0;
                llvm::Type* member = type;
                const auto descend = [&](unsigned index) {
                    auto* physical = llvm::cast<llvm::StructType>(member);
                    offset += layout.getStructLayout(physical)->getElementOffset(index);
                    member = physical->getElementType(index);
                };
                if (paths == field_paths_.end()) descend(i);
                else for (const auto index : paths->second[i]) descend(index);
                const auto alignment = std::max<uint64_t>(record ? record->fields[i].alignment : 0,
                    record && record->packed ? 1 : layout.getABITypeAlign(member).value());
                result += " " + std::to_string(offset) +
                    " " + std::to_string(layout.getTypeAllocSize(member).getFixedValue()) +
                    " " + std::to_string(alignment);
            }
        }
        return result;
    }

private:
    const WasmChunkLinkage* wasm_chunk() const {
        return contracts_ ? contracts_->wasm_chunk : nullptr;
    }

    bool function_is_external(const ir::IrFunction& fn) const {
        return fn.is_extern || (wasm_chunk() && wasm_chunk()->imports.contains(fn.name));
    }

    const ir::IrModule& mod_;
    const kir::TypePool& tp_;
    llvm::LLVMContext& ctx_;
    llvm::IRBuilder<> builder_;
    std::string_view current_package_;
    bool release_opt_;
    bool internalize_;
    bool shared_library_;
    bool verify_llvm_;
    int shard_index_;
    int shard_count_;
    const KirSourceLocationTable* locations_ = nullptr;
    const KirModuleContracts* contracts_;
    bool line_tables_;
    const build::PathVirtualizer* path_virtualizer_;
    const std::unordered_set<std::string>* native_dylib_symbols_;
    bool bridge_entry_;
    std::unique_ptr<llvm::Module> llvm_mod_;
    std::unique_ptr<llvm::DIBuilder> dib_;
    llvm::DICompileUnit* di_cu_ = nullptr;
    llvm::DIFile* di_main_file_ = nullptr;
    std::unordered_map<std::string, llvm::DIFile*> di_files_;
    std::unordered_map<std::string, llvm::DISubprogram*> di_subprograms_;
    llvm::DISubprogram* cur_di_subprogram_ = nullptr;
    const KirFunctionSourceLocations* cur_di_locations_ = nullptr;
    size_t di_location_cursor_ = 0;
    std::unordered_map<llvm::Constant*, llvm::GlobalVariable*> constant_arrays_;

    struct ArrayInitialization {
        llvm::AllocaInst* slot;
        llvm::Instruction* copy;
        llvm::GlobalVariable* source;
    };
    std::vector<ArrayInitialization> read_only_arrays_;

    std::unordered_map<kir::SemTypeId, llvm::Type*> type_cache_;
    std::unordered_map<llvm::Type*, unsigned> explicit_alignment_;
    std::unordered_map<llvm::Type*, std::vector<std::vector<unsigned>>> field_paths_;
    std::unordered_map<std::string, llvm::Function*> fn_map_;
    std::unordered_set<llvm::Function*> wasm_math_intrinsics_;
    std::vector<llvm::Function*> compact_result_candidates_;
    std::unordered_map<llvm::Function*, llvm::Function*> spawn_trampolines_;
    std::unordered_map<llvm::Function*, llvm::Function*> trap_deciders_;
    llvm::Function* island_unpin_ = nullptr;
    std::unordered_map<llvm::Function*, std::vector<kir::SemTypeId>> borrowed_functions_;
    std::unordered_map<llvm::Function*, llvm::Function*> closure_entries_;
    std::unordered_map<std::string, llvm::GlobalVariable*> vtable_map_;
    llvm::StructType* dyn_trait_ty_ = nullptr;
    llvm::StructType* german_text_ty_ = nullptr;
    std::unordered_set<llvm::Type*> native_trap_layouts_;
    ir::ContextDevirtSummary devirt_;
    ir::TirLastUses last_uses_;
    std::unordered_set<const llvm::Value*> borrowed_array_slots_;
    std::vector<std::pair<uint64_t, llvm::Value*>> lexical_context_;
    struct Evidence {
        uint64_t key;
        llvm::StringRef slot;
        llvm::Value* frame;
        llvm::Value* cleanup;
    };
    std::vector<Evidence> evidence_;
    std::vector<Evidence> legacy_error_evidence_;
    std::unordered_map<std::string, llvm::Value*> cleanup_nodes_;
    std::unordered_map<std::string, std::vector<llvm::Function*>> vtable_thunks_;

    using LocalScope = std::unordered_map<std::string, std::pair<llvm::Value*, kir::SemTypeId>>;
    std::vector<LocalScope> scopes_;
    std::vector<std::pair<llvm::BasicBlock*, llvm::BasicBlock*>> loop_stack_;

    llvm::Function* cur_llvm_fn_ = nullptr;
    kir::SemTypeId cur_fn_ret_ = kir::kInvalidType;
    struct ActivationReturn {
        llvm::BasicBlock* exit;
        llvm::Value* value;
    };
    std::optional<ActivationReturn> activation_return_;
    std::vector<llvm::Value*> evacuation_destinations_;
    std::unordered_map<kir::SemTypeId, llvm::Function*> evacuation_helpers_;

    llvm::PointerType* ptr_ty() { return llvm::PointerType::get(ctx_, 0); }
    llvm::IntegerType* i1_ty() { return llvm::Type::getInt1Ty(ctx_); }
    llvm::IntegerType* i8_ty() { return llvm::Type::getInt8Ty(ctx_); }
    llvm::IntegerType* i32_ty() { return llvm::Type::getInt32Ty(ctx_); }
    llvm::IntegerType* i64_ty() { return llvm::Type::getInt64Ty(ctx_); }
    llvm::IntegerType* intptr_ty() { return llvm_mod_->getDataLayout().getIntPtrType(ctx_); }
    llvm::ConstantInt* intptr(uint64_t value) { return llvm::ConstantInt::get(intptr_ty(), value); }
    llvm::Type* f64_ty() { return llvm::Type::getDoubleTy(ctx_); }
    llvm::Type* void_ty() { return llvm::Type::getVoidTy(ctx_); }

    llvm::StructType* german_text_type() {
        if (german_text_ty_) return german_text_ty_;
        std::vector<llvm::Type*> fields;
        for (unsigned i = 0; i < 2; ++i) {
            fields.push_back(ptr_ty());
            if (intptr_ty()->isIntegerTy(32)) fields.push_back(i32_ty());
        }
        fields.push_back(i32_ty());
        fields.push_back(llvm::ArrayType::get(i8_ty(), 4));
        fields.push_back(llvm::ArrayType::get(i64_ty(), 0));
        german_text_ty_ = llvm::StructType::get(ctx_, fields);
        assert(layout_size(german_text_ty_) == sizeof(keel_str_t));
        return german_text_ty_;
    }

    bool german_text(kir::SemTypeId type) {
        return type == tp_.string_type() || type == tp_.bytes_type();
    }

    llvm::Constant* string_literal(std::string_view text) {
        auto* layout = german_text_type();
        if (text.empty()) return llvm::Constant::getNullValue(layout);
        assert(text.size() <= UINT32_MAX);
        llvm::SmallVector<llvm::Constant*> fields;
        fields.push_back(builder_.CreateGlobalString(text, ".str", 0, llvm_mod_.get()));
        for (unsigned i = 1; i < layout->getNumElements(); ++i)
            fields.push_back(llvm::Constant::getNullValue(layout->getElementType(i)));
        fields[fields.size() - 3] = builder_.getInt32(static_cast<uint32_t>(text.size()));
        fields[fields.size() - 2] = llvm::ConstantDataArray::get(ctx_,
            llvm::ArrayRef<uint8_t>({0, 0, 0, KEEL_STR_TAG_STATIC}));
        return llvm::ConstantStruct::get(layout, fields);
    }

    llvm::Value* string_slot(llvm::Value* value) {
        auto* slot = create_entry_alloca(german_text_type(), "str.value");
        builder_.CreateStore(value, slot);
        return slot;
    }

    llvm::Value* string_result(llvm::StringRef helper, llvm::ArrayRef<llvm::Value*> args) {
        auto* out = create_entry_alloca(german_text_type(), "str.result");
        llvm::SmallVector<llvm::Value*> operands{out};
        operands.append(args.begin(), args.end());
        island_runtime(helper, void_ty(), operands);
        return builder_.CreateLoad(german_text_type(), out);
    }

    llvm::Value* string_from_c(llvm::Value* value) {
        return string_result("keel_str_value_borrow_cstr", {value});
    }

    llvm::Value* string_to_c(llvm::Value* value, llvm::Value** scratch_used = nullptr) {
        if (auto* literal = llvm::dyn_cast<llvm::Constant>(value)) {
            auto* pointer = literal->getAggregateElement(0u);
            if (pointer && !pointer->isNullValue()) return pointer;
        }
        auto* slot = string_slot(value);
        auto* scratch = create_entry_alloca(llvm::ArrayType::get(i8_ty(), sizeof(keel_str_t)), "str.cstr");
        if (scratch_used) *scratch_used = scratch;
        return island_runtime("keel_str_value_cstr", ptr_ty(), {slot, scratch});
    }

    llvm::Value* string_address(llvm::Value* value) {
        return island_runtime("keel_str_value_address", ptr_ty(), {string_slot(value)});
    }

    llvm::Value* concat_strings(llvm::Value* a, llvm::Value* b) {
        return string_result("keel_str_value_concat", {string_slot(a), string_slot(b)});
    }

    llvm::Value* equal_strings(llvm::Value* a, llvm::Value* b) {
        return island_runtime("keel_str_value_eq", i1_ty(), {string_slot(a), string_slot(b)});
    }

    llvm::Value* copy_string_segment(llvm::Value* data, llvm::Value* length, bool require_backing = false) {
        return string_result("keel_str_value_copy", {
            data, builder_.CreateZExtOrTrunc(length, intptr_ty()), builder_.getInt32(require_backing)});
    }

    llvm::Value* string_meta(llvm::Value* value) {
        const unsigned metadata = german_text_type()->getNumElements() - 2;
        return builder_.CreateExtractValue(value, {metadata, 3});
    }

    llvm::Value* string_is_inline(llvm::Value* value) {
        return builder_.CreateICmpULT(string_meta(value), builder_.getInt8(KEEL_STR_TAG_STATIC));
    }

    llvm::Value* string_length(llvm::Value* value) {
        const unsigned metadata = german_text_type()->getNumElements() - 2;
        auto* length = builder_.CreateSelect(string_is_inline(value),
            builder_.CreateZExt(string_meta(value), i32_ty()),
            builder_.CreateExtractValue(value, metadata - 1));
        return builder_.CreateZExt(length, i64_ty());
    }

    llvm::Value* string_data(llvm::Value* value) {
        auto* external = builder_.CreateExtractValue(value, 0);
        auto* inlined = string_is_inline(value);
        if (auto* constant = llvm::dyn_cast<llvm::ConstantInt>(inlined); constant && constant->isZero())
            return external;
        return builder_.CreateSelect(inlined, string_slot(value), external);
    }

    llvm::Value* evacuate_text(llvm::Value* value) {
        auto* tag = builder_.CreateAnd(string_meta(value), builder_.getInt8(KEEL_STR_TAG_MASK));
        auto* island = builder_.CreateICmpEQ(tag, builder_.getInt8(KEEL_STR_TAG_ISLAND));
        if (auto* known = llvm::dyn_cast<llvm::ConstantInt>(island)) {
            if (known->isZero()) return value;
            return string_result("keel_str_value_evacuate", {string_slot(value)});
        }
        auto* direct = builder_.GetInsertBlock();
        auto* copy = llvm::BasicBlock::Create(ctx_, "str.evacuate", cur_llvm_fn_);
        auto* end = llvm::BasicBlock::Create(ctx_, "str.evacuated", cur_llvm_fn_);
        builder_.CreateCondBr(island, copy, end);
        builder_.SetInsertPoint(copy);
        auto* owned = string_result("keel_str_value_evacuate", {string_slot(value)});
        builder_.CreateBr(end);
        builder_.SetInsertPoint(end);
        auto* result = builder_.CreatePHI(german_text_type(), 2);
        result->addIncoming(value, direct);
        result->addIncoming(owned, copy);
        return result;
    }

    llvm::Value* import_string_result(llvm::Value* pointer, llvm::ArrayRef<llvm::Value*> scratch) {
        auto* value = string_from_c(pointer);
        if (scratch.empty()) return value;

        // A foreign function such as strchr can return a pointer into an
        // argument. Such a view must be copied before the adapter returns.
        auto* address = builder_.CreatePtrToInt(pointer, intptr_ty());
        llvm::Value* aliases_argument = builder_.getFalse();
        for (auto* buffer : scratch) {
            auto* offset = builder_.CreateSub(address, builder_.CreatePtrToInt(buffer, intptr_ty()));
            aliases_argument = builder_.CreateOr(aliases_argument,
                builder_.CreateICmpULT(offset, intptr(sizeof(keel_str_t))));
        }
        auto* foreign = builder_.GetInsertBlock();
        auto* copy = llvm::BasicBlock::Create(ctx_, "str.copy", cur_llvm_fn_);
        auto* end = llvm::BasicBlock::Create(ctx_, "str.return", cur_llvm_fn_);
        builder_.CreateCondBr(aliases_argument, copy, end);
        builder_.SetInsertPoint(copy);
        auto* owned = copy_string_segment(pointer, string_length(value));
        builder_.CreateBr(end);
        builder_.SetInsertPoint(end);
        auto* result = builder_.CreatePHI(german_text_type(), 2);
        result->addIncoming(value, foreign);
        result->addIncoming(owned, copy);
        return result;
    }

    // Debug builds carry DWARF 5 with one compile unit per LLVM module/CGU.
    // Source paths are virtualized to workspace-relative names so cached CGU
    // objects stay reusable across checkouts.
    void init_debug_info(std::string split_dwarf_file) {
        llvm_mod_->addModuleFlag(llvm::Module::Warning, "Dwarf Version", 5);
        llvm_mod_->addModuleFlag(llvm::Module::Warning, "Debug Info Version",
                                 llvm::DEBUG_METADATA_VERSION);
        if (!split_dwarf_file.empty())
            llvm_mod_->addModuleFlag(llvm::Module::Error, "Split DWARF", 1);
        dib_ = std::make_unique<llvm::DIBuilder>(*llvm_mod_);
        std::string source = "module.keel";
        if (locations_) {
            for (const auto& file : locations_->files) {
                if (!file.empty()) {
                    source = file;
                    break;
                }
            }
            if (source == "module.keel" && !line_tables_) {
                for (const auto& [name, function] : locations_->functions) {
                    if (!function.file.empty()) {
                        source = function.file;
                        break;
                    }
                }
            }
        }
        di_main_file_ = debug_file(source);
        di_cu_ = dib_->createCompileUnit(llvm::dwarf::DW_LANG_C11, di_main_file_,
                                         "keelc 0.2.0 (LLVM 23)", line_tables_, "", 0,
                                         std::move(split_dwarf_file), line_tables_
                                            ? llvm::DICompileUnit::LineTablesOnly
                                            : llvm::DICompileUnit::FullDebug);
    }

    std::filesystem::path virtual_debug_path(std::string_view raw) const {
        namespace fs = std::filesystem;
        build::PathVirtualizer fallback;
        const auto mapped = path_virtualizer_ ? path_virtualizer_->virtualize(raw)
                                              : fallback.virtualize(raw);
        if (mapped.starts_with("/keel-ws/") || mapped.starts_with("/keel-pkg/")) return mapped;

        fs::path path(mapped);
        if (path.has_root_path() || mapped == ".." || mapped.starts_with("../")) {
            auto name = path.filename();
            if (name.empty() || name == "." || name == "..") name = "module.keel";
            return fs::path("/keel-ext") / build::blake3_hex(mapped) / name;
        }
        if (path.empty() || path == "." || path == "..") path = "module.keel";
        const auto package = fs::path(llvm_mod_->getName().str()).filename().generic_string();
        const auto workspace = package.empty() || package == "." || package == ".."
            ? "keel_module" : package;
        constexpr std::string_view source_root = "/__keel_source__";
        fallback.add_mapping(std::string(source_root), build::workspace_virtual_prefix(workspace));
        return fallback.virtualize((fs::path(source_root) / path).generic_string());
    }

    llvm::DIFile* debug_file(std::string_view raw) {
        std::string key = raw.empty() ? std::string("module.keel") : std::string(raw);
        if (const auto found = di_files_.find(key); found != di_files_.end()) return found->second;

        auto path = line_tables_ ? virtual_debug_path(key) : std::filesystem::path(key);
        std::string filename = path.filename().string();
        if (filename.empty()) filename = key;
        std::string directory = line_tables_ ? path.parent_path().generic_string()
                                             : path.parent_path().string();
        if (!line_tables_ && path.is_absolute()) {
            // Keep cached CGU objects byte-identical across checkouts: name
            // absolute sources with their final two path components only.
            directory = path.parent_path().filename().string();
        }
        if (directory.empty()) directory = ".";
        auto* file = dib_->createFile(filename, directory);
        di_files_.emplace(std::move(key), file);
        return file;
    }

    llvm::DIType* debug_type(kir::SemTypeId type) {
        if (!dib_ || type == kir::kInvalidType) return nullptr;
        auto* llvm_type_id = llvm_type(type);
        if (!llvm_type_id || llvm_type_id->isVoidTy()) return nullptr;
        if (!llvm_type_id->isIntegerTy() && !llvm_type_id->isFloatingPointTy()) return nullptr;
        const auto bits = llvm_mod_->getDataLayout().getTypeSizeInBits(llvm_type_id);
        if (!bits.isFixed() || bits.getFixedValue() == 0) return nullptr;
        const unsigned encoding = llvm_type_id->isFloatingPointTy()
                                      ? llvm::dwarf::DW_ATE_float
                                      : llvm::dwarf::DW_ATE_signed;
        return dib_->createBasicType(tp_.to_string(type), bits.getFixedValue(), encoding);
    }

    llvm::DISubprogram* debug_subprogram(const ir::IrFunction& fn) {
        if (!dib_ || !di_cu_) return nullptr;
        if (const auto found = di_subprograms_.find(fn.name); found != di_subprograms_.end())
            return found->second;

        std::string file;
        unsigned line = 1;
        if (locations_) {
            if (const auto found = locations_->functions.find(fn.name);
                found != locations_->functions.end()) {
                    file = found->second.file;
                if (found->second.first.line) line = found->second.first.line;
            }
        }
        auto* scope_file = file.empty() ? di_cu_->getFile() : debug_file(file);
        std::vector<llvm::Metadata*> parameters;
        if (!line_tables_) {
            parameters.reserve(fn.params.size() + 1);
            parameters.push_back(debug_type(fn.ret_type));
            for (const auto& param : fn.params) parameters.push_back(debug_type(param.type));
        }
        auto* type = dib_->createSubroutineType(dib_->getOrCreateTypeArray(parameters));
        auto* subprogram = dib_->createFunction(
            di_cu_, fn.name, fn.name, scope_file, line, type, line,
            llvm::DINode::FlagZero, line_tables_
                ? llvm::DISubprogram::SPFlagDefinition | llvm::DISubprogram::SPFlagOptimized
                : llvm::DISubprogram::SPFlagDefinition);
        di_subprograms_.emplace(fn.name, subprogram);
        return subprogram;
    }

    // Statement locations are consumed in emission order. KIR emits `; @loc`
    // lines before the corresponding statement, so this keeps the line table
    // monotonic without attaching locations to structural bookkeeping code.
    void begin_statement_debug_location() {
        if (!dib_ || !cur_di_subprogram_) return;
        unsigned line = 1;
        unsigned column = 1;
        llvm::DILocalScope* scope = cur_di_subprogram_;
        if (cur_di_locations_) {
            const auto& locations = cur_di_locations_->instructions;
            if (!locations.empty()) {
                const auto index = std::min(di_location_cursor_, locations.size() - 1);
                const auto& location = locations[index];
                if (di_location_cursor_ < locations.size()) ++di_location_cursor_;
                if (location.line) line = location.line;
                if (location.column) column = location.column;
                if (line_tables_) {
                    if (const auto* path = locations_->file(location.file_id);
                        path && !path->empty()) {
                        auto* file = debug_file(*path);
                        if (file != cur_di_subprogram_->getFile())
                            scope = llvm::DILexicalBlockFile::get(ctx_, scope, file, 0);
                    }
                }
            } else if (cur_di_locations_->first.line) {
                line = cur_di_locations_->first.line;
                if (cur_di_locations_->first.column) column = cur_di_locations_->first.column;
            }
        }
        builder_.SetCurrentDebugLocation(
            llvm::DILocation::get(ctx_, line, column, scope));
    }

    void clear_debug_location() {
        builder_.SetCurrentDebugLocation(llvm::DebugLoc());
        cur_di_subprogram_ = nullptr;
        cur_di_locations_ = nullptr;
        di_location_cursor_ = 0;
    }

    void push_scope() { scopes_.emplace_back(); }
    void pop_scope() { if (!scopes_.empty()) scopes_.pop_back(); }

    llvm::Value* create_entry_alloca(llvm::Type* ty, const std::string& name, llvm::Align minimum = llvm::Align(1)) {
        llvm::IRBuilder<> tmp(&cur_llvm_fn_->getEntryBlock(), cur_llvm_fn_->getEntryBlock().begin());
        auto* slot = tmp.CreateAlloca(ty, nullptr, name);
        if (auto found = explicit_alignment_.find(ty); found != explicit_alignment_.end())
            slot->setAlignment(std::max(slot->getAlign(), llvm::Align(found->second)));
        slot->setAlignment(std::max(slot->getAlign(), minimum));
        return slot;
    }

    std::pair<llvm::Value*, kir::SemTypeId>* lookup_var(const std::string& name) {
        for (auto it = scopes_.rbegin(); it != scopes_.rend(); ++it) {
            if (auto f = it->find(name); f != it->end()) return &f->second;
        }
        return nullptr;
    }

    uint64_t enum_payload_slot_size(llvm::Type* type) {
        const auto size = llvm_mod_->getDataLayout().getTypeAllocSize(type).getFixedValue();
        return (std::max<uint64_t>(8, size) + 7) & ~7ULL;
    }

    void append_alignment(std::vector<llvm::Type*>& fields, unsigned alignment) {
        if (alignment > 1) fields.push_back(llvm::ArrayType::get(llvm::FixedVectorType::get(i8_ty(), alignment), 0));
    }

    void define_struct_layout(llvm::StructType* type, const kir::StructTypeSem& st) {
        const auto& layout = llvm_mod_->getDataLayout();
        // These two records mirror the runtime's keel_trap_info_t.
        const bool native_trap = st.is_repr_c && (st.name == "$isolate.native_trap" ||
            (st.name == "NativeTrapInfo" && st.defining_pkg == "std.err"));
        if (native_trap) native_trap_layouts_.insert(type);
        const auto field_layout = [&](const kir::StructFieldSem& field) -> llvm::Type* {
            if (native_trap && field.name == "message") return ptr_ty();
            return llvm_type(field.type);
        };
        const bool field_alignment = std::ranges::any_of(st.fields, [](const auto& field) { return field.alignment > 1; });
        std::vector<llvm::Type*> physical;
        if (!field_alignment && !(st.packed && st.alignment > 1)) {
            for (const auto& field : st.fields) {
                auto* underlying = field_layout(field);
                physical.push_back(underlying->isVoidTy() ? llvm::ArrayType::get(i8_ty(), 0) : underlying);
            }
            if (!st.packed) append_alignment(physical, st.alignment);
            if (st.alignment) explicit_alignment_[type] = st.alignment;
            type->setBody(physical, st.packed);
            return;
        }

        std::vector<std::vector<unsigned>> fields;
        llvm::Align aggregate(std::max(1u, st.alignment));
        uint64_t offset = 0;
        for (const auto& field : st.fields) {
            auto* underlying = field_layout(field);
            if (underlying->isVoidTy()) underlying = llvm::ArrayType::get(i8_ty(), 0);
            const auto natural = st.packed ? llvm::Align(1) : layout.getABITypeAlign(underlying);
            const auto required = std::max(natural, llvm::Align(std::max(1u, field.alignment)));
            aggregate = std::max(aggregate, required);
            const auto position = llvm::alignTo(offset, required);
            if (position != offset) physical.push_back(llvm::ArrayType::get(i8_ty(), position - offset));
            fields.push_back({static_cast<unsigned>(physical.size())});
            physical.push_back(underlying);
            offset = position + layout.getTypeAllocSize(underlying).getFixedValue();
        }
        if (aggregate > llvm::Align(1)) {
            std::vector<llvm::Type*> body{llvm::StructType::get(ctx_, physical, true)};
            append_alignment(body, aggregate.value());
            type->setBody(body);
            for (auto& path : fields) path.insert(path.begin(), 0);
            explicit_alignment_[type] = aggregate.value();
        } else {
            type->setBody(physical, true);
        }
        field_paths_.emplace(type, std::move(fields));
    }

    llvm::Value* extract_field(llvm::Value* aggregate, unsigned index, llvm::StringRef name = {}) {
        const auto custom = field_paths_.find(aggregate->getType());
        auto* value = custom == field_paths_.end() ? builder_.CreateExtractValue(aggregate, index, name)
            : builder_.CreateExtractValue(aggregate, custom->second.at(index), name);
        return index == 1 && native_trap_layouts_.contains(aggregate->getType()) ? string_from_c(value) : value;
    }

    llvm::Value* field_address(llvm::Type* type, llvm::Value* aggregate, unsigned index, llvm::StringRef name = {}) {
        const auto custom = field_paths_.find(type);
        if (custom == field_paths_.end()) return builder_.CreateStructGEP(type, aggregate, index, name);
        std::vector<llvm::Value*> indices{builder_.getInt32(0)};
        for (auto field : custom->second.at(index)) indices.push_back(builder_.getInt32(field));
        return builder_.CreateInBoundsGEP(type, aggregate, indices, name);
    }

    llvm::Value* allocate_storage(llvm::Type* type, llvm::Value* manager, uint64_t count = 1) {
        const auto& layout = llvm_mod_->getDataLayout();
        const auto alignment = layout.getABITypeAlign(type);
        const uint64_t size = std::max<uint64_t>(1, layout.getTypeAllocSize(type).getFixedValue() * count);
        return allocate_aligned_bytes(builder_.getInt64(size), manager, alignment);
    }

    llvm::Value* allocate_aligned_bytes(llvm::Value* size, llvm::Value* manager, llvm::Align alignment) {
        const uint64_t mask = alignment.value() > 16 ? alignment.value() - 1 : 0;
        if (mask) size = builder_.CreateAdd(size, builder_.getInt64(mask));
        auto* allocation = builder_.CreateCall(fn_map_.at("keel_arena_alloc"), {manager, size});
        if (!mask) return allocation;
        auto* word = intptr_ty();
        auto* raw = builder_.CreatePtrToInt(allocation, word);
        auto* address = builder_.CreateAnd(builder_.CreateAdd(raw, llvm::ConstantInt::get(word, mask)),
            llvm::ConstantInt::get(word, ~mask));
        return builder_.CreateIntToPtr(address, ptr_ty());
    }

    void branch(const ir::IrExpr& expression, llvm::Value* condition,
                llvm::BasicBlock* yes, llvm::BasicBlock* no) {
        llvm::MDNode* weights = nullptr;
        if (const auto* call = std::get_if<ir::IrCall>(&expression.kind)) {
            if (call->callee == "__keel_likely") weights = llvm::MDBuilder(ctx_).createBranchWeights(2000, 1);
            if (call->callee == "__keel_unlikely") weights = llvm::MDBuilder(ctx_).createBranchWeights(1, 2000);
        }
        builder_.CreateCondBr(condition, yes, no, weights);
    }

    llvm::Type* llvm_type(kir::SemTypeId id) {
        if (id >= tp_.size()) return i64_ty();
        if (auto it = type_cache_.find(id); it != type_cache_.end()) return it->second;

        llvm::Type* t = std::visit(
            [&](const auto& v) -> llvm::Type* {
                using T = std::decay_t<decltype(v)>;
                if constexpr (std::is_same_v<T, kir::PrimType>) {
                    switch (v.kind) {
                        case kir::PrimType::Kind::Void: return void_ty();
                        case kir::PrimType::Kind::Bool: return i1_ty();
                        case kir::PrimType::Kind::I8:
                        case kir::PrimType::Kind::U8: return i8_ty();
                        case kir::PrimType::Kind::I16:
                        case kir::PrimType::Kind::U16: return llvm::Type::getInt16Ty(ctx_);
                        case kir::PrimType::Kind::I32:
                        case kir::PrimType::Kind::U32:
                        case kir::PrimType::Kind::Char: return i32_ty();
                        case kir::PrimType::Kind::I64:
                        case kir::PrimType::Kind::U64: return i64_ty();
                        case kir::PrimType::Kind::ISize:
                        case kir::PrimType::Kind::USize:
                            return intptr_ty();
                        case kir::PrimType::Kind::I128:
                        case kir::PrimType::Kind::U128: return llvm::Type::getInt128Ty(ctx_);
                        case kir::PrimType::Kind::F32: return llvm::Type::getFloatTy(ctx_);
                        case kir::PrimType::Kind::F64: return f64_ty();
                        case kir::PrimType::Kind::String:
                        case kir::PrimType::Kind::Bytes: return german_text_type();
                        case kir::PrimType::Kind::ArenaMgr: return ptr_ty();
                        default: return i64_ty();
                    }
                } else if constexpr (std::is_same_v<T, kir::SliceTypeSem>) {
                    return llvm::StructType::get(ctx_, {ptr_ty(), intptr_ty()});
                } else if constexpr (std::is_same_v<T, kir::FixedArraySem>) {
                    return llvm::ArrayType::get(llvm_type(v.element), v.length);
                } else if constexpr (std::is_same_v<T, kir::HeapRefSem>) {
                    return ptr_ty();
                } else if constexpr (std::is_same_v<T, kir::RawPointerSem>) {
                    return ptr_ty();
                } else if constexpr (std::is_same_v<T, kir::StructTypeSem>) {
                    auto* st = llvm::StructType::create(ctx_, "struct." + v.name);
                    type_cache_[id] = st;
                    define_struct_layout(st, v);
                    return st;
                } else if constexpr (std::is_same_v<T, kir::EnumTypeSem>) {
                    auto* st = llvm::StructType::create(ctx_, "enum." + v.name);
                    type_cache_[id] = st;
                    uint64_t max_payload = v.explicit_repr ? 0 : 32;
                    for (const auto& var : v.variants) {
                        uint64_t v_sz = 0;
                        for (auto pt : var.payload_types) {
                            llvm::Type* lt = llvm_type(pt);
                            if (lt->isSized()) v_sz += enum_payload_slot_size(lt);
                        }
                        max_payload = std::max(max_payload, v_sz);
                    }
                    std::vector<llvm::Type*> fields = {
                        llvm::IntegerType::get(ctx_, v.tag_width), llvm::ArrayType::get(i8_ty(), max_payload)};
                    append_alignment(fields, v.alignment);
                    if (v.alignment) explicit_alignment_[st] = v.alignment;
                    st->setBody(fields);
                    return st;
                } else if constexpr (std::is_same_v<T, kir::ErrorUnionTypeSem>) {
                    auto* st = llvm::StructType::create(ctx_, "errunion." + tp_.mangle(id));
                    type_cache_[id] = st;
                    uint64_t max_payload = 40;
                    const auto& dl = llvm_mod_->getDataLayout();
                    for (const auto member : v.members) {
                        auto* mt = llvm_type(member);
                        if (mt->isSized()) max_payload = std::max(max_payload, dl.getTypeAllocSize(mt).getFixedValue());
                    }
                    st->setBody({i32_ty(), llvm::ArrayType::get(i8_ty(), max_payload)});
                    return st;
                } else if constexpr (std::is_same_v<T, kir::KeyTypeSem> ||
                                     std::is_same_v<T, kir::FnTypeSem>) {
                    if constexpr (std::is_same_v<T, kir::KeyTypeSem>) return i64_ty();
                    else return ptr_ty();
                } else if constexpr (std::is_same_v<T, kir::OptionTypeSem>) {
                    if (tp_.is_heap_ref(v.inner)) return ptr_ty();
                    if (tp_.is_dyn_trait(v.inner)) return llvm_type(v.inner);
                    llvm::Type* inner = (tp_.is_unknown(v.inner) || tp_.is_error(v.inner) || v.inner == tp_.void_type())
                                            ? static_cast<llvm::Type*>(i8_ty())
                                            : llvm_type(v.inner);
                    return llvm::StructType::get(ctx_, {i1_ty(), inner});
                } else if constexpr (std::is_same_v<T, kir::DynTraitSem>) {
                    if (!dyn_trait_ty_) {
                        dyn_trait_ty_ = llvm::StructType::create(ctx_, {ptr_ty(), ptr_ty()}, "keel.dyn_trait");
                    }
                    return dyn_trait_ty_;
                } else if constexpr (std::is_same_v<T, kir::ResultTypeSem>) {
                    llvm::Type* ok = (tp_.is_unknown(v.ok) || tp_.is_error(v.ok) || v.ok == tp_.void_type())
                                         ? static_cast<llvm::Type*>(i8_ty())
                                         : llvm_type(v.ok);
                    llvm::Type* err = (tp_.is_unknown(v.err) || tp_.is_error(v.err) || v.err == tp_.void_type())
                                          ? static_cast<llvm::Type*>(i8_ty())
                                          : llvm_type(v.err);
                    return llvm::StructType::get(ctx_, {i1_ty(), ok, err});
                } else {
                    return i64_ty();
                }
            },
            tp_.get(id).kind);

        type_cache_[id] = t;
        return t;
    }

    void declare_runtime() {
        auto decl = [&](const std::string& name, llvm::Type* ret, std::vector<llvm::Type*> params) {
            auto* ft = llvm::FunctionType::get(ret, params, false);
            auto* fn = llvm::Function::Create(ft, llvm::Function::ExternalLinkage, name, llvm_mod_.get());
            fn_map_[name] = fn;
        };
        decl("keel_rt_set_args", void_ty(), {i32_ty(), ptr_ty()});
        decl("keel_rt_domain_boot", void_ty(), {});
        decl("keel_rt_domain_shutdown", void_ty(), {});
        decl("keel_trap", void_ty(), {ptr_ty()});
        decl("keel_trap_with_kind", void_ty(), {i32_ty(), ptr_ty()});
        fn_map_.at("keel_trap_with_kind")->addFnAttr(llvm::Attribute::Cold);
        fn_map_.at("keel_trap_with_kind")->addFnAttr(llvm::Attribute::NoReturn);
        fn_map_.at("keel_trap")->addFnAttr(llvm::Attribute::Cold);
        fn_map_.at("keel_trap")->addFnAttr(llvm::Attribute::NoReturn);
        decl("keel_println", void_ty(), {ptr_ty()});
        decl("keel_print_str", void_ty(), {ptr_ty()});
        decl("keel_print_i64", void_ty(), {i64_ty()});
        decl("keel_print_f64", void_ty(), {f64_ty()});
        decl("keel_print_bool", void_ty(), {i1_ty()});
        decl("keel_assert_eq", void_ty(), {i64_ty(), i64_ty()});
        decl("keel_arena_create", ptr_ty(), {i64_ty()});
        decl("keel_arena_destroy", void_ty(), {ptr_ty()});
        decl("keel_arena_used", i64_ty(), {ptr_ty()});
        decl("keel_arena_live", i64_ty(), {ptr_ty()});
        decl("keel_arena_alloc", ptr_ty(), {ptr_ty(), i64_ty()});
        decl("keel_mem_push", void_ty(), {ptr_ty()});
        decl("keel_mem_pop", void_ty(), {});
        decl("keel_ctx_push", void_ty(), {i64_ty(), ptr_ty()});
        decl("keel_ctx_pop", void_ty(), {i64_ty()});
        declare_select_abi<llvm::Type*, llvm::Type*>(i64_ty(), void_ty(), ptr_ty(), decl);
        decl("keel_ctx_get", ptr_ty(), {i64_ty()});
    }

    void declare_types() {
        for (auto tid : mod_.enum_types) (void)llvm_type(tid);
        // Shared Generics TypeMetadata + ValueOps witness table ABI: {size, align, type_id, vtable_ptr}
        llvm::StructType* meta_ty = llvm::StructType::get(ctx_, {i64_ty(), i64_ty(), i64_ty(), ptr_ty()});
        // Borrowed / owned dyn Trait fat-pointer ABI: {data_ptr, vtable_ptr}
        if (!dyn_trait_ty_)
            dyn_trait_ty_ = llvm::StructType::create(ctx_, {ptr_ty(), ptr_ty()}, "keel.dyn_trait");
        // Shared module metadata is owned by shard 0. Other shards only need
        // the struct layouts to lower their own functions.
        if (shard_count_ > 1 && shard_index_ != 0) return;
        const auto& dl = llvm_mod_->getDataLayout();
        for (auto tid : mod_.struct_types) {
            llvm::Type* st = llvm_type(tid);
            const auto* sem = std::get_if<kir::StructTypeSem>(&tp_.get(tid).kind);
            if (!sem) continue;
            const auto fingerprint = sem->package_fingerprint.empty()
                ? build::package_fingerprint(sem->defining_pkg.empty() ? mod_.package_name : sem->defining_pkg)
                : sem->package_fingerprint;
            const uint64_t type_id = keel_semantic_type_id_64(fingerprint, tp_.mangle(tid));
            uint64_t sz = st->isSized() ? dl.getTypeAllocSize(st).getFixedValue() : 8;
            uint64_t al = std::max<uint64_t>(sem->alignment, st->isSized() ? dl.getABITypeAlign(st).value() : 8);
            // The i64 TypeId is the identity. Metadata addresses are local to an image.
            auto* init = llvm::ConstantStruct::get(
                meta_ty, {llvm::ConstantInt::get(i64_ty(), sz),
                          llvm::ConstantInt::get(i64_ty(), al),
                          llvm::ConstantInt::get(i64_ty(), type_id),
                          llvm::ConstantPointerNull::get(ptr_ty())});
            new llvm::GlobalVariable(*llvm_mod_, meta_ty, true, llvm::GlobalValue::InternalLinkage,
                                     init, "keel_type_meta_" + sem->name);
        }
    }

    static bool arena_ffi_name(std::string_view name) {
        return name == "keel_arena_create" || name == "keel_arena_destroy" ||
            name == "keel_arena_used" || name == "keel_arena_live" || name == "keel_arena_alloc";
    }

    llvm::Value* manager_handle(const ir::IrExpr& expr) {
        auto* value = emit_expr(expr);
        if (!value || builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        if (expr.type == tp_.arena_mgr_type()) return value;
        if (expr.type == tp_.i64_type()) return builder_.CreateIntToPtr(value, ptr_ty());
        if (tp_.island(expr.type)) return island_manager(extract_field(value, 0));
        const auto& fields = std::get<kir::StructTypeSem>(tp_.get(expr.type).kind).fields;
        const auto handle = std::ranges::find(fields, "handle", &kir::StructFieldSem::name);
        return builder_.CreateIntToPtr(
            extract_field(value, static_cast<unsigned>(handle - fields.begin())), ptr_ty());
    }

    llvm::Value* island_manager(llvm::Value* handle) {
        // Public keel_island_t C layout through chunk_mgr.
        auto* prefix = llvm::StructType::get(ctx_, {i32_ty(), i64_ty(), ptr_ty()});
        return builder_.CreateLoad(ptr_ty(), builder_.CreateStructGEP(prefix, handle, 2), "island.manager");
    }

    llvm::CallInst* island_runtime(llvm::StringRef name, llvm::Type* result,
                                   llvm::ArrayRef<llvm::Value*> args) {
        llvm::SmallVector<llvm::Type*> params;
        for (auto* arg : args) params.push_back(arg->getType());
        const auto callee = llvm_mod_->getOrInsertFunction(name, llvm::FunctionType::get(result, params, false));
        auto* call = builder_.CreateCall(callee, args);
        call->setDoesNotThrow();
        return call;
    }

    llvm::StructType* cleanup_layout() {
        return llvm::StructType::get(ctx_, {ptr_ty(), ptr_ty(), ptr_ty(), i32_ty(), i32_ty()});
    }

    llvm::Value* cleanup_node() {
        return create_entry_alloca(cleanup_layout(), "cleanup.node");
    }

    void disarm_cleanup(const std::string& name) {
        island_runtime("keel_cleanup_disarm", void_ty(), {cleanup_nodes_.at(name)});
    }

    void run_cleanup(const ir::IrCleanupRun& cleanup) {
        auto* node = cleanup_nodes_.at(cleanup.name);
        auto* previous = builder_.CreateLoad(ptr_ty(), builder_.CreateStructGEP(cleanup_layout(), node, 0));
        llvm::Value* reason = builder_.getInt32(cleanup.error ? KEEL_CLEANUP_ERROR : KEEL_CLEANUP_NORMAL);
        if (!cleanup.result.empty()) {
            const auto [slot, type] = *lookup_var(cleanup.result);
            auto* layout = llvm_type(type);
            auto* ok = builder_.CreateLoad(i1_ty(), builder_.CreateStructGEP(layout, slot, 0));
            reason = builder_.CreateSelect(ok, builder_.getInt32(KEEL_CLEANUP_NORMAL),
                                          builder_.getInt32(KEEL_CLEANUP_ERROR));
        }
        if (cleanup.error_only) {
            auto* canceled = island_runtime("keel_task_is_canceled", i1_ty(), {});
            canceled->addRetAttr(llvm::Attribute::ZExt);
            reason = builder_.CreateSelect(canceled, builder_.getInt32(KEEL_CLEANUP_CANCEL), reason);
        }
        island_runtime("keel_cleanup_unwind_to", void_ty(), {previous, reason});
    }

    void push_cleanup(const ir::IrCleanupPush& cleanup) {
        const auto used = ir::analyze_cleanup_captures(*cleanup.body);
        LocalScope locals;
        std::vector<std::string> names;
        for (const auto& name : used.locals) {
            if (const auto* local = lookup_var(name)) {
                locals.emplace(name, *local);
                names.push_back(name);
            }
        }
        std::ranges::sort(names);
        std::vector<std::string> nodes;
        for (const auto& name : used.nodes)
            if (cleanup_nodes_.contains(name)) nodes.push_back(name);
        std::ranges::sort(nodes);

        const auto count = names.size() + nodes.size() + evacuation_destinations_.size();
        auto* environment_type = llvm::ArrayType::get(ptr_ty(), count);
        llvm::Value* environment = llvm::ConstantPointerNull::get(ptr_ty());
        const auto field = [&](llvm::Value* base, size_t index) {
            return builder_.CreateInBoundsGEP(environment_type, base, {builder_.getInt64(0), builder_.getInt64(index)});
        };
        if (count) {
            environment = create_entry_alloca(environment_type, "cleanup.captures");
            size_t index = 0;
            for (const auto& name : names) builder_.CreateStore(locals.at(name).first, field(environment, index++));
            for (const auto& name : nodes) builder_.CreateStore(cleanup_nodes_.at(name), field(environment, index++));
            for (auto* manager : evacuation_destinations_)
                builder_.CreateStore(manager, field(environment, index++));
        }
        auto* thunk = llvm::Function::Create(llvm::FunctionType::get(void_ty(), {ptr_ty(), i32_ty()}, false),
            llvm::GlobalValue::InternalLinkage, cur_llvm_fn_->getName() + ".cleanup", llvm_mod_.get());
        thunk->addFnAttr(llvm::Attribute::NoUnwind);

        {
            llvm::IRBuilderBase::InsertPointGuard insert_point(builder_);
            builder_.SetInsertPoint(llvm::BasicBlock::Create(ctx_, "entry", thunk));
            builder_.SetCurrentDebugLocation({});
            auto* saved_function = std::exchange(cur_llvm_fn_, thunk);
            const auto saved_return_type = std::exchange(cur_fn_ret_, tp_.void_type());
            auto saved_scopes = std::exchange(scopes_, {});
            auto saved_nodes = std::exchange(cleanup_nodes_, {});
            auto saved_context = std::exchange(lexical_context_, {});
            auto saved_evidence = std::exchange(evidence_, {});
            auto saved_loops = std::exchange(loop_stack_, {});
            auto saved_activation = std::exchange(activation_return_, {});
            auto saved_destinations = std::exchange(evacuation_destinations_, {});
            auto* saved_subprogram = std::exchange(cur_di_subprogram_, nullptr);
            push_scope();
            auto* captures = thunk->getArg(0);
            size_t index = 0;
            for (const auto& name : names) {
                const auto type = locals.at(name).second;
                scopes_.back()[name] = {builder_.CreateLoad(ptr_ty(), field(captures, index++)), type};
            }
            for (const auto& name : nodes)
                cleanup_nodes_[name] = builder_.CreateLoad(ptr_ty(), field(captures, index++));
            for (size_t i = 0; i < saved_destinations.size(); ++i)
                evacuation_destinations_.push_back(builder_.CreateLoad(ptr_ty(), field(captures, index++)));
            (void)emit_expr(*cleanup.body);
            if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateRetVoid();

            cur_llvm_fn_ = saved_function;
            cur_fn_ret_ = saved_return_type;
            scopes_ = std::move(saved_scopes);
            cleanup_nodes_ = std::move(saved_nodes);
            lexical_context_ = std::move(saved_context);
            evidence_ = std::move(saved_evidence);
            loop_stack_ = std::move(saved_loops);
            activation_return_ = saved_activation;
            evacuation_destinations_ = std::move(saved_destinations);
            cur_di_subprogram_ = saved_subprogram;
        }

        using Kind = ir::IrCleanupPush::Kind;
        const auto kind = cleanup.kind == Kind::Using ? KEEL_CLEANUP_KIND_USING :
                          cleanup.kind == Kind::Errdefer ? KEEL_CLEANUP_KIND_ERRDEFER : KEEL_CLEANUP_KIND_DEFER;
        auto* node = cleanup_node();
        cleanup_nodes_[cleanup.name] = node;
        island_runtime("keel_cleanup_push", void_ty(), {node, builder_.getInt32(kind), thunk, environment});
    }

    Evidence push_evidence(uint64_t key, llvm::StringRef slot, llvm::Value* payload) {
        auto* frame = create_entry_alloca(llvm::StructType::get(ctx_, {ptr_ty(), ptr_ty()}),
                                          "evidence.frame");
        auto* cleanup = cleanup_node();
        island_runtime(("keel_evidence_" + slot + "_push").str(), void_ty(), {frame, cleanup, payload});
        return {key, slot, frame, cleanup};
    }

    void pop_evidence(const Evidence& evidence) {
        island_runtime(("keel_evidence_" + evidence.slot + "_pop").str(), void_ty(),
                       {evidence.frame, evidence.cleanup});
    }

    void pop_evidence(uint64_t key) {
        const auto item = std::find_if(evidence_.rbegin(), evidence_.rend(),
                                       [key](const Evidence& frame) { return frame.key == key; });
        assert(item != evidence_.rend() && "unbound evidence pop");
        pop_evidence(*item);
    }

    llvm::StructType* trap_info_layout() {
        auto* word = intptr_ty();
        return llvm::StructType::get(ctx_, {i32_ty(), ptr_ty(), llvm::ArrayType::get(word, 8), i32_ty(), i8_ty()});
    }

    llvm::Value* trap_kind(llvm::Value* kind, kir::SemTypeId type) {
        if (tp_.is_int(type)) return builder_.CreateZExtOrTrunc(kind, llvm_type(type));
        constexpr std::string_view names[] = {"RuntimeTrap", "QuotaExceeded", "BoundsOutOfRange",
            "ArithmeticOverflow", "DivByZero", "PoisonedLock", "ReentrantIter", "IslandViolation", "ExplicitPanic"};
        const auto& enumeration = std::get<kir::EnumTypeSem>(tp_.get(type).kind);
        auto* layout = llvm::cast<llvm::StructType>(llvm_type(type));
        auto* tag_type = llvm::cast<llvm::IntegerType>(layout->getElementType(0));
        llvm::Value* tag = llvm::ConstantInt::get(tag_type, 0);
        for (size_t i = 0; i < enumeration.variants.size(); ++i) {
            const auto& name = enumeration.variants[i].name;
            const auto runtime = std::ranges::find(names, name);
            if (runtime != std::end(names)) {
                tag = builder_.CreateSelect(builder_.CreateICmpEQ(kind, builder_.getInt32(runtime - std::begin(names))),
                                            llvm::ConstantInt::get(tag_type, i), tag);
            }
        }
        return builder_.CreateInsertValue(llvm::Constant::getNullValue(layout), tag, 0);
    }

    llvm::Value* materialize_trap_info(llvm::Value* raw, kir::SemTypeId type, bool copy_message) {
        auto* abi = trap_info_layout();
        auto* layout = llvm_type(type);
        const auto& fields = std::get<kir::StructTypeSem>(tp_.get(type).kind).fields;
        const auto load = [&](unsigned index) {
            return builder_.CreateLoad(abi->getElementType(index), builder_.CreateStructGEP(abi, raw, index));
        };
        llvm::Value* result = llvm::Constant::getNullValue(layout);
        for (unsigned i = 0; i < fields.size(); ++i) {
            const auto& field = fields[i];
            llvm::Value* value = nullptr;
            if (field.name == "kind") value = trap_kind(load(0), field.type);
            else if (field.name == "message") {
                value = string_from_c(load(1));
                if (copy_message) {
                    // The runtime reuses its message buffer on the next trap.
                    value = copy_string_segment(string_data(value), string_length(value));
                }
            } else if (field.name == "pcs") value = load(2);
            else if (field.name == "pc_count") value = builder_.CreateZExtOrTrunc(load(3), llvm_type(field.type));
            else if (field.name == "holding_shared_lock") value = builder_.CreateTrunc(load(4), i1_ty());
            if (value) {
                if (const auto path = field_paths_.find(layout); path != field_paths_.end())
                    result = builder_.CreateInsertValue(result, value, path->second[i]);
                else
                    result = builder_.CreateInsertValue(result, value, i);
            }
        }
        return result;
    }

    llvm::Function* trap_decider(const ir::IrWithExpr::PushItem& policy) {
        auto* method = fn_map_.at(policy.decision);
        if (const auto found = trap_deciders_.find(method); found != trap_deciders_.end()) return found->second;
        auto* signature = llvm::FunctionType::get(i32_ty(), {ptr_ty(), ptr_ty(), i1_ty()}, false);
        auto* thunk = llvm::Function::Create(signature, llvm::Function::InternalLinkage,
                                             method->getName() + ".decide", llvm_mod_.get());
        trap_deciders_.emplace(method, thunk);
        thunk->addFnAttr(llvm::Attribute::NoUnwind);
        thunk->addParamAttr(2, llvm::Attribute::ZExt);

        llvm::IRBuilderBase::InsertPointGuard saved(builder_);
        builder_.SetInsertPoint(llvm::BasicBlock::Create(ctx_, "entry", thunk));
        builder_.SetCurrentDebugLocation({});
        auto* saved_function = std::exchange(cur_llvm_fn_, thunk);
        auto* receiver = builder_.CreateLoad(llvm_type(policy.value->type), thunk->getArg(0));
        auto* raw = thunk->getArg(1);
        const auto load_message = [&] {
            return string_from_c(builder_.CreateLoad(ptr_ty(), builder_.CreateStructGEP(trap_info_layout(), raw, 1)));
        };
        llvm::CallInst* action;
        if (policy.trap_info == kir::kInvalidType) {
            action = builder_.CreateCall(method, {receiver, load_message()});
        } else {
            if (!policy.trap_observer.empty())
                builder_.CreateCall(fn_map_.at(policy.trap_observer), {receiver, load_message()});
            auto* info = materialize_trap_info(raw, policy.trap_info, false);
            action = builder_.CreateCall(method, {receiver, info, thunk->getArg(2)});
        }
        auto* tag = builder_.CreateExtractValue(action, 0);
        const auto& variants = std::get<kir::EnumTypeSem>(tp_.get(policy.decision_type).kind).variants;
        llvm::Value* decision = builder_.getInt32(KEEL_TRAP_DECISION_POISON_AND_ABORT);
        for (size_t i = 0; i < variants.size(); ++i) {
            const auto& name = variants[i].name;
            if (name == "IsolateTask" || name == "AbortProcess") {
                decision = builder_.CreateSelect(
                    builder_.CreateICmpEQ(tag, llvm::ConstantInt::get(tag->getType(), i)),
                    builder_.getInt32(name == "IsolateTask" ? KEEL_TRAP_DECISION_ISOLATE_TASK :
                                                           KEEL_TRAP_DECISION_ABORT_PROCESS), decision);
            }
        }
        builder_.CreateRet(decision);
        cur_llvm_fn_ = saved_function;
        return thunk;
    }

    llvm::Value* error_evidence(const ir::IrWithExpr::PushItem& policy, llvm::Value* value) {
        auto* state = create_entry_alloca(value->getType(), "err.state");
        builder_.CreateStore(value, state);
        auto* layout = llvm::StructType::get(ctx_, {ptr_ty(), ptr_ty()});
        auto* manager = create_entry_alloca(layout, "err.manager");
        builder_.CreateStore(trap_decider(policy), builder_.CreateStructGEP(layout, manager, 0));
        builder_.CreateStore(state, builder_.CreateStructGEP(layout, manager, 1));
        return manager;
    }

    void push_legacy_error_evidence(llvm::Function* handler, llvm::Value* context) {
        // The Stage-1 compatibility callback uses the message and ignores the
        // legacy kind string. Keep the policy on cleanup_top while the runtime
        // enters its stack-based isolation boundary.
        auto* signature = llvm::FunctionType::get(i32_ty(), {ptr_ty(), ptr_ty(), i1_ty()}, false);
        auto* decide = llvm::Function::Create(signature, llvm::Function::InternalLinkage,
                                              handler->getName() + ".decide", llvm_mod_.get());
        decide->addFnAttr(llvm::Attribute::NoUnwind);
        decide->addParamAttr(2, llvm::Attribute::ZExt);
        {
            llvm::IRBuilderBase::InsertPointGuard saved(builder_);
            builder_.SetInsertPoint(llvm::BasicBlock::Create(ctx_, "entry", decide));
            builder_.SetCurrentDebugLocation({});
            auto* raw = decide->getArg(1);
            auto* message = builder_.CreateLoad(ptr_ty(), builder_.CreateStructGEP(trap_info_layout(), raw, 1));
            auto* saved_function = std::exchange(cur_llvm_fn_, decide);
            auto* action = builder_.CreateCall(handler, {
                builder_.CreatePtrToInt(decide->getArg(0), i64_ty()),
                string_literal(""), string_from_c(message),
                builder_.CreateZExt(decide->getArg(2), i64_ty())});
            cur_llvm_fn_ = saved_function;
            builder_.CreateRet(builder_.CreateSelect(
                builder_.CreateICmpEQ(action, builder_.getInt64(KEEL_TRAP_ISOLATE_TASK)),
                builder_.getInt32(KEEL_TRAP_DECISION_ISOLATE_TASK),
                builder_.getInt32(KEEL_TRAP_DECISION_POISON_AND_ABORT)));
        }
        auto* layout = llvm::StructType::get(ctx_, {ptr_ty(), ptr_ty()});
        auto* manager = create_entry_alloca(layout, "err.manager");
        builder_.CreateStore(decide, builder_.CreateStructGEP(layout, manager, 0));
        builder_.CreateStore(builder_.CreateIntToPtr(context, ptr_ty()), builder_.CreateStructGEP(layout, manager, 1));
        legacy_error_evidence_.push_back(push_evidence(0, "err", manager));
    }

    llvm::Value* emit_isolate(const ir::IrIsolate& isolate, kir::SemTypeId type) {
        const auto& result = std::get<kir::ResultTypeSem>(tp_.get(type).kind);
        auto* body = fn_map_.at(isolate.target);
        std::vector<llvm::Type*> elements;
        auto* value_type = llvm_type(result.ok);
        const bool has_value = !value_type->isVoidTy();
        if (has_value) elements.push_back(value_type);
        for (const auto& capture : isolate.captures) elements.push_back(llvm_type(capture->type));
        auto* environment_type = llvm::StructType::get(ctx_, elements);
        auto* environment = create_entry_alloca(environment_type, "isolate.frame");
        for (unsigned i = 0; i < isolate.captures.size(); ++i) {
            auto* value = emit_expr(*isolate.captures[i]);
            builder_.CreateStore(value, builder_.CreateStructGEP(environment_type, environment, i + has_value));
        }

        auto* signature = llvm::FunctionType::get(i64_ty(), {ptr_ty()}, false);
        auto* thunk = llvm::Function::Create(signature, llvm::Function::InternalLinkage,
                                             body->getName() + ".entry", llvm_mod_.get());
        thunk->addFnAttr(llvm::Attribute::NoUnwind);
        llvm::IRBuilder<> entry(llvm::BasicBlock::Create(ctx_, "entry", thunk));
        auto* data = thunk->getArg(0);
        std::vector<llvm::Value*> args;
        for (unsigned i = has_value; i < elements.size(); ++i)
            args.push_back(entry.CreateLoad(elements[i], entry.CreateStructGEP(environment_type, data, i)));
        auto* value = entry.CreateCall(body, args);
        if (has_value) entry.CreateStore(value, entry.CreateStructGEP(environment_type, data, 0));
        entry.CreateRet(entry.getInt64(0));

        auto* raw = create_entry_alloca(trap_info_layout(), "isolate.trap");
        auto* null = llvm::ConstantPointerNull::get(ptr_ty());
        auto* call = island_runtime("keel_rt_isolate_call", i1_ty(), {thunk, environment, null, null, null, raw});
        call->addRetAttr(llvm::Attribute::ZExt);
        auto* ok = llvm::BasicBlock::Create(ctx_, "isolate.ok", cur_llvm_fn_);
        auto* fail = llvm::BasicBlock::Create(ctx_, "isolate.trapped", cur_llvm_fn_);
        auto* join = llvm::BasicBlock::Create(ctx_, "isolate.end", cur_llvm_fn_);
        builder_.CreateCondBr(call, ok, fail);

        builder_.SetInsertPoint(ok);
        auto* layout = llvm_type(type);
        auto* empty = llvm::Constant::getNullValue(layout);
        llvm::Value* success = builder_.CreateInsertValue(empty, builder_.getTrue(), 0);
        if (has_value) {
            auto* output = builder_.CreateLoad(value_type, builder_.CreateStructGEP(environment_type, environment, 0));
            success = builder_.CreateInsertValue(success, output, 1);
        }
        builder_.CreateBr(join);

        builder_.SetInsertPoint(fail);
        auto* info = materialize_trap_info(raw, result.err, true);
        auto* error = builder_.CreateInsertValue(empty, info, 2);
        builder_.CreateBr(join);

        builder_.SetInsertPoint(join);
        auto* result_value = builder_.CreatePHI(layout, 2);
        result_value->addIncoming(success, ok);
        result_value->addIncoming(error, fail);
        return result_value;
    }

    llvm::Value* push_island_unpin(llvm::Value* handle, llvm::Value* fiber) {
        auto* layout = llvm::StructType::get(ctx_, {ptr_ty(), i64_ty()});
        auto* payload = create_entry_alloca(layout, "island.unpin");
        builder_.CreateStore(handle, builder_.CreateStructGEP(layout, payload, 0));
        builder_.CreateStore(fiber, builder_.CreateStructGEP(layout, payload, 1));
        if (!island_unpin_) {
            auto* signature = llvm::FunctionType::get(void_ty(), {ptr_ty(), i32_ty()}, false);
            island_unpin_ = llvm::Function::Create(signature, llvm::Function::InternalLinkage,
                                                  "keel.island.unpin", llvm_mod_.get());
            island_unpin_->addFnAttr(llvm::Attribute::NoUnwind);
            llvm::IRBuilder<> entry(llvm::BasicBlock::Create(ctx_, "entry", island_unpin_));
            auto* data = island_unpin_->getArg(0);
            auto* unpin_handle = entry.CreateLoad(ptr_ty(), entry.CreateStructGEP(layout, data, 0));
            auto* unpin_fiber = entry.CreateLoad(i64_ty(), entry.CreateStructGEP(layout, data, 1));
            const auto unpin = llvm_mod_->getOrInsertFunction("keel_island_unpin_mut", void_ty(), ptr_ty(), i64_ty());
            entry.CreateCall(unpin, {unpin_handle, unpin_fiber})->setDoesNotThrow();
            entry.CreateRetVoid();
        }
        auto* node = cleanup_node();
        island_runtime("keel_cleanup_push", void_ty(),
                       {node, builder_.getInt32(KEEL_CLEANUP_KIND_ISLAND_UNPIN), island_unpin_, payload});
        return node;
    }

    static std::string runtime_symbol(const std::string& target) {
        if (target == "println" || target == "print_str" || target == "print_i64" ||
            target == "print_f64" || target == "print_bool" || target == "assert_eq" ||
            target == "arena_create" || target == "arena_destroy" ||
            target == "arena_used" || target == "arena_live") return "keel_" + target;
        return target;
    }

    llvm::Value* emit_wasm_math(llvm::Function* callee, llvm::ArrayRef<llvm::Value*> args) {
        if (!callee->isDeclaration() || !llvm_mod_->getTargetTriple().isWasm() ||
            !wasm_math_intrinsics_.contains(callee)) return nullptr;
        auto* type = callee->getReturnType();
        if (!type->isFloatTy() && !type->isDoubleTy()) return nullptr;
        if (args.size() != callee->arg_size() ||
            !std::ranges::all_of(callee->getFunctionType()->params(), [type](auto* param) {
                return param == type;
            })) return nullptr;

        auto name = callee->getName();
        if (type->isFloatTy() && !name.consume_back("f")) return nullptr;
        if (args.size() == 1) {
            const auto id = llvm::StringSwitch<llvm::Intrinsic::ID>(name)
                .Case("sqrt", llvm::Intrinsic::sqrt)
                .Case("fabs", llvm::Intrinsic::fabs)
                .Case("floor", llvm::Intrinsic::floor)
                .Case("ceil", llvm::Intrinsic::ceil)
                .Case("trunc", llvm::Intrinsic::trunc)
                .Case("roundeven", llvm::Intrinsic::roundeven)
                .Case("rint", llvm::Intrinsic::roundeven)
                .Case("nearbyint", llvm::Intrinsic::roundeven)
                .Default(llvm::Intrinsic::not_intrinsic);
            if (id != llvm::Intrinsic::not_intrinsic)
                return builder_.CreateIntrinsic(id, {type}, args);
            if (name == "round") {
                // C round ties away from zero. WASM nearest ties to even.
                auto* magnitude = builder_.CreateIntrinsic(llvm::Intrinsic::fabs, {type}, args);
                auto* integer = builder_.CreateIntrinsic(llvm::Intrinsic::floor, {type}, {magnitude});
                auto* fraction = builder_.CreateFSub(magnitude, integer);
                auto* increment = builder_.CreateFCmpOGE(fraction, llvm::ConstantFP::get(type, 0.5));
                auto* rounded = builder_.CreateFAdd(integer, builder_.CreateUIToFP(increment, type));
                return builder_.CreateIntrinsic(llvm::Intrinsic::copysign, {type}, {rounded, args[0]});
            }
        }
        if (args.size() != 2) return nullptr;
        if (name == "copysign") return builder_.CreateIntrinsic(llvm::Intrinsic::copysign, {type}, args);
        if (name == "fmin" || name == "fmax" || name == "fminimum" || name == "fmaximum") {
            const auto id = name.starts_with("fmin") ? llvm::Intrinsic::minimum : llvm::Intrinsic::maximum;
            auto* result = builder_.CreateIntrinsic(id, {type}, args);
            // C fmin/fmax return the numeric argument if exactly one is NaN.
            if (name == "fmin" || name == "fmax") {
                result = builder_.CreateSelect(builder_.CreateFCmpUNO(args[0], args[0]), args[1], result);
                result = builder_.CreateSelect(builder_.CreateFCmpUNO(args[1], args[1]), args[0], result);
            }
            return result;
        }
        return nullptr;
    }

    llvm::Value* option_present(llvm::Value* value) {
        if (value->getType() == dyn_trait_ty_)
            return builder_.CreateIsNotNull(builder_.CreateExtractValue(value, 1));
        return value->getType()->isPointerTy() ? builder_.CreateIsNotNull(value)
                                               : builder_.CreateExtractValue(value, 0);
    }

    llvm::Value* option_payload(llvm::Value* value) {
        return value->getType()->isPointerTy() || value->getType() == dyn_trait_ty_
            ? value : builder_.CreateExtractValue(value, 1);
    }

#include "llvm_exports.inc"

    llvm::Function* foreign_abi_adapter(const ir::IrFunction& fn, llvm::FunctionType* kir_type) {
        if (!fn.is_extern || fn.from_metadata) return nullptr;
        const bool wasm = llvm_mod_->getTargetTriple().isWasm();
        const bool text_result = german_text(fn.ret_type);
        const bool text_param = std::ranges::any_of(fn.params, [&](const auto& param) {
            return german_text(param.type) && !param.borrowed;
        });
        const bool path_view = fn.name == "keel_osfs_read_at" && fn.params.size() == 6 &&
            std::holds_alternative<kir::StructTypeSem>(tp_.get(fn.params[1].type).kind);
        if (!wasm && !text_result && !text_param && !path_view) return nullptr;
        auto* word = intptr_ty();
        auto* ptr = ptr_ty();
        llvm::FunctionType* c_type = nullptr;
        llvm::StringRef symbol = fn.name;
        if (fn.name == "malloc") c_type = llvm::FunctionType::get(ptr, {word}, false);
        else if (fn.name == "calloc") c_type = llvm::FunctionType::get(ptr, {word, word}, false);
        else if (fn.name == "realloc") c_type = llvm::FunctionType::get(ptr, {ptr, word}, false);
        else if (fn.name == "free") c_type = llvm::FunctionType::get(void_ty(), {ptr}, false);
        else if (fn.name == "memcpy" || fn.name == "memmove")
            c_type = llvm::FunctionType::get(ptr, {ptr, ptr, word}, false);
        else if (fn.name == "memset") c_type = llvm::FunctionType::get(ptr, {ptr, i32_ty(), word}, false);
        else if (fn.name == "memcmp") c_type = llvm::FunctionType::get(i32_ty(), {ptr, ptr, word}, false);
        else if (fn.name == "strlen") c_type = llvm::FunctionType::get(word, {ptr}, false);
        else if (wasm && word->isIntegerTy(32)) {
            if (fn.name == "keel_cleanup_top") c_type = llvm::FunctionType::get(ptr, {}, false);
            else if (fn.name == "keel_cleanup_disarm") c_type = llvm::FunctionType::get(void_ty(), {ptr}, false);
            else if (fn.name == "keel_cleanup_unwind_to")
                c_type = llvm::FunctionType::get(void_ty(), {ptr, i32_ty()}, false);
            else if (fn.name == "keel_cleanup_push" && kir_type->getNumParams() == 4 &&
                     kir_type->getParamType(0)->isIntegerTy()) {
                symbol = "keel_wasm_cleanup_push_legacy";
                c_type = llvm::FunctionType::get(void_ty(), {ptr, i32_ty(), ptr, i64_ty()}, false);
            }
        }
        if (!c_type && (text_param || text_result || path_view)) {
            std::vector<llvm::Type*> params(kir_type->params().begin(), kir_type->params().end());
            for (auto*& param : params)
                if (param == german_text_type()) param = ptr;
            if (path_view) params[1] = llvm::StructType::get(ctx_, {ptr, word});
            c_type = llvm::FunctionType::get(text_result ? ptr : kir_type->getReturnType(), params, false);
        }
        if (!c_type || c_type->getNumParams() != kir_type->getNumParams()) return nullptr;

        const auto convertible = [&](llvm::Type* src, llvm::Type* dst) {
            return src == dst || ((src->isIntegerTy() || src->isPointerTy()) &&
                                  (dst->isIntegerTy() || dst->isPointerTy())) ||
                                  (src == german_text_type() && dst->isPointerTy()) ||
                                  (src->isPointerTy() && dst == german_text_type());
        };
        if (!convertible(c_type->getReturnType(), kir_type->getReturnType())) return nullptr;
        for (unsigned i = 0; i < c_type->getNumParams(); ++i) {
            if (path_view && i == 1) continue;
            if (!convertible(kir_type->getParamType(i), c_type->getParamType(i))) return nullptr;
        }

        auto callee = llvm_mod_->getOrInsertFunction(symbol, c_type);
        if (fn.name == "keel_str_byte_len" && c_type->getNumParams() == 1 &&
            c_type->getParamType(0)->isPointerTy() && c_type->getReturnType()->isIntegerTy(64)) {
            // The raw foreign symbol scans a C string. Keel callers with a
            // String obtain the length directly from the value's metadata.
            if (auto* length = llvm::dyn_cast<llvm::Function>(callee.getCallee())) {
                length->setMemoryEffects(llvm::MemoryEffects::argMemOnly(llvm::ModRefInfo::Ref));
                length->addFnAttr(llvm::Attribute::NoUnwind);
                length->addFnAttr(llvm::Attribute::WillReturn);
            }
        }
        if (kir_type == c_type) return llvm::cast<llvm::Function>(callee.getCallee());
        auto* adapter = llvm::Function::Create(kir_type, llvm::GlobalValue::InternalLinkage,
                                               "keel.foreign.abi." + fn.name, llvm_mod_.get());
        adapter->addFnAttr(llvm::Attribute::NoUnwind);
        llvm::IRBuilderBase::InsertPointGuard saved(builder_);
        builder_.SetInsertPoint(llvm::BasicBlock::Create(ctx_, "entry", adapter));
        auto* saved_function = std::exchange(cur_llvm_fn_, adapter);
        const auto cast = [&](llvm::Value* value, llvm::Type* type, bool signed_integer = false) {
            if (value->getType() == type) return value;
            if (value->getType() == german_text_type()) return string_to_c(value);
            if (type == german_text_type()) return string_from_c(value);
            if (type->isPointerTy()) return builder_.CreateIntToPtr(value, type);
            if (value->getType()->isPointerTy()) return builder_.CreatePtrToInt(value, type);
            return builder_.CreateIntCast(value, type, signed_integer);
        };
        if (fn.name == "keel_str_address" && text_param) {
            builder_.CreateRet(builder_.CreatePtrToInt(string_address(adapter->getArg(0)), i64_ty()));
        } else if (fn.name == "keel_str_byte_len" && text_param) {
            builder_.CreateRet(string_length(adapter->getArg(0)));
        } else if (fn.name == "keel_str_byte_at" && text_param) {
            auto* text = adapter->getArg(0);
            auto* index = adapter->getArg(1);
            builder_.CreateRet(island_runtime("keel_str_byte_at_known", i64_ty(),
                                              {string_data(text), string_length(text), index}));
        } else if (fn.name == "keel_str_slice_cstr" && text_param) {
            builder_.CreateRet(string_result("keel_str_value_slice_bytes",
                {string_slot(adapter->getArg(0)), adapter->getArg(1), adapter->getArg(2)}));
        } else if (fn.name == "keel_str_eq_cstr" && text_param) {
            builder_.CreateRet(builder_.CreateZExt(equal_strings(adapter->getArg(0), adapter->getArg(1)), i64_ty()));
        } else if (fn.name == "keel_bytes_to_str" && text_result &&
                   kir_type->getNumParams() == 1 && kir_type->getParamType(0) == i64_ty()) {
            // Construct the String directly, avoiding an owning C string temporary.
            builder_.CreateRet(string_result("keel_bytes_to_text_value", {adapter->getArg(0)}));
        } else {
            llvm::SmallVector<llvm::Value*> args, scratch;
            for (auto& arg : adapter->args()) {
                auto* param = c_type->getParamType(arg.getArgNo());
                if (path_view && arg.getArgNo() == 1) {
                    // keel_path_view_t borrows a byte span for the duration of
                    // the read. FsPathView's Keel field is a full String.
                    args.push_back(slice_pair(param, string_data(extract_field(&arg, 0)), extract_field(&arg, 1)));
                } else if (text_result && arg.getType() == german_text_type()) {
                    llvm::Value* buffer = nullptr;
                    args.push_back(string_to_c(&arg, &buffer));
                    if (buffer) scratch.push_back(buffer);
                } else {
                    args.push_back(cast(&arg, param));
                }
            }
            auto* result = builder_.CreateCall(callee, args);
            if (kir_type->getReturnType()->isVoidTy()) builder_.CreateRetVoid();
            else if (text_result) builder_.CreateRet(import_string_result(result, scratch));
            else builder_.CreateRet(cast(result, kir_type->getReturnType(), fn.name == "memcmp"));
        }
        cur_llvm_fn_ = saved_function;
        return adapter;
    }

    bool can_compact_result_return(kir::SemTypeId type) const {
        const auto& triple = llvm_mod_->getTargetTriple();
        if (!release_opt_ || shard_count_ > 1 ||
            (triple.getArch() != llvm::Triple::aarch64 &&
             (triple.getArch() != llvm::Triple::x86_64 || triple.isOSWindows()))) return false;
        const auto* result = std::get_if<kir::ResultTypeSem>(&tp_.get(type).kind);
        if (!result || !tp_.is_int_type(result->ok)) return false;
        const auto* enumeration = std::get_if<kir::EnumTypeSem>(&tp_.get(result->err).kind);
        return enumeration && enumeration->tag_width <= 32 &&
            std::ranges::all_of(enumeration->variants, [](const auto& variant) {
                return variant.payload_types.empty();
            });
    }

    // Keep the value layout and callable ABI for address-taken functions.
    // A direct-only function can return its integer value and the two tags
    // in two registers, omitting the fieldless enum's reserved payload bytes.
    void compact_result_return(llvm::Function& fn) {
        auto* result = llvm::cast<llvm::StructType>(fn.getReturnType());
        auto* ok_type = result->getElementType(1);
        if (!ok_type->isIntegerTy() || ok_type->getIntegerBitWidth() > 64 || fn.use_empty()) return;

        llvm::SmallVector<llvm::CallInst*, 8> calls;
        for (const auto& use : fn.uses()) {
            auto* call = llvm::dyn_cast<llvm::CallInst>(use.getUser());
            if (!call || !call->isCallee(&use) || call->isMustTailCall() || call->hasOperandBundles()) return;
            calls.push_back(call);
        }
        for (const auto& block : fn) {
            if (block.getTerminatingMustTailCall()) return;
        }

        auto* error_type = llvm::cast<llvm::StructType>(result->getElementType(2));
        auto* packed = llvm::StructType::get(ctx_, {ok_type, i64_ty()});
        auto* signature = llvm::FunctionType::get(packed, fn.getFunctionType()->params(), false);
        auto* compact = llvm::Function::Create(signature, fn.getLinkage(), "", *llvm_mod_);
        compact->copyAttributesFrom(&fn);
        compact->copyMetadata(&fn, 0);
        compact->takeName(&fn);
        for (auto& arg : fn.args()) {
            auto* replacement = compact->getArg(arg.getArgNo());
            replacement->takeName(&arg);
            arg.replaceAllUsesWith(replacement);
        }
        compact->splice(compact->end(), &fn);

        for (auto& block : *compact) {
            auto* ret = llvm::dyn_cast<llvm::ReturnInst>(block.getTerminator());
            if (!ret) continue;
            llvm::IRBuilder<> build(ret);
            auto* value = ret->getReturnValue();
            auto* ok = build.CreateExtractValue(value, 1);
            auto* status = build.CreateZExt(build.CreateExtractValue(value, 0), i64_ty());
            auto* error = build.CreateZExt(build.CreateExtractValue(value, {2, 0}), i64_ty());
            auto* tags = build.CreateOr(status, build.CreateShl(error, 1));
            auto* encoded = build.CreateInsertValue(llvm::PoisonValue::get(packed), ok, 0);
            build.CreateRet(build.CreateInsertValue(encoded, tags, 1));
            ret->eraseFromParent();
        }
        for (auto* call : calls) {
            llvm::IRBuilder<> build(call);
            llvm::SmallVector<llvm::Value*, 8> args(call->args());
            auto* encoded = build.CreateCall(compact, args);
            encoded->setAttributes(call->getAttributes());
            encoded->setCallingConv(call->getCallingConv());
            auto* ok = build.CreateExtractValue(encoded, 0);
            auto* tags = build.CreateExtractValue(encoded, 1);
            auto* status = build.CreateTrunc(tags, i1_ty());
            auto* error = build.CreateTrunc(build.CreateLShr(tags, 1), error_type->getElementType(0));
            auto* value = build.CreateInsertValue(llvm::Constant::getNullValue(result), status, 0);
            value = build.CreateInsertValue(value, ok, 1);
            value = build.CreateInsertValue(value, error, {2, 0});
            call->replaceAllUsesWith(value);
            call->eraseFromParent();
        }
        fn.eraseFromParent();
    }

    void declare_functions() {
        for (const auto& fn : mod_.functions) {
            std::vector<llvm::Type*> params;
            std::vector<kir::SemTypeId> borrowed(fn.params.size(), kir::kInvalidType);
            for (size_t i = 0; i < fn.params.size(); ++i) {
                const auto& p = fn.params[i];
                if (p.borrowed || (i == 0 && fn.borrow_mut_self)) {
                    borrowed[i] = p.type;
                    params.push_back(ptr_ty());
                } else {
                    params.push_back(llvm_type(p.type));
                }
            }
            if (fn.is_extern && arena_ffi_name(fn.name)) continue;
            if (fn.is_extern && !fn.from_metadata && fn.name.starts_with("keel_abi_select_") &&
                fn_map_.contains(fn.name)) continue;
            auto* ft = llvm::FunctionType::get(llvm_type(fn.ret_type), params, false);
            if (auto* adapter = foreign_abi_adapter(fn, ft)) {
                fn_map_[fn.name] = adapter;
                continue;
            }
            std::string sym_name = fn.is_extern && !fn.from_metadata ? fn.name : "keel_fn_" + fn.name;
            // Single-module builds can keep every non-exported Keel function
            // internal, enabling LLD dead stripping and stronger local
            // optimization. Sharded Debug builds still need cross-CGU symbols.
            // The runtime dispatch and Stage-1 analyzer entries are resolved
            // from C, so they must stay externally visible.
            const bool host_entry = !shared_library_ && (fn.name == "main" || fn.name == "keel_vthread_entry" ||
                fn.name == "stage1_analyze_snapshot" || fn.name == "stage1_analyzer_available" ||
                fn.name == "stage1_format_source" || fn.name == "stage1_format_available");
            const bool shared_runtime_entry = shared_library_ && fn.name == "keel_vthread_entry";
            const bool external = function_is_external(fn);
            const bool chunk_export = wasm_chunk() && wasm_chunk()->exports.contains(fn.name);
            const bool native_export = native_dylib_symbols_ && native_dylib_symbols_->contains(fn.name);
            // A native package archive also exposes hidden definitions to the
            // other archives in the same merged image.
            const bool native_package = native_dylib_symbols_ && shared_library_;
            const bool internal = internalize_ && !external && !chunk_export && !native_package &&
                ((shared_library_ && shard_count_ <= 1 && !shared_runtime_entry) ||
                 (!shared_library_ && fn.export_symbol.empty() && shard_count_ <= 1 && !host_entry));
            const bool has_borrowed_params = std::ranges::any_of(borrowed, [](auto type) {
                return type != kir::kInvalidType;
            });
            const auto string_type = tp_.string_type();
            const auto i64_type = tp_.i64_type();
            const bool host_text = host_entry && !has_borrowed_params && fn.ret_type == string_type &&
                ((fn.name == "stage1_analyze_snapshot" && fn.params.size() == 3 &&
                  fn.params[0].type == string_type && fn.params[1].type == i64_type && fn.params[2].type == i64_type) ||
                 (fn.name == "stage1_format_source" && fn.params.size() == 2 &&
                  fn.params[0].type == string_type && fn.params[1].type == string_type));
            auto* lfn = llvm::Function::Create(ft,
                                               internal ? llvm::GlobalValue::InternalLinkage
                                                        : llvm::GlobalValue::ExternalLinkage,
                                               host_text ? sym_name + ".value" : sym_name, llvm_mod_.get());
            lfn->addFnAttr(llvm::Attribute::NoUnwind);
            for (size_t i = 0; i < fn.params.size(); ++i) {
                if (tp_.is_heap_ref(fn.params[i].type))
                    lfn->addParamAttr(static_cast<unsigned>(i), llvm::Attribute::NonNull);
            }
            const bool hide_definition = !internal && !chunk_export && !native_export && (shared_library_
                ? !external
                : shard_count_ > 1 && fn.export_symbol.empty() && (!external || fn.from_metadata));
            if (hide_definition) {
                // Shared libraries publish only their @export C wrappers.
                // Keel-internal definitions also stay hidden between CGUs.
                lfn->setVisibility(llvm::GlobalValue::HiddenVisibility);
            }
            if (native_package && native_export && !external && llvm_mod_->getTargetTriple().isOSWindows())
                lfn->setDLLStorageClass(llvm::GlobalValue::DLLExportStorageClass);
            if (has_borrowed_params)
                borrowed_functions_.emplace(lfn, std::move(borrowed));
            function_annotations(*lfn, fn);
            if (fn.wasm_math_intrinsic) wasm_math_intrinsics_.insert(lfn);
            if (contracts_) {
                if (const auto effect = contracts_->may_suspend.find(fn.name); effect != contracts_->may_suspend.end()) {
                    if (effect->second) lfn->addFnAttr(kMaySuspend, fn.name);
                    else lfn->addFnAttr(kNoSuspend);
                }
            }
            fn_map_[fn.name] = lfn;
            if (!external && !host_entry && !shared_runtime_entry && fn.export_symbol.empty() &&
                can_compact_result_return(fn.ret_type)) compact_result_candidates_.push_back(lfn);
            if (!fn.export_symbol.empty() && !external) emit_c_export(fn, lfn);
            if (host_text && !external) emit_stage1_host_text_entry(fn, lfn, sym_name);
        }
    }


    std::vector<llvm::Function*> bind_numeric_task_dispatch() {
        std::vector<llvm::Function*> adapters;
        if (llvm_mod_->getTargetTriple().isWasm() || (shared_library_ && native_dylib_symbols_))
            return adapters;
        const auto dispatcher = fn_map_.find("keel_vthread_entry");
        if (dispatcher == fn_map_.end() ||
            dispatcher->second->getFunctionType() != llvm::FunctionType::get(void_ty(), {i64_ty(), i64_ty()}, false))
            return adapters;

        const auto submission_type = llvm::FunctionType::get(i64_ty(), {i64_ty(), i64_ty(), i64_ty()}, false);
        for (auto& [symbol, function] : fn_map_) {
            if (!is_numeric_task_submission(symbol) || function->getName() != symbol ||
                function->getFunctionType() != submission_type) continue;
            const auto submit = llvm_mod_->getOrInsertFunction(symbol + "_with",
                llvm::FunctionType::get(i64_ty(), {i64_ty(), i64_ty(), i64_ty(), ptr_ty()}, false));
            auto* adapter = llvm::Function::Create(submission_type, llvm::GlobalValue::InternalLinkage,
                                                   symbol + ".module", llvm_mod_.get());
            llvm::IRBuilder<> build(llvm::BasicBlock::Create(ctx_, "entry", adapter));
            build.CreateRet(build.CreateCall(submit,
                {adapter->getArg(0), adapter->getArg(1), adapter->getArg(2), dispatcher->second}));
            function = adapter;
            adapters.push_back(adapter);
        }
        return adapters;
    }

    void emit_vtables() {
        const bool sharded = shard_count_ > 1;
        for (const auto& vt : mod_.vtables) {
            if (sharded && shard_index_ != 0) {
                auto* arr_ty = llvm::ArrayType::get(ptr_ty(), vt.method_fns.size());
                auto* gv = new llvm::GlobalVariable(
                    *llvm_mod_, arr_ty, true, llvm::GlobalValue::ExternalLinkage, nullptr, vt.global_name);
                gv->setVisibility(llvm::GlobalValue::HiddenVisibility);
                vtable_map_[vt.trait_name + "::" + vt.concrete_struct] = gv;
                continue;
            }
            std::vector<llvm::Constant*> entries;
            for (const auto& fn_name : vt.method_fns) {
                auto it = fn_map_.find(fn_name);
                if (it == fn_map_.end()) {
                    entries.push_back(llvm::ConstantPointerNull::get(ptr_ty()));
                    continue;
                }
                llvm::Function* target = it->second;
                llvm::FunctionType* tft = target->getFunctionType();
                // Build thunk: (ptr %raw_self, <rest_args...>) -> ret_ty
                std::vector<llvm::Type*> thunk_params;
                thunk_params.push_back(ptr_ty());
                for (unsigned i = 1; i < tft->getNumParams(); ++i) {
                    thunk_params.push_back(tft->getParamType(i));
                }
                auto* thunk_ft = llvm::FunctionType::get(tft->getReturnType(), thunk_params, false);
                auto* thunk = llvm::Function::Create(
                    thunk_ft, llvm::Function::InternalLinkage,
                    "keel_vthunk_" + vt.trait_name + "_" + fn_name, llvm_mod_.get());
                auto* bb = llvm::BasicBlock::Create(ctx_, "entry", thunk);
                llvm::IRBuilder<> tb(bb);
                std::vector<llvm::Value*> call_args;
                llvm::Value* raw_self = thunk->getArg(0);
                if (tft->getNumParams() > 0) {
                    llvm::Type* self_ty = tft->getParamType(0);
                    if (self_ty->isPointerTy()) {
                        call_args.push_back(raw_self);
                    } else {
                        call_args.push_back(tb.CreateLoad(self_ty, raw_self, "self_val"));
                    }
                }
                for (unsigned i = 1; i < tft->getNumParams(); ++i) {
                    call_args.push_back(thunk->getArg(i));
                }
                llvm::CallInst* ci = tb.CreateCall(target, call_args);
                if (tft->getReturnType()->isVoidTy()) tb.CreateRetVoid();
                else tb.CreateRet(ci);
                entries.push_back(thunk);
            }
            auto* arr_ty = llvm::ArrayType::get(ptr_ty(), entries.size());
            auto* init = llvm::ConstantArray::get(arr_ty, entries);
            const auto linkage = sharded ? llvm::GlobalValue::ExternalLinkage
                                         : llvm::GlobalValue::InternalLinkage;
            auto* gv = new llvm::GlobalVariable(
                *llvm_mod_, arr_ty, true, linkage, init, vt.global_name);
            if (sharded) gv->setVisibility(llvm::GlobalValue::HiddenVisibility);
            vtable_map_[vt.trait_name + "::" + vt.concrete_struct] = gv;
            std::vector<llvm::Function*> thunks;
            for (auto* c : entries) thunks.push_back(llvm::dyn_cast<llvm::Function>(c));
            vtable_thunks_[vt.trait_name + "::" + vt.concrete_struct] = std::move(thunks);
        }
    }

    void emit_c_main_wrapper(kir::SemTypeId main_ret) {
        auto* ft = llvm::FunctionType::get(i32_ty(), {i32_ty(), ptr_ty()}, false);
        auto* main_fn = llvm::Function::Create(ft, llvm::Function::ExternalLinkage, "main", llvm_mod_.get());
        auto* entry = llvm::BasicBlock::Create(ctx_, "entry", main_fn);
        builder_.SetInsertPoint(entry);
        auto* keel_main = fn_map_["main"];
        if (line_tables_) {
            // LLVM can inline the Keel entry into the C trampoline.
            const auto* source = keel_main->getSubprogram();
            auto* file = source ? source->getFile() : di_main_file_;
            unsigned line = source ? source->getLine() : 1;
            auto* type = dib_->createSubroutineType(dib_->getOrCreateTypeArray({}));
            auto* scope = dib_->createFunction(
                di_cu_, "main", "main", file, line, type, line, llvm::DINode::FlagArtificial,
                llvm::DISubprogram::SPFlagDefinition | llvm::DISubprogram::SPFlagOptimized);
            main_fn->setSubprogram(scope);
            builder_.SetCurrentDebugLocation(llvm::DILocation::get(ctx_, line, 1, scope));
        }
        builder_.CreateCall(fn_map_["keel_rt_set_args"], {main_fn->getArg(0), main_fn->getArg(1)});
        builder_.CreateCall(fn_map_["keel_rt_domain_boot"], {});
        if (const auto dispatch = fn_map_.find("keel_vthread_entry"); dispatch != fn_map_.end()) {
            const auto setter = llvm_mod_->getOrInsertFunction("keel_vthread_set_dispatch",
                llvm::FunctionType::get(void_ty(), {ptr_ty()}, false));
            builder_.CreateCall(setter, {dispatch->second});
        }
        if (main_ret == tp_.i64_type()) {
            llvm::Value* r = builder_.CreateCall(keel_main, {});
            builder_.CreateCall(fn_map_["keel_rt_domain_shutdown"], {});
            builder_.CreateRet(builder_.CreateTrunc(r, i32_ty()));
        } else {
            builder_.CreateCall(keel_main, {});
            builder_.CreateCall(fn_map_["keel_rt_domain_shutdown"], {});
            builder_.CreateRet(llvm::ConstantInt::get(i32_ty(), 0));
        }
        if (line_tables_) clear_debug_location();
    }

    void emit_return(llvm::Value* value) {
        if (activation_return_) {
            if (value) builder_.CreateStore(value, activation_return_->value);
            builder_.CreateBr(activation_return_->exit);
        } else if (value) {
            builder_.CreateRet(value);
        } else {
            builder_.CreateRetVoid();
        }
    }

    void emit_function_error(llvm::Value* error, kir::SemTypeId type) {
        const auto target = std::get<kir::ResultTypeSem>(tp_.get(cur_fn_ret_).kind).err;
        auto* widened = coerce_value(error, type, target);
        auto* layout = llvm_type(cur_fn_ret_);
        auto* result = llvm::Constant::getNullValue(layout);
        emit_return(builder_.CreateInsertValue(result, widened, 2));
    }

    void emit_function(const ir::IrFunction& fn) {
        current_package_ = fn.package_name;
        last_uses_ = ir::analyze_last_uses(fn);
        borrowed_array_slots_.clear();
        cleanup_nodes_.clear();
        cur_llvm_fn_ = fn_map_[fn.name];
        cur_fn_ret_ = fn.ret_type;
        cur_di_subprogram_ = debug_subprogram(fn);
        cur_di_locations_ = nullptr;
        di_location_cursor_ = 0;
        if (locations_) {
            if (const auto found = locations_->functions.find(fn.name);
                found != locations_->functions.end()) {
                cur_di_locations_ = &found->second;
            }
        }
        auto* entry = llvm::BasicBlock::Create(ctx_, "entry", cur_llvm_fn_);
        builder_.SetInsertPoint(entry);
        if (cur_di_subprogram_) {
            cur_llvm_fn_->setSubprogram(cur_di_subprogram_);
            builder_.SetCurrentDebugLocation(llvm::DILocation::get(
                ctx_, cur_di_subprogram_->getLine(), 1, cur_di_subprogram_));
        }

        push_scope();
        size_t idx = 0;
        for (auto& arg : cur_llvm_fn_->args()) {
            const auto& p = fn.params[idx++];
            arg.setName(p.name);
            if (p.borrowed || (idx == 1 && fn.borrow_mut_self)) {
                scopes_.back()[p.name] = {&arg, p.type};
                continue;
            }
            auto* slot = create_entry_alloca(llvm_type(p.type), p.name);
            builder_.CreateStore(&arg, slot);
            scopes_.back()[p.name] = {slot, p.type};
        }

        emit_stmts(fn.body);

        if (!builder_.GetInsertBlock()->hasTerminator()) {
            if (cur_fn_ret_ == tp_.void_type()) {
                builder_.CreateRetVoid();
            } else {
                builder_.CreateRet(llvm::Constant::getNullValue(llvm_type(cur_fn_ret_)));
            }
        }
        pop_scope();
        clear_debug_location();
    }

    void emit_stmts(const std::vector<ir::IrStmtPtr>& stmts) {
        for (const auto& s : stmts) {
            if (builder_.GetInsertBlock()->hasTerminator()) break;
            emit_stmt(*s);
        }
    }

    llvm::Value* emit_lvalue_ptr(const ir::IrExpr& e) {
        if (const auto* move = std::get_if<ir::IrDisarm>(&e.kind)) {
            if (auto* address = emit_lvalue_ptr(*move->value)) {
                disarm_cleanup(move->cleanup);
                return address;
            }
            return nullptr;
        }
        if (const auto* unary = std::get_if<ir::IrUnary>(&e.kind); unary && unary->op == TokenKind::Star) {
            return emit_expr(*unary->operand);
        }
        if (auto* v = std::get_if<ir::IrVar>(&e.kind)) {
            if (auto* found = lookup_var(v->name)) return found->first;
        } else if (const auto* index = std::get_if<ir::IrSliceByte>(&e.kind)) {
            return slice_element_address(*index);
        } else if (auto* f = std::get_if<ir::IrField>(&e.kind)) {
            if (tp_.is_heap_ref(f->base->type)) {
                kir::SemTypeId inner = std::get<kir::HeapRefSem>(tp_.get(f->base->type).kind).inner;
                llvm::Value* heap_ptr = emit_expr(*f->base);
                return field_address(llvm_type(inner), heap_ptr, f->field_index, f->field + "_hptr");
            }
            llvm::Value* base_ptr = emit_lvalue_ptr(*f->base);
            if (base_ptr) {
                return field_address(llvm_type(f->base->type), base_ptr, f->field_index, f->field + "_ptr");
            }
        }
        return nullptr;
    }

    llvm::LoadInst* managed_load(kir::SemTypeId type, llvm::Value* address, llvm::Align alignment,
                                 const llvm::Twine& name = "") {
        auto* load = builder_.CreateAlignedLoad(llvm_type(type), address, alignment, name);
        if (tp_.is_heap_ref(type))
            load->setMetadata(llvm::LLVMContext::MD_nonnull, llvm::MDNode::get(ctx_, {}));
        return load;
    }

    llvm::Value* reusable_struct_slot(const ir::IrExpr& source, kir::SemTypeId type) {
        if (source.type != type || !last_uses_.contains(&source)) return nullptr;
        const auto* structure = std::get_if<kir::StructTypeSem>(&tp_.get(type).kind);
        if (!structure || structure->is_unique || structure->is_view || tp_.is_mem_manager(type)) return nullptr;
        auto* slot = emit_lvalue_ptr(source);
        if (slot && borrowed_array_slots_.contains(llvm::getUnderlyingObject(slot))) return nullptr;
        return slot;
    }

    static bool defined_initializer(const llvm::Constant& value) {
        if (llvm::isa<llvm::UndefValue>(value)) return false;
        if (!llvm::isa<llvm::ConstantAggregate, llvm::ConstantExpr>(value)) return true;
        return llvm::all_of(value.operands(), [](const llvm::Use& operand) {
            return defined_initializer(*llvm::cast<llvm::Constant>(operand.get()));
        });
    }

    llvm::GlobalVariable* constant_array(llvm::Value* value) {
        auto* constant = llvm::dyn_cast_or_null<llvm::Constant>(value);
        if (!release_opt_ || !constant || !constant->getType()->isArrayTy() ||
            !defined_initializer(*constant)) return nullptr;
        auto [entry, inserted] = constant_arrays_.try_emplace(constant, nullptr);
        if (inserted) {
            auto* global = new llvm::GlobalVariable(*llvm_mod_, constant->getType(), true,
                llvm::GlobalValue::PrivateLinkage, constant, ".keel.array");
            global->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
            global->setAlignment(llvm_mod_->getDataLayout().getABITypeAlign(constant->getType()));
            entry->second = global;
        }
        return entry->second;
    }

    void promote_read_only_arrays() {
        llvm::Function* function = nullptr;
        llvm::DominatorTree dominance;
        for (const auto& [slot, copy, source] : read_only_arrays_) {
            if (function != slot->getFunction()) {
                function = slot->getFunction();
                dominance.recalculate(*function);
            }
            // The binding's LLVM uses also cover implicit address-taking (e.g. a
            // mutable receiver). Only loads and address arithmetic are transparent.
            llvm::SmallVector<llvm::Value*, 8> addresses{slot};
            bool safe = true;
            while (safe && !addresses.empty()) {
                auto* address = addresses.pop_back_val();
                for (auto* user : address->users()) {
                    if (user == copy) continue;
                    if (auto* gep = llvm::dyn_cast<llvm::GetElementPtrInst>(user)) {
                        addresses.push_back(gep);
                    } else if (auto* load = llvm::dyn_cast<llvm::LoadInst>(user);
                               !load || !load->isSimple() || !dominance.dominates(copy, load)) {
                        safe = false;
                        break;
                    }
                }
            }
            if (!safe) continue;
            copy->eraseFromParent();
            slot->replaceAllUsesWith(source);
            slot->eraseFromParent();
        }
    }

    void emit_trap_branch(llvm::Value* trap_cond, const char* msg,
                          keel_trap_kind_t kind = KEEL_TRAP_KIND_RUNTIME) {
        emit_trap_branch(trap_cond, builder_.CreateGlobalString(msg), kind);
    }

    void emit_trap_branch(llvm::Value* trap_cond, llvm::Value* msg,
                          keel_trap_kind_t kind = KEEL_TRAP_KIND_RUNTIME) {
        auto* trap_bb = llvm::BasicBlock::Create(ctx_, "trap", cur_llvm_fn_);
        auto* ok_bb = llvm::BasicBlock::Create(ctx_, "trap.ok", cur_llvm_fn_);
        builder_.CreateCondBr(trap_cond, trap_bb, ok_bb,
                              llvm::MDBuilder(ctx_).createBranchWeights(1, 1024));

        builder_.SetInsertPoint(trap_bb);
        if (msg->getType() == german_text_type()) msg = string_to_c(msg);
        if (kind == KEEL_TRAP_KIND_RUNTIME)
            builder_.CreateCall(platform_function("keel_trap", void_ty(), {ptr_ty()}), {msg});
        else builder_.CreateCall(platform_function("keel_trap_with_kind", void_ty(), {i32_ty(), ptr_ty()}),
                                 {builder_.getInt32(kind), msg});
        builder_.CreateUnreachable();

        builder_.SetInsertPoint(ok_bb);
    }

    void emit_stmt(const ir::IrStmt& stmt) {
        begin_statement_debug_location();
        std::visit(
            [&](const auto& s) {
                using T = std::decay_t<decltype(s)>;
                if constexpr (std::is_same_v<T, ir::IrLet>) {
                    if (s.name != "_") {
                        if (auto* slot = reusable_struct_slot(*s.init, s.type)) {
                            scopes_.back()[s.name] = {slot, s.type};
                            return;
                        }
                    }
                    llvm::Value* val = emit_expr(*s.init);
                    llvm::Type* ty = llvm_type(s.type);
                    if (!ty->isVoidTy() && s.name != "_") {
                        auto* slot = create_entry_alloca(ty, s.name);
                        if (val) {
                            val = coerce_value(val, s.init->type, s.type);
                            if (auto* source = constant_array(val)) {
                                const auto& layout = llvm_mod_->getDataLayout();
                                const auto align = layout.getABITypeAlign(ty);
                                auto* copy = builder_.CreateMemCpy(slot, align, source, align,
                                                                   intptr(layout.getTypeAllocSize(ty).getFixedValue()));
                                // KIR does not carry declaration mutability. The
                                // emitted use graph proves whether storage is read-only.
                                if (auto* alloca = llvm::dyn_cast<llvm::AllocaInst>(slot))
                                    read_only_arrays_.push_back({alloca, copy, source});
                            } else {
                                builder_.CreateStore(val, slot);
                            }
                        }
                        scopes_.back()[s.name] = {slot, s.type};
                    }
                } else if constexpr (std::is_same_v<T, ir::IrLetPattern>) {
                    auto* value = emit_expr(*s.init);
                    if (builder_.GetInsertBlock()->hasTerminator()) return;
                    pattern_bindings(s.plan.bindings);
                    auto* failure = llvm::BasicBlock::Create(ctx_, "let.impossible", cur_llvm_fn_);
                    const auto point = builder_.saveIP();
                    builder_.SetInsertPoint(failure);
                    builder_.CreateUnreachable();
                    builder_.restoreIP(point);
                    match_pattern(s.plan.pattern, value, failure);
                } else if constexpr (std::is_same_v<T, ir::IrAssign>) {
                    llvm::Value* ptr = emit_lvalue_ptr(*s.target);
                    llvm::Value* rhs = emit_expr(*s.value);
                    if (!ptr || !rhs) return;
                    llvm::Type* ty = llvm_type(s.target->type);
                    const auto alignment = place_alignment(*s.target, ty);
                    if (s.op == TokenKind::Eq) {
                        builder_.CreateAlignedStore(coerce_value(rhs, s.value->type, s.target->type), ptr, alignment);
                    } else {
                        llvm::Value* cur = builder_.CreateAlignedLoad(ty, ptr, alignment);
                        llvm::Value* res = emit_binary_op(s.op, cur, rhs, s.target->type);
                        builder_.CreateAlignedStore(res, ptr, alignment);
                    }
                } else if constexpr (std::is_same_v<T, ir::IrReturn>) {
                    if (s.value && cur_fn_ret_ != tp_.void_type()) {
                        llvm::Value* v = emit_expr(*s.value);
                        if (!builder_.GetInsertBlock()->hasTerminator()) {
                            emit_return(coerce_value(v, s.value->type, cur_fn_ret_));
                        }
                    } else {
                        if (s.value) (void)emit_expr(*s.value);
                        if (!builder_.GetInsertBlock()->hasTerminator()) {
                            emit_return(nullptr);
                        }
                    }
                } else if constexpr (std::is_same_v<T, ir::IrExprStmt>) {
                    (void)emit_expr(*s.expr);
                } else if constexpr (std::is_same_v<T, ir::IrCleanupPush>) {
                    push_cleanup(s);
                } else if constexpr (std::is_same_v<T, ir::IrCleanupRun>) {
                    run_cleanup(s);
                } else if constexpr (std::is_same_v<T, ir::IrBlock>) {
                    push_scope();
                    emit_stmts(s.stmts);
                    pop_scope();
                } else if constexpr (std::is_same_v<T, ir::IrIf>) {
                    llvm::Value* cond = emit_expr(*s.cond);
                    auto* then_bb = llvm::BasicBlock::Create(ctx_, "if.then", cur_llvm_fn_);
                    auto* else_bb = llvm::BasicBlock::Create(ctx_, "if.else", cur_llvm_fn_);
                    auto* merge_bb = llvm::BasicBlock::Create(ctx_, "if.end", cur_llvm_fn_);
                    branch(*s.cond, cond, then_bb, s.else_stmts.empty() ? merge_bb : else_bb);

                    builder_.SetInsertPoint(then_bb);
                    push_scope();
                    emit_stmts(s.then_stmts);
                    pop_scope();
                    if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(merge_bb);

                    if (!s.else_stmts.empty()) {
                        builder_.SetInsertPoint(else_bb);
                        push_scope();
                        emit_stmts(s.else_stmts);
                        pop_scope();
                        if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(merge_bb);
                    } else {
                        else_bb->eraseFromParent();
                    }
                    builder_.SetInsertPoint(merge_bb);
                } else if constexpr (std::is_same_v<T, ir::IrWhile>) {
                    auto* cond_bb = llvm::BasicBlock::Create(ctx_, "while.cond", cur_llvm_fn_);
                    auto* body_bb = llvm::BasicBlock::Create(ctx_, "while.body", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "while.end", cur_llvm_fn_);
                    builder_.CreateBr(cond_bb);

                    builder_.SetInsertPoint(cond_bb);
                    llvm::Value* cond = emit_expr(*s.cond);
                    branch(*s.cond, cond, body_bb, end_bb);

                    builder_.SetInsertPoint(body_bb);
                    loop_stack_.push_back({cond_bb, end_bb});
                    push_scope();
                    emit_stmts(s.body);
                    pop_scope();
                    loop_stack_.pop_back();
                    if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(cond_bb);

                    builder_.SetInsertPoint(end_bb);
                } else if constexpr (std::is_same_v<T, ir::IrForRange>) {
                    llvm::Value* start_v = emit_expr(*s.start);
                    llvm::Value* end_v = emit_expr(*s.end);
                    auto* idx_slot = create_entry_alloca(i64_ty(), s.binding == "_" ? "_for_i" : s.binding);
                    builder_.CreateStore(start_v, idx_slot);

                    auto* cond_bb = llvm::BasicBlock::Create(ctx_, "for.cond", cur_llvm_fn_);
                    auto* body_bb = llvm::BasicBlock::Create(ctx_, "for.body", cur_llvm_fn_);
                    auto* step_bb = llvm::BasicBlock::Create(ctx_, "for.step", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "for.end", cur_llvm_fn_);
                    builder_.CreateBr(cond_bb);

                    builder_.SetInsertPoint(cond_bb);
                    llvm::Value* cur_i = builder_.CreateLoad(i64_ty(), idx_slot);
                    llvm::Value* cmp = s.inclusive ? builder_.CreateICmpSLE(cur_i, end_v)
                                                   : builder_.CreateICmpSLT(cur_i, end_v);
                    builder_.CreateCondBr(cmp, body_bb, end_bb);

                    builder_.SetInsertPoint(body_bb);
                    loop_stack_.push_back({step_bb, end_bb});
                    push_scope();
                    if (s.binding != "_") scopes_.back()[s.binding] = {idx_slot, tp_.i64_type()};
                    emit_stmts(s.body);
                    pop_scope();
                    loop_stack_.pop_back();
                    if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(step_bb);

                    builder_.SetInsertPoint(step_bb);
                    llvm::Value* cur2 = builder_.CreateLoad(i64_ty(), idx_slot);
                    if (s.inclusive) {
                        auto* increment_bb = llvm::BasicBlock::Create(ctx_, "for.increment", cur_llvm_fn_);
                        builder_.CreateCondBr(builder_.CreateICmpSGE(cur2, end_v), end_bb, increment_bb);
                        builder_.SetInsertPoint(increment_bb);
                    }
                    builder_.CreateStore(builder_.CreateAdd(cur2, llvm::ConstantInt::get(i64_ty(), 1)), idx_slot);
                    builder_.CreateBr(cond_bb);

                    builder_.SetInsertPoint(end_bb);
                } else if constexpr (std::is_same_v<T, ir::IrBreak>) {
                    if (!loop_stack_.empty()) builder_.CreateBr(loop_stack_.back().second);
                } else if constexpr (std::is_same_v<T, ir::IrContinue>) {
                    if (!loop_stack_.empty()) builder_.CreateBr(loop_stack_.back().first);
                } else if constexpr (std::is_same_v<T, ir::IrContextPop>) {
                    pop_evidence(s.context_type_id);
                } else if constexpr (std::is_same_v<T, ir::IrMemPop>) {
                    pop_evidence(0);
                }
            },
            stmt.kind);
    }

    llvm::Value* coerce_value(llvm::Value* v, kir::SemTypeId from_ty, kir::SemTypeId to_ty) {
        if (!v || from_ty == to_ty) return v;
        llvm::Type* dst_t = llvm_type(to_ty);
        if (v->getType() == dst_t) return v;
        if (tp_.is_error_union(to_ty)) {
            int idx = tp_.error_union_member_index(to_ty, from_ty);
            if (idx >= 0) return pack_error_union(to_ty, idx, v);
            if (tp_.is_error_union(from_ty) && tp_.compatible(to_ty, from_ty)) {
                const auto& members = std::get<kir::ErrorUnionTypeSem>(tp_.get(from_ty).kind).members;
                auto* slot = create_entry_alloca(dst_t, "err_union.widen");
                builder_.CreateStore(llvm::Constant::getNullValue(dst_t), slot);
                auto* source_tag = builder_.CreateExtractValue(v, 0);
                llvm::Value* target_tag = llvm::ConstantInt::get(i32_ty(), 0);
                for (size_t i = 0; i < members.size(); ++i) {
                    const auto target_index = tp_.error_union_member_index(to_ty, members[i]);
                    auto* match = builder_.CreateICmpEQ(source_tag, llvm::ConstantInt::get(i32_ty(), i));
                    target_tag = builder_.CreateSelect(match, llvm::ConstantInt::get(i32_ty(), target_index), target_tag);
                }
                builder_.CreateStore(target_tag, builder_.CreateStructGEP(dst_t, slot, 0));
                builder_.CreateAlignedStore(builder_.CreateExtractValue(v, 1),
                                            builder_.CreateStructGEP(dst_t, slot, 1), llvm::Align(1));
                return builder_.CreateLoad(dst_t, slot);
            }
        }
        if (tp_.is_option(to_ty) && tp_.is_option(from_ty)) {
            const auto source = std::get<kir::OptionTypeSem>(tp_.get(from_ty).kind).inner;
            const auto destination = std::get<kir::OptionTypeSem>(tp_.get(to_ty).kind).inner;
            auto* zero = llvm::Constant::getNullValue(dst_t);
            if (tp_.is_unknown(source)) return zero;
            auto* payload = coerce_value(option_payload(v), source, destination);
            if (tp_.is_niche_option(to_ty)) return builder_.CreateSelect(option_present(v), payload, zero);
            auto* wrapped = builder_.CreateInsertValue(zero, option_present(v), 0);
            return builder_.CreateInsertValue(wrapped, payload, 1);
        }
        if (tp_.is_result(to_ty) && tp_.is_result(from_ty)) {
            const auto& r_from = std::get<kir::ResultTypeSem>(tp_.get(from_ty).kind);
            const auto& r_to = std::get<kir::ResultTypeSem>(tp_.get(to_ty).kind);
            auto* slot = create_entry_alloca(dst_t, "res_coerce");
            builder_.CreateStore(llvm::Constant::getNullValue(dst_t), slot);
            llvm::Value* is_ok = builder_.CreateExtractValue(v, 0);
            builder_.CreateStore(is_ok, builder_.CreateStructGEP(dst_t, slot, 0));

            auto* ok_bb = llvm::BasicBlock::Create(ctx_, "rc.ok", cur_llvm_fn_);
            auto* err_bb = llvm::BasicBlock::Create(ctx_, "rc.err", cur_llvm_fn_);
            auto* end_bb = llvm::BasicBlock::Create(ctx_, "rc.end", cur_llvm_fn_);
            builder_.CreateCondBr(is_ok, ok_bb, err_bb);

            builder_.SetInsertPoint(ok_bb);
            if (!tp_.is_unknown(r_from.ok) && !tp_.is_unknown(r_to.ok)) {
                llvm::Value* ov = builder_.CreateExtractValue(v, 1);
                builder_.CreateStore(coerce_value(ov, r_from.ok, r_to.ok),
                                     builder_.CreateStructGEP(dst_t, slot, 1));
            }
            builder_.CreateBr(end_bb);

            builder_.SetInsertPoint(err_bb);
            if (!tp_.is_unknown(r_from.err) && !tp_.is_unknown(r_to.err)) {
                llvm::Value* ev = builder_.CreateExtractValue(v, 2);
                builder_.CreateStore(coerce_value(ev, r_from.err, r_to.err),
                                     builder_.CreateStructGEP(dst_t, slot, 2));
            }
            builder_.CreateBr(end_bb);

            builder_.SetInsertPoint(end_bb);
            return builder_.CreateLoad(dst_t, slot);
        }
        return v;
    }

    llvm::Value* pack_error_union(kir::SemTypeId union_ty, int32_t member_idx, llvm::Value* inner_val) {
        llvm::Type* ut = llvm_type(union_ty);
        auto* slot = create_entry_alloca(ut, "err_union");
        builder_.CreateStore(llvm::Constant::getNullValue(ut), slot);
        builder_.CreateStore(llvm::ConstantInt::get(i32_ty(), member_idx),
                             builder_.CreateStructGEP(ut, slot, 0));
        builder_.CreateAlignedStore(inner_val, builder_.CreateStructGEP(ut, slot, 1), llvm::Align(1));
        return builder_.CreateLoad(ut, slot);
    }

    llvm::Value* emit_overflow_op(llvm::Intrinsic::ID id, llvm::Value* l, llvm::Value* r,
                                  const char* message = "integer overflow") {
        auto* pair = builder_.CreateIntrinsic(id, {l->getType()}, {l, r});
        emit_trap_branch(builder_.CreateExtractValue(pair, 1), message, KEEL_TRAP_KIND_ARITHMETIC_OVERFLOW);
        return builder_.CreateExtractValue(pair, 0);
    }

    llvm::Value* tagged_equal(llvm::Value* lhs, llvm::Value* rhs,
                              const std::vector<std::vector<kir::SemTypeId>>& variants) {
        auto* type = lhs->getType();
        auto* left = create_entry_alloca(type, "eq.left");
        auto* right = create_entry_alloca(type, "eq.right");
        auto* result = create_entry_alloca(i1_ty(), "eq.result");
        builder_.CreateStore(lhs, left);
        builder_.CreateStore(rhs, right);
        builder_.CreateStore(builder_.getFalse(), result);
        auto* end = llvm::BasicBlock::Create(ctx_, "eq.end", cur_llvm_fn_);
        auto* compare = llvm::BasicBlock::Create(ctx_, "eq.tag", cur_llvm_fn_);
        auto* tag = builder_.CreateExtractValue(lhs, 0);
        builder_.CreateCondBr(builder_.CreateICmpEQ(tag, builder_.CreateExtractValue(rhs, 0)), compare, end);
        builder_.SetInsertPoint(compare);
        auto* dispatch = builder_.CreateSwitch(tag, end, variants.size());

        for (size_t i = 0; i < variants.size(); ++i) {
            auto* arm = llvm::BasicBlock::Create(ctx_, "eq.variant", cur_llvm_fn_);
            dispatch->addCase(llvm::ConstantInt::get(llvm::cast<llvm::IntegerType>(tag->getType()), i), arm);
            builder_.SetInsertPoint(arm);
            auto* left_payload = builder_.CreateStructGEP(type, left, 1);
            auto* right_payload = builder_.CreateStructGEP(type, right, 1);
            llvm::Value* equal = builder_.getTrue();
            uint64_t offset = 0;
            for (auto member : variants[i]) {
                auto* member_type = llvm_type(member);
                if (member_type->isVoidTy()) continue;
                auto* index = llvm::ConstantInt::get(i64_ty(), offset);
                auto* l = builder_.CreateAlignedLoad(member_type,
                    builder_.CreateInBoundsGEP(i8_ty(), left_payload, index), llvm::Align(1));
                auto* r = builder_.CreateAlignedLoad(member_type,
                    builder_.CreateInBoundsGEP(i8_ty(), right_payload, index), llvm::Align(1));
                equal = builder_.CreateAnd(equal, emit_equal(l, r, member));
                offset += enum_payload_slot_size(member_type);
            }
            builder_.CreateStore(equal, result);
            builder_.CreateBr(end);
        }
        builder_.SetInsertPoint(end);
        return builder_.CreateLoad(i1_ty(), result);
    }

    llvm::Value* tagged_wrappers_equal(llvm::Value* lhs, llvm::Value* rhs,
                                       kir::SemTypeId yes, kir::SemTypeId no, bool has_no_payload) {
        auto* yes_block = llvm::BasicBlock::Create(ctx_, "eq.some", cur_llvm_fn_);
        auto* no_block = llvm::BasicBlock::Create(ctx_, "eq.none", cur_llvm_fn_);
        auto* end = llvm::BasicBlock::Create(ctx_, "eq.end", cur_llvm_fn_);
        auto* mismatched = builder_.GetInsertBlock();
        auto* same = llvm::BasicBlock::Create(ctx_, "eq.same", cur_llvm_fn_);
        auto* tag = builder_.CreateExtractValue(lhs, 0);
        builder_.CreateCondBr(builder_.CreateICmpEQ(tag, builder_.CreateExtractValue(rhs, 0)), same, end);
        builder_.SetInsertPoint(same);
        builder_.CreateCondBr(tag, yes_block, no_block);
        const auto compare = [&](llvm::BasicBlock* block, kir::SemTypeId payload, unsigned field) {
            builder_.SetInsertPoint(block);
            llvm::Value* equal = builder_.getTrue();
            if (payload != tp_.void_type() && !tp_.is_unknown(payload)) {
                equal = emit_equal(builder_.CreateExtractValue(lhs, field),
                                   builder_.CreateExtractValue(rhs, field), payload);
            }
            auto* incoming = builder_.GetInsertBlock();
            builder_.CreateBr(end);
            return std::pair{equal, incoming};
        };
        const auto [yes_value, yes_incoming] = compare(yes_block, yes, 1);
        const auto [no_value, no_incoming] = compare(no_block, has_no_payload ? tp_.void_type() : no, 2);
        builder_.SetInsertPoint(end);
        auto* result = builder_.CreatePHI(i1_ty(), 3);
        result->addIncoming(builder_.getFalse(), mismatched);
        result->addIncoming(yes_value, yes_incoming);
        result->addIncoming(no_value, no_incoming);
        return result;
    }

    llvm::Value* emit_equal(llvm::Value* lhs, llvm::Value* rhs, kir::SemTypeId type) {
        if (german_text(type)) {
            return equal_strings(lhs, rhs);
        }
        if (const auto* structure = std::get_if<kir::StructTypeSem>(&tp_.get(type).kind)) {
            llvm::Value* equal = builder_.getTrue();
            for (size_t i = 0; i < structure->fields.size(); ++i) {
                const auto field_type = structure->fields[i].type;
                if (field_type == tp_.void_type()) continue;
                const auto field = static_cast<unsigned>(i);
                equal = builder_.CreateAnd(equal, emit_equal(
                    extract_field(lhs, field), extract_field(rhs, field), field_type));
            }
            return equal;
        }
        if (const auto* en = std::get_if<kir::EnumTypeSem>(&tp_.get(type).kind)) {
            std::vector<std::vector<kir::SemTypeId>> variants;
            for (const auto& variant : en->variants) variants.push_back(variant.payload_types);
            return tagged_equal(lhs, rhs, variants);
        }
        if (const auto* error_union = std::get_if<kir::ErrorUnionTypeSem>(&tp_.get(type).kind)) {
            std::vector<std::vector<kir::SemTypeId>> variants;
            for (auto member : error_union->members) variants.push_back({member});
            return tagged_equal(lhs, rhs, variants);
        }
        if (const auto* option = std::get_if<kir::OptionTypeSem>(&tp_.get(type).kind);
            option && !tp_.is_niche_option(type)) {
            return tagged_wrappers_equal(lhs, rhs, option->inner, tp_.void_type(), true);
        }
        if (const auto* result = std::get_if<kir::ResultTypeSem>(&tp_.get(type).kind)) {
            return tagged_wrappers_equal(lhs, rhs, result->ok, result->err, false);
        }
        if (tp_.is_float_type(type)) return builder_.CreateFCmpOEQ(lhs, rhs);
        if (type == tp_.void_type()) return builder_.getTrue();
        return builder_.CreateICmpEQ(lhs, rhs);
    }

    // `&&` and `||` must not evaluate the right operand when the left operand
    // already decides the result. Both sides are i1 booleans, so the merge
    // block carries the short-circuit constant on the path that skipped rhs.
    llvm::Value* emit_logical_binary(const ir::IrBinary& bin) {
        const bool is_and = bin.op == TokenKind::AmpAmp;
        auto* lhs = emit_expr(*bin.lhs);
        // The lhs may itself contain short-circuiting or other control flow, so
        // only after it finishes do we know the block the conditional branch
        // and the short-circuit PHI edge leave from.
        if (!lhs || builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        auto* lhs_bb = builder_.GetInsertBlock();

        auto* rhs_bb = llvm::BasicBlock::Create(ctx_, is_and ? "logic.and.rhs" : "logic.or.rhs",
                                                cur_llvm_fn_);
        auto* merge_bb = llvm::BasicBlock::Create(ctx_, is_and ? "logic.and.end" : "logic.or.end",
                                                  cur_llvm_fn_);
        auto* short_circuit = llvm::ConstantInt::get(i1_ty(), is_and ? 0 : 1);
        if (is_and) {
            builder_.CreateCondBr(lhs, rhs_bb, merge_bb);
        } else {
            builder_.CreateCondBr(lhs, merge_bb, rhs_bb);
        }

        builder_.SetInsertPoint(rhs_bb);
        auto* rhs = emit_expr(*bin.rhs);
        auto* rhs_end_bb = builder_.GetInsertBlock();
        // A rhs that always diverges (trap, return, ...) contributes no value
        // and no edge to the merge block; the merge is then only reachable via
        // the short-circuit edge from lhs_bb.
        const bool rhs_diverges = rhs_end_bb->hasTerminator();
        if (!rhs_diverges) builder_.CreateBr(merge_bb);

        builder_.SetInsertPoint(merge_bb);
        if (rhs_diverges || !rhs || !rhs->getType()->isIntegerTy(1)) return short_circuit;
        auto* phi = builder_.CreatePHI(i1_ty(), 2, is_and ? "logic.and" : "logic.or");
        phi->addIncoming(short_circuit, lhs_bb);
        phi->addIncoming(rhs, rhs_end_bb);
        return phi;
    }

    llvm::Value* emit_binary_op(TokenKind op, llvm::Value* l, llvm::Value* r, kir::SemTypeId ty) {
        const bool is_fp = tp_.is_float_type(ty);
        const bool signed_int = tp_.is_signed_int(ty);
        auto* operand_ty = l->getType();
        switch (op) {
            case TokenKind::Plus:
            case TokenKind::PlusEq:
                if (is_fp) return builder_.CreateFAdd(l, r);
                return emit_overflow_op(signed_int ? llvm::Intrinsic::sadd_with_overflow
                                                   : llvm::Intrinsic::uadd_with_overflow, l, r);
            case TokenKind::Minus:
            case TokenKind::MinusEq:
                if (is_fp) return builder_.CreateFSub(l, r);
                return emit_overflow_op(signed_int ? llvm::Intrinsic::ssub_with_overflow
                                                   : llvm::Intrinsic::usub_with_overflow, l, r);
            case TokenKind::Star:
            case TokenKind::StarEq:
                if (is_fp) return builder_.CreateFMul(l, r);
                return emit_overflow_op(signed_int ? llvm::Intrinsic::smul_with_overflow
                                                   : llvm::Intrinsic::umul_with_overflow, l, r);
            case TokenKind::Slash:
            case TokenKind::SlashEq: {
                if (is_fp) return builder_.CreateFDiv(l, r);
                emit_trap_branch(builder_.CreateICmpEQ(r, llvm::ConstantInt::get(operand_ty, 0)), "division by zero", KEEL_TRAP_KIND_DIV_BY_ZERO);
                if (!signed_int) return builder_.CreateUDiv(l, r);
                llvm::Value* is_min = builder_.CreateICmpEQ(
                    l, llvm::ConstantInt::get(ctx_, llvm::APInt::getSignedMinValue(operand_ty->getIntegerBitWidth())));
                llvm::Value* is_neg1 = builder_.CreateICmpEQ(r, llvm::ConstantInt::getAllOnesValue(operand_ty));
                emit_trap_branch(builder_.CreateAnd(is_min, is_neg1), "signed division overflow (MIN / -1)", KEEL_TRAP_KIND_ARITHMETIC_OVERFLOW);
                return builder_.CreateSDiv(l, r);
            }
            case TokenKind::Percent:
            case TokenKind::PercentEq: {
                emit_trap_branch(builder_.CreateICmpEQ(r, llvm::ConstantInt::get(operand_ty, 0)), "modulo by zero", KEEL_TRAP_KIND_DIV_BY_ZERO);
                if (!signed_int) return builder_.CreateURem(l, r);
                // Both 1 and -1 give remainder zero, and 1 also works with signed MIN.
                auto* is_neg1 = builder_.CreateICmpEQ(r, llvm::ConstantInt::getAllOnesValue(operand_ty));
                auto* divisor = builder_.CreateSelect(is_neg1, llvm::ConstantInt::get(operand_ty, 1), r);
                return builder_.CreateSRem(l, divisor);
            }
            case TokenKind::PlusPlus:  return concat_strings(l, r);
            case TokenKind::Amp:
            case TokenKind::AmpEq:     return builder_.CreateAnd(l, r);
            case TokenKind::Pipe:
            case TokenKind::PipeEq:    return builder_.CreateOr(l, r);
            case TokenKind::Caret:
            case TokenKind::CaretEq:   return builder_.CreateXor(l, r);
            case TokenKind::Shl:
            case TokenKind::ShlEq:
            case TokenKind::Shr:
            case TokenKind::ShrEq: {
                auto* width = llvm::ConstantInt::get(operand_ty, operand_ty->getIntegerBitWidth());
                llvm::Value* oob = builder_.CreateICmpUGE(r, width);
                emit_trap_branch(oob, "shift count out of bounds");
                if (op == TokenKind::Shl || op == TokenKind::ShlEq) return builder_.CreateShl(l, r);
                return signed_int ? builder_.CreateAShr(l, r) : builder_.CreateLShr(l, r);
            }
            case TokenKind::EqEq:      return emit_equal(l, r, ty);
            case TokenKind::BangEq:    return builder_.CreateNot(emit_equal(l, r, ty));
            case TokenKind::Lt:
                return is_fp ? builder_.CreateFCmpOLT(l, r)
                             : builder_.CreateICmp(signed_int ? llvm::CmpInst::ICMP_SLT : llvm::CmpInst::ICMP_ULT, l, r);
            case TokenKind::Le:
                return is_fp ? builder_.CreateFCmpOLE(l, r)
                             : builder_.CreateICmp(signed_int ? llvm::CmpInst::ICMP_SLE : llvm::CmpInst::ICMP_ULE, l, r);
            case TokenKind::Gt:
                return is_fp ? builder_.CreateFCmpOGT(l, r)
                             : builder_.CreateICmp(signed_int ? llvm::CmpInst::ICMP_SGT : llvm::CmpInst::ICMP_UGT, l, r);
            case TokenKind::Ge:
                return is_fp ? builder_.CreateFCmpOGE(l, r)
                             : builder_.CreateICmp(signed_int ? llvm::CmpInst::ICMP_SGE : llvm::CmpInst::ICMP_UGE, l, r);
            default:                   return l;
        }
    }

    llvm::Value* emit_intop(const ir::IrIntOp& op, kir::SemTypeId result_type) {
        auto* l = emit_expr(*op.lhs);
        auto* r = emit_expr(*op.rhs);
        auto* ty = l->getType();
        const bool signed_int = tp_.is_signed_int(op.lhs->type);
        const bool is_add = op.op_name.ends_with("_add");
        const bool is_sub = op.op_name.ends_with("_sub");
        if (op.op_name.starts_with("wrapping_") || op.op_name.starts_with("overflowing_")) {
            if (is_add) return builder_.CreateAdd(l, r);
            if (is_sub) return builder_.CreateSub(l, r);
            return builder_.CreateMul(l, r);
        }

        const bool saturating = op.op_name.starts_with("saturating_");
        if (saturating && is_add) {
            return builder_.CreateIntrinsic(signed_int ? llvm::Intrinsic::sadd_sat : llvm::Intrinsic::uadd_sat,
                                            {ty}, {l, r});
        }
        if (saturating && is_sub) {
            return builder_.CreateIntrinsic(signed_int ? llvm::Intrinsic::ssub_sat : llvm::Intrinsic::usub_sat,
                                            {ty}, {l, r});
        }

        auto id = signed_int ? llvm::Intrinsic::smul_with_overflow : llvm::Intrinsic::umul_with_overflow;
        if (is_add) id = signed_int ? llvm::Intrinsic::sadd_with_overflow : llvm::Intrinsic::uadd_with_overflow;
        if (is_sub) id = signed_int ? llvm::Intrinsic::ssub_with_overflow : llvm::Intrinsic::usub_with_overflow;
        auto* pair = builder_.CreateIntrinsic(id, {ty}, {l, r});
        auto* value = builder_.CreateExtractValue(pair, 0);
        auto* overflow = builder_.CreateExtractValue(pair, 1);
        auto* zero = llvm::ConstantInt::get(ty, 0);
        if (saturating) {
            llvm::Value* limit = llvm::ConstantInt::getAllOnesValue(ty);
            if (signed_int) {
                const auto width = ty->getIntegerBitWidth();
                auto* negative = builder_.CreateICmpSLT(builder_.CreateXor(l, r), zero);
                auto* min = llvm::ConstantInt::get(ctx_, llvm::APInt::getSignedMinValue(width));
                auto* max = llvm::ConstantInt::get(ctx_, llvm::APInt::getSignedMaxValue(width));
                limit = builder_.CreateSelect(negative, min, max);
            }
            return builder_.CreateSelect(overflow, limit, value);
        }

        auto* absent = llvm::Constant::getNullValue(llvm_type(result_type));
        auto* option = builder_.CreateInsertValue(absent, builder_.CreateNot(overflow), 0);
        return builder_.CreateInsertValue(option, builder_.CreateSelect(overflow, zero, value), 1);
    }

    llvm::Value* emit_float_to_int(llvm::Value* v, llvm::Type* target, bool signed_int) {
        auto* source = v->getType();
        const auto width = target->getIntegerBitWidth();
        const auto upper = std::ldexp(1.0, signed_int ? width - 1 : width);
        auto* below_upper = builder_.CreateFCmpOLT(v, llvm::ConstantFP::get(source, upper));

        // Truncation toward zero permits fractions less than one past the lower limit.
        const unsigned precision = source->isFloatTy() ? std::numeric_limits<float>::digits
                                                       : std::numeric_limits<double>::digits;
        llvm::Value* above_lower;
        if (!signed_int || width <= precision) {
            const auto lower = signed_int ? -upper - 1.0 : -1.0;
            above_lower = builder_.CreateFCmpOGT(v, llvm::ConstantFP::get(source, lower));
        } else {
            // The next representable float below signed MIN already truncates out of range.
            above_lower = builder_.CreateFCmpOGE(v, llvm::ConstantFP::get(source, -upper));
        }
        auto* in_range = builder_.CreateAnd(above_lower, below_upper);
        emit_trap_branch(builder_.CreateNot(in_range), "float to integer cast out of range or NaN");
        return signed_int ? builder_.CreateFPToSI(v, target) : builder_.CreateFPToUI(v, target);
    }

    llvm::Value* emit_cast(const ir::IrCast& cast) {
        auto* v = emit_expr(*cast.expr);
        const auto source = cast.expr->type;
        if (!v || source == cast.target) return v;
        auto* target = llvm_type(cast.target);
        if (tp_.raw_pointer(cast.target) && v->getType()->isIntegerTy())
            return builder_.CreateIntToPtr(v, target);
        const bool signed_source = tp_.is_signed_int(source);
        if (tp_.is_char_type(cast.target) && v->getType()->isIntegerTy()) {
            const auto width = std::max(32u, v->getType()->getIntegerBitWidth());
            auto* check_ty = llvm::IntegerType::get(ctx_, width);
            auto* codepoint = builder_.CreateIntCast(v, check_ty, signed_source);
            auto* too_high = builder_.CreateICmpUGT(codepoint, llvm::ConstantInt::get(check_ty, kMaxUnicodeScalar));
            auto* surrogate_start = builder_.CreateICmpUGE(codepoint, llvm::ConstantInt::get(check_ty, kFirstSurrogate));
            auto* surrogate_end = builder_.CreateICmpULE(codepoint, llvm::ConstantInt::get(check_ty, kLastSurrogate));
            emit_trap_branch(builder_.CreateOr(too_high, builder_.CreateAnd(surrogate_start, surrogate_end)),
                             "invalid unicode scalar value in char cast");
            return builder_.CreateIntCast(codepoint, target, false);
        }
        if (tp_.is_int_type(cast.target)) {
            if (tp_.is_float_type(source)) return emit_float_to_int(v, target, tp_.is_signed_int(cast.target));
            if (v->getType()->isIntegerTy()) return builder_.CreateIntCast(v, target, signed_source);
        }
        if (tp_.is_float_type(cast.target)) {
            if (tp_.is_float_type(source)) return builder_.CreateFPCast(v, target);
            if (v->getType()->isIntegerTy()) {
                return signed_source ? builder_.CreateSIToFP(v, target) : builder_.CreateUIToFP(v, target);
            }
        }
        return v;
    }

#include "llvm_templates.inc"
#include "llvm_patterns.inc"

    llvm::FunctionCallee heap_allocator() {
        return llvm_mod_->getOrInsertFunction("malloc", ptr_ty(), intptr_ty());
    }

    llvm::FunctionCallee heap_deallocator() {
        return llvm_mod_->getOrInsertFunction("free", void_ty(), ptr_ty());
    }

    llvm::Value* heap_allocate(llvm::Type* layout) {
        const auto bytes = llvm_mod_->getDataLayout().getTypeAllocSize(layout).getFixedValue();
        return builder_.CreateCall(heap_allocator(), {intptr(std::max(uint64_t{1}, bytes))}, "env");
    }

    llvm::Value* checked_slice_length(llvm::Value* start, llvm::Value* end, llvm::Value* limit) {
        // KIR2 range endpoints are i64. Check before converting to an address
        // so an out-of-range index cannot wrap into wasm32 linear memory.
        start = builder_.CreateZExtOrTrunc(start, i64_ty());
        end = builder_.CreateZExtOrTrunc(end, i64_ty());
        limit = builder_.CreateZExtOrTrunc(limit, i64_ty());
        auto* outside = builder_.CreateICmpUGT(end, limit);
        auto* reversed = builder_.CreateICmpUGT(start, end);
        emit_trap_branch(builder_.CreateOr(outside, reversed), "slice range out of bounds");
        return builder_.CreateSub(end, start);
    }

    void require_utf8_boundary(llvm::Value* data, llvm::Value* index, llvm::Value* limit) {
        auto* zero = builder_.getInt64(0);
        auto* inside = builder_.CreateICmpULT(index, limit);
        auto* safe = builder_.CreateSelect(inside, index, zero);
        auto* byte = builder_.CreateLoad(i8_ty(), builder_.CreateGEP(i8_ty(), data, safe));
        auto* continuation = builder_.CreateICmpEQ(
            builder_.CreateAnd(byte, builder_.getInt8(0xC0)), builder_.getInt8(0x80));
        emit_trap_branch(builder_.CreateAnd(inside, continuation),
                         "slice range is not on UTF-8 character boundary");
    }

    llvm::Value* emit_typed_storage(const ir::IrCall& call, kir::SemTypeId result) {
        const auto& layout = llvm_mod_->getDataLayout();
        if (call.callee == "$kir.storage.stack") {
            // Each call site reinitializes its own slot before borrowing it.
            // The caller consumes writeback before the site can execute again.
            auto* value = emit_expr(*call.args.front());
            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            auto* slot = create_entry_alloca(value->getType(), "stack.slot");
            builder_.CreateStore(value, slot);
            return builder_.CreatePtrToInt(slot, i64_ty());
        }
        if (call.callee == "$kir.storage.align" || call.callee == "$kir.storage.alloc") {
            auto* subject = llvm_type(std::get<ir::IrSizeOf>(call.args[0]->kind).subject);
            const auto alignment = layout.getABITypeAlign(subject);
            if (call.callee == "$kir.storage.align") return builder_.getInt64(alignment.value());
            auto* count = emit_expr(*call.args[1]);
            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            const auto stride = std::max<uint64_t>(1, layout.getTypeAllocSize(subject).getFixedValue());
            const auto max_count = (INT64_MAX - (alignment.value() - 1)) / stride;
            emit_trap_branch(builder_.CreateICmpUGT(count, builder_.getInt64(max_count)), "typed allocation size out of range");
            auto* bytes = builder_.CreateMul(count, builder_.getInt64(stride));
            auto* addr = allocate_aligned_bytes(bytes, llvm::ConstantPointerNull::get(ptr_ty()), alignment);
            return builder_.CreatePtrToInt(addr, i64_ty());
        }
        auto* base = emit_expr(*call.args[0]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        auto* index = emit_expr(*call.args[1]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        const bool store = call.callee == "$kir.storage.store";
        auto* element = llvm_type(store ? call.args[2]->type : result);
        auto* address = builder_.CreateGEP(element, builder_.CreateIntToPtr(base, ptr_ty()), index);
        const auto alignment = layout.getABITypeAlign(element);
        if (!store) return builder_.CreateAlignedLoad(element, address, alignment);
        auto* value = emit_expr(*call.args[2]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        builder_.CreateAlignedStore(value, address, alignment);
        return nullptr;
    }

    llvm::Function* closure_entry(llvm::Function* target) {
        if (auto it = closure_entries_.find(target); it != closure_entries_.end()) return it->second;
        // A named function or a captureless lambda has an ordinary entry point.
        // Its native callable entry point ignores the hidden environment.
        auto* target_type = target->getFunctionType();
        std::vector<llvm::Type*> params{ptr_ty()};
        params.insert(params.end(), target_type->param_begin(), target_type->param_end());
        auto* signature = llvm::FunctionType::get(target_type->getReturnType(), params, false);
        auto* wrapper = llvm::Function::Create(signature, llvm::GlobalValue::InternalLinkage,
            target->getName() + ".closure", llvm_mod_.get());
        llvm::IRBuilder<> entry(llvm::BasicBlock::Create(ctx_, "entry", wrapper));
        std::vector<llvm::Value*> args;
        for (auto it = std::next(wrapper->arg_begin()); it != wrapper->arg_end(); ++it) args.push_back(&*it);
        auto* call = entry.CreateCall(target, args);
        if (target_type->getReturnType()->isVoidTy()) entry.CreateRetVoid();
        else entry.CreateRet(call);
        closure_entries_.emplace(target, wrapper);
        return wrapper;
    }

    llvm::Value* emit_closure(const ir::IrCall& call, kir::SemTypeId result) {
        auto* entry = llvm::cast<llvm::Function>(emit_expr(*call.args.front()));
        llvm::Value* env = llvm::ConstantPointerNull::get(ptr_ty());
        if (call.args.size() == 2) {
            env = emit_expr(*call.args[1]);
            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        } else {
            entry = closure_entry(entry);
        }
        return slice_pair(llvm_type(result), entry, env);
    }

    llvm::Value* invoke_closure(const ir::IrCall& call, kir::SemTypeId result) {
        auto* closure = emit_expr(*call.args.front());
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        auto* entry = builder_.CreateExtractValue(closure, 0);
        auto* env = builder_.CreateExtractValue(closure, 1);
        std::vector<llvm::Type*> params{ptr_ty()};
        std::vector<llvm::Value*> args{env};
        for (size_t i = 1; i < call.args.size(); ++i) {
            auto* value = emit_expr(*call.args[i]);
            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            params.push_back(value->getType());
            args.push_back(value);
        }
        auto* signature = llvm::FunctionType::get(llvm_type(result), params, false);
        auto* value = builder_.CreateCall(signature, entry, args);
        return signature->getReturnType()->isVoidTy() ? nullptr : value;
    }

    llvm::Value* emit_range(const ir::IrCall& range, kir::SemTypeId result) {
        const auto& base = *range.args[0];
        const bool string = result == tp_.string_type();
        llvm::Value* data = string ? emit_expr(base) : emit_lvalue_ptr(base);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        if (!string && data) borrowed_array_slots_.insert(llvm::getUnderlyingObject(data));
        if (!data) {
            auto* value = emit_expr(base);
            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            data = create_entry_alloca(llvm_type(base.type), "array.slice");
            builder_.CreateStore(value, data);
        }
        auto* start = emit_expr(*range.args[1]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        auto* end = emit_expr(*range.args[2]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        if (!string) {
            auto* length = checked_slice_length(start, end, emit_expr(*range.args[3]));
            auto* first = builder_.CreateGEP(slice_element(result), data, start);
            return slice_pair(llvm_type(result), first, length);
        }
        const auto text = slice_value(data, result);
        auto* length = checked_slice_length(start, end, text.length);
        require_utf8_boundary(text.data, start, text.length);
        require_utf8_boundary(text.data, end, text.length);
        // Range expressions produce an owned copy in the current scope.
        return copy_string_segment(builder_.CreateGEP(i8_ty(), text.data, start), length, true);
    }

    llvm::Align natural_alignment(llvm::Type* type) const {
        return llvm_mod_->getDataLayout().getABITypeAlign(type);
    }

    bool packed_place(const ir::IrExpr& place) const {
        if (const auto* variable = std::get_if<ir::IrVar>(&place.kind)) {
            for (auto scope = scopes_.rbegin(); scope != scopes_.rend(); ++scope) {
                if (const auto found = scope->find(variable->name); found != scope->end())
                    return llvm::isa<llvm::Argument>(found->second.first);
            }
        }
        if (const auto* field = std::get_if<ir::IrField>(&place.kind)) {
            auto base = field->base->type;
            if (tp_.is_heap_ref(base)) base = std::get<kir::HeapRefSem>(tp_.get(base).kind).inner;
            if (const auto* structure = std::get_if<kir::StructTypeSem>(&tp_.get(base).kind); structure && structure->packed)
                return true;
            return packed_place(*field->base);
        }
        if (const auto* index = std::get_if<ir::IrSliceByte>(&place.kind)) {
            if (packed_place(*index->base)) return true;
            if (const auto* array = tp_.fixed_array(index->base->type)) {
                const auto* structure = std::get_if<kir::StructTypeSem>(&tp_.get(array->element).kind);
                return structure && structure->packed;
            }
            if (const auto* slice = tp_.slice(index->base->type)) {
                const auto* structure = std::get_if<kir::StructTypeSem>(&tp_.get(slice->element).kind);
                return structure && structure->packed;
            }
        }
        return false;
    }

    llvm::Align place_alignment(const ir::IrExpr& place, llvm::Type* type) const {
        return packed_place(place) ? llvm::Align(1) : natural_alignment(type);
    }

    llvm::Value* emit_array_base_pointer(const ir::IrExpr& base, bool writable) {
        auto* type = llvm_type(base.type);
        auto* address = emit_lvalue_ptr(base);
        if (!address) {
            auto* value = emit_expr(base);
            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            if (!writable) address = constant_array(value);
            if (!address) {
                address = create_entry_alloca(type, "array.index");
                builder_.CreateStore(value, address);
            }
        }
        return address;
    }

    llvm::Value* checked_array_element(llvm::Type* array_type, llvm::Value* base, llvm::Value* index,
                                       uint64_t length, const char* message) {
        emit_trap_branch(builder_.CreateICmpUGE(index, builder_.getInt64(length)), message,
                         KEEL_TRAP_KIND_BOUNDS_OUT_OF_RANGE);
        return builder_.CreateInBoundsGEP(array_type, base,
            {builder_.getInt64(0), index}, "array.element");
    }

    llvm::Value* emit_array_lit(const ir::IrCall& call, kir::SemTypeId type) {
        const auto* array = tp_.fixed_array(type);
        if (!array || call.args.size() != array->length) return nullptr;
        auto* array_type = llvm_type(type);
        auto* element_type = llvm_type(array->element);
        if (call.args.empty()) return llvm::Constant::getNullValue(array_type);
        std::vector<llvm::Value*> values;
        values.reserve(call.args.size());
        bool constant = true;
        for (const auto& argument : call.args) {
            auto* value = emit_expr(*argument);
            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            value = coerce_value(value, argument->type, array->element);
            constant = constant && llvm::isa<llvm::Constant>(value);
            values.push_back(value);
        }
        if (constant) {
            std::vector<llvm::Constant*> elements;
            elements.reserve(values.size());
            for (auto* value : values) elements.push_back(llvm::cast<llvm::Constant>(value));
            return llvm::ConstantArray::get(llvm::cast<llvm::ArrayType>(array_type), elements);
        }
        auto* slot = create_entry_alloca(array_type, "array.lit");
        const auto alignment = natural_alignment(element_type);
        for (size_t i = 0; i < values.size(); ++i) {
            builder_.CreateAlignedStore(values[i],
                builder_.CreateInBoundsGEP(array_type, slot, {builder_.getInt64(0), builder_.getInt64(i)}),
                alignment);
        }
        return builder_.CreateAlignedLoad(array_type, slot, natural_alignment(array_type));
    }

    llvm::Value* emit_array_repeat(const ir::IrCall& call, kir::SemTypeId type) {
        const auto* array = tp_.fixed_array(type);
        if (!array || call.args.size() != 1) return nullptr;
        auto* array_type = llvm_type(type);
        auto* element_type = llvm_type(array->element);
        auto* value = emit_expr(*call.args.front());
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        value = coerce_value(value, call.args.front()->type, array->element);
        if (array->length == 0) return llvm::Constant::getNullValue(array_type);
        if (auto* constant = llvm::dyn_cast<llvm::Constant>(value)) {
            if (constant->isNullValue()) {
                auto* slot = create_entry_alloca(array_type, "array.repeat");
                builder_.CreateMemSet(slot, builder_.getInt8(0),
                    intptr(llvm_mod_->getDataLayout().getTypeAllocSize(array_type).getFixedValue()),
                    natural_alignment(array_type));
                return builder_.CreateAlignedLoad(array_type, slot, natural_alignment(array_type));
            }
            std::vector<llvm::Constant*> elements(array->length, constant);
            return llvm::ConstantArray::get(llvm::cast<llvm::ArrayType>(array_type), elements);
        }
        auto* slot = create_entry_alloca(array_type, "array.repeat");
        auto* entry = builder_.GetInsertBlock();
        auto* loop = llvm::BasicBlock::Create(ctx_, "array.repeat.loop", cur_llvm_fn_);
        auto* done = llvm::BasicBlock::Create(ctx_, "array.repeat.done", cur_llvm_fn_);
        builder_.CreateBr(loop);
        builder_.SetInsertPoint(loop);
        auto* index = builder_.CreatePHI(i64_ty(), 2, "array.repeat.index");
        index->addIncoming(builder_.getInt64(0), entry);
        auto* address = builder_.CreateInBoundsGEP(array_type, slot,
            {builder_.getInt64(0), index});
        builder_.CreateAlignedStore(value, address, natural_alignment(element_type));
        auto* next = builder_.CreateAdd(index, builder_.getInt64(1));
        index->addIncoming(next, loop);
        builder_.CreateCondBr(builder_.CreateICmpULT(next, builder_.getInt64(array->length)), loop, done);
        builder_.SetInsertPoint(done);
        return builder_.CreateAlignedLoad(array_type, slot, natural_alignment(array_type));
    }

    llvm::Value* emit_array_get(const ir::IrCall& call, kir::SemTypeId result) {
        if (call.args.size() != 2) return nullptr;
        const auto* array = tp_.fixed_array(call.args[0]->type);
        if (!array) return nullptr;
        auto* address = emit_array_base_pointer(*call.args[0], /*writable=*/false);
        if (!address) return nullptr;
        auto* index = emit_expr(*call.args[1]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        auto* element = checked_array_element(llvm_type(call.args[0]->type), address, index,
            array->length, "fixed array index is out of bounds");
        return builder_.CreateAlignedLoad(llvm_type(result), element,
            place_alignment(*call.args[0], llvm_type(array->element)));
    }

    llvm::Value* emit_array_with(const ir::IrCall& call, kir::SemTypeId type) {
        const auto* array = tp_.fixed_array(type);
        if (!array || call.args.size() != 3) return nullptr;
        auto* array_type = llvm_type(type);
        auto* slot = create_entry_alloca(array_type, "array.with");
        auto* base = emit_expr(*call.args[0]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        builder_.CreateStore(base, slot);
        auto* index = emit_expr(*call.args[1]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        auto* address = checked_array_element(array_type, slot, index, array->length,
            "fixed array index is out of bounds");
        auto* value = emit_expr(*call.args[2]);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        builder_.CreateAlignedStore(
            coerce_value(value, call.args[2]->type, array->element), address,
            natural_alignment(llvm_type(array->element)));
        return builder_.CreateAlignedLoad(array_type, slot, natural_alignment(array_type));
    }

    void emit_array_set(const ir::IrCall& call) {
        if (call.args.size() != 3) return;
        const auto* array = tp_.fixed_array(call.args[0]->type);
        if (!array) return;
        auto* base = emit_array_base_pointer(*call.args[0], /*writable=*/true);
        if (!base) return;
        auto* index = emit_expr(*call.args[1]);
        if (builder_.GetInsertBlock()->hasTerminator()) return;
        auto* address = checked_array_element(llvm_type(call.args[0]->type), base, index,
            array->length, "fixed array index is out of bounds");
        auto* value = emit_expr(*call.args[2]);
        if (builder_.GetInsertBlock()->hasTerminator()) return;
        builder_.CreateAlignedStore(
            coerce_value(value, call.args[2]->type, array->element), address,
            place_alignment(*call.args[0], llvm_type(array->element)));
    }

    llvm::Value* emit_heap_box(const ir::IrHeapBox& box, kir::SemTypeId type) {
        using Operation = ir::IrHeapBox::Operation;
        auto* value = emit_expr(*box.operand);
        if (!value || builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        if (box.operation == Operation::Allocate) {
            auto* pointer = heap_allocate(value->getType());
            auto* ready = llvm::BasicBlock::Create(ctx_, "box.ready", cur_llvm_fn_);
            auto* done = llvm::BasicBlock::Create(ctx_, "box.done", cur_llvm_fn_);
            builder_.CreateCondBr(builder_.CreateIsNull(pointer), done, ready);
            builder_.SetInsertPoint(ready);
            builder_.CreateAlignedStore(value, pointer, llvm::Align(1));
            builder_.CreateBr(done);
            builder_.SetInsertPoint(done);
            return builder_.CreatePtrToInt(pointer, i64_ty());
        }
        auto* pointer = builder_.CreateIntToPtr(value, ptr_ty());
        if (box.operation == Operation::Load)
            return builder_.CreateAlignedLoad(llvm_type(type), pointer, llvm::Align(1));
        builder_.CreateCall(heap_deallocator(), {pointer});
        return nullptr;
    }

    llvm::Function* spawn_trampoline(const ir::IrSpawnClosure& spawn, llvm::StructType* layout) {
        auto* body = fn_map_.at(spawn.target);
        const auto name = spawn.environment ? spawn.target :
            std::string(spawn.scoped ? "__keel_scope_trampoline_" : "__keel_spawn_trampoline_") +
            spawn.target.substr(spawn.target.find_last_of('_') + 1);
        if (const auto existing = spawn_trampolines_.find(body); existing != spawn_trampolines_.end())
            return existing->second;
        std::vector<llvm::Type*> parameters(spawn.scoped ? 3 : 1, ptr_ty());
        auto* type = llvm::FunctionType::get(spawn.scoped ? static_cast<llvm::Type*>(i32_ty()) : void_ty(),
                                             parameters, false);
        auto* trampoline = llvm::Function::Create(type, llvm::Function::InternalLinkage, name, llvm_mod_.get());
        spawn_trampolines_.emplace(body, trampoline);
        llvm::IRBuilder<> build(llvm::BasicBlock::Create(ctx_, "entry", trampoline));
        auto* environment = trampoline->getArg(spawn.scoped ? 1 : 0);
        environment->setName("raw_env");
        std::vector<llvm::Value*> args;
        if (spawn.environment) {
            for (auto& arg : trampoline->args()) args.push_back(build.CreatePtrToInt(&arg, i64_ty()));
            auto* result = build.CreateCall(body, args);
            if (spawn.scoped) build.CreateRet(result);
            else build.CreateRetVoid();
            return trampoline;
        }
        for (unsigned i = 0; i < layout->getNumElements(); ++i) {
            auto* field = build.CreateStructGEP(layout, environment, i);
            args.push_back(build.CreateAlignedLoad(layout->getElementType(i), field,
                natural_alignment(layout->getElementType(i))));
        }
        build.CreateCall(body, args);
        build.CreateCall(heap_deallocator(), {environment});
        if (spawn.scoped) build.CreateRet(build.getInt32(0));
        else build.CreateRetVoid();
        return trampoline;
    }

    llvm::Value* emit_spawn(const ir::IrSpawnClosure& spawn) {
        auto* handle = emit_expr(*spawn.handle);
        if (!handle || builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        const auto call = [&](llvm::Function* trampoline, llvm::Value* env) -> llvm::Value* {
            if (spawn.scoped) {
                auto callee = llvm_mod_->getOrInsertFunction("keel_vscope_spawn", i32_ty(), ptr_ty(), ptr_ty(), ptr_ty());
                auto* scope = builder_.CreateIntToPtr(handle, ptr_ty());
                return builder_.CreateZExt(builder_.CreateCall(callee, {scope, trampoline, env}), i64_ty());
            }
            auto callee = llvm_mod_->getOrInsertFunction("keel_vthread_spawn_native", i64_ty(), i64_ty(), ptr_ty(), ptr_ty());
            return builder_.CreateCall(callee, {handle, trampoline, env});
        };
        if (spawn.environment) {
            auto* value = emit_expr(*spawn.environment);
            if (!value || builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            return call(spawn_trampoline(spawn, nullptr), builder_.CreateIntToPtr(value, ptr_ty()));
        }
        std::vector<llvm::Value*> values;
        std::vector<llvm::Type*> types;
        for (const auto& capture : spawn.captures) {
            auto* value = emit_expr(*capture);
            if (!value || builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            values.push_back(value);
            types.push_back(value->getType());
        }
        auto* layout = llvm::StructType::get(ctx_, types);
        auto* trampoline = spawn_trampoline(spawn, layout);
        auto* env = heap_allocate(layout);
        auto* allocation = builder_.GetInsertBlock();
        auto* ready = llvm::BasicBlock::Create(ctx_, "spawn.ready", cur_llvm_fn_);
        auto* failed = llvm::BasicBlock::Create(ctx_, "spawn.failed", cur_llvm_fn_);
        auto* done = llvm::BasicBlock::Create(ctx_, "spawn.done", cur_llvm_fn_);
        builder_.CreateCondBr(builder_.CreateIsNull(env), done, ready);
        builder_.SetInsertPoint(ready);
        for (unsigned i = 0; i < values.size(); ++i)
            builder_.CreateAlignedStore(values[i], builder_.CreateStructGEP(layout, env, i),
                natural_alignment(values[i]->getType()));
        auto* status = call(trampoline, env);
        auto* admitted = builder_.GetInsertBlock();
        builder_.CreateCondBr(builder_.CreateICmpEQ(status, builder_.getInt64(0)), done, failed);
        builder_.SetInsertPoint(failed);
        builder_.CreateCall(heap_deallocator(), {env});
        builder_.CreateBr(done);
        builder_.SetInsertPoint(done);
        auto* result = builder_.CreatePHI(i64_ty(), 3);
        result->addIncoming(builder_.getInt64(1), allocation);  // KEEL_SPAWN_OVERLOADED
        result->addIncoming(status, admitted);
        result->addIncoming(status, failed);
        return result;
    }

    bool channel_boxed(llvm::Type* layout) const {
        return llvm_mod_->getDataLayout().getTypeAllocSize(layout).getFixedValue() > 8;
    }

    llvm::Value* pack_channel_slot(llvm::Value* value) {
        auto* layout = value->getType();
        if (channel_boxed(layout)) {
            auto* box = heap_allocate(layout);
            emit_trap_branch(builder_.CreateIsNull(box), "cannot allocate channel payload");
            builder_.CreateAlignedStore(value, box, llvm::Align(1));
            return builder_.CreatePtrToInt(box, i64_ty());
        }
        if (layout->isPointerTy()) return builder_.CreatePtrToInt(value, i64_ty());
        if (layout->isIntegerTy()) return builder_.CreateZExtOrTrunc(value, i64_ty());
        if (layout->isFloatingPointTy()) {
            auto* bits = llvm::IntegerType::get(ctx_, layout->getPrimitiveSizeInBits().getFixedValue());
            return builder_.CreateZExtOrTrunc(builder_.CreateBitCast(value, bits), i64_ty());
        }
        auto* slot = create_entry_alloca(i64_ty(), "channel.direct");
        builder_.CreateStore(builder_.getInt64(0), slot);
        builder_.CreateAlignedStore(value, slot, llvm::Align(1));
        return builder_.CreateLoad(i64_ty(), slot);
    }

    llvm::Value* unpack_channel_slot(llvm::Value* slot, llvm::Type* layout) {
        if (channel_boxed(layout)) {
            auto* box = builder_.CreateIntToPtr(slot, ptr_ty());
            auto* value = builder_.CreateAlignedLoad(layout, box, llvm::Align(1));
            builder_.CreateCall(heap_deallocator(), {box});
            return value;
        }
        if (layout->isPointerTy()) return builder_.CreateIntToPtr(slot, ptr_ty());
        if (layout->isIntegerTy()) return builder_.CreateTruncOrBitCast(slot, layout);
        if (layout->isFloatingPointTy()) {
            auto* bits = llvm::IntegerType::get(ctx_, layout->getPrimitiveSizeInBits().getFixedValue());
            return builder_.CreateBitCast(builder_.CreateTruncOrBitCast(slot, bits), layout);
        }
        auto* storage = create_entry_alloca(i64_ty(), "channel.direct");
        builder_.CreateStore(slot, storage);
        return builder_.CreateAlignedLoad(layout, storage, llvm::Align(1));
    }

    void discard_channel_box(llvm::Value* slot) {
        builder_.CreateCall(heap_deallocator(), {builder_.CreateIntToPtr(slot, ptr_ty())});
    }

    llvm::Value* emit_channel_slot(const ir::IrChannelSlot& slot) {
        using Operation = ir::IrChannelSlot::Operation;
        auto* value = emit_expr(*slot.operand);
        if (!value || builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        if (slot.operation == Operation::Pack)
            return pack_channel_slot(coerce_value(value, slot.operand->type, slot.element));
        auto* layout = llvm_type(slot.element);
        if (slot.operation == Operation::Unpack) return unpack_channel_slot(value, layout);
        if (channel_boxed(layout)) discard_channel_box(value);
        return nullptr;
    }

    llvm::Value* select_delay_ns(llvm::Value* delay, kir::SemTypeId type) {
        constexpr int64_t ns_per_ms = 1'000'000;
        auto* wide = llvm::Type::getInt128Ty(ctx_);
        const bool signed_delay = tp_.is_signed_int(type);
        delay = builder_.CreateIntCast(delay, wide, signed_delay);
        auto* zero = llvm::ConstantInt::get(wide, 0);
        auto* limit = llvm::ConstantInt::get(wide, std::numeric_limits<int64_t>::max() / ns_per_ms);
        auto* over = signed_delay ? builder_.CreateICmpSGT(delay, limit) : builder_.CreateICmpUGT(delay, limit);
        if (signed_delay)
            delay = builder_.CreateSelect(builder_.CreateICmpSLT(delay, zero), zero, delay);
        delay = builder_.CreateSelect(over, limit, delay);
        return builder_.CreateMul(builder_.CreateTrunc(delay, i64_ty()), builder_.getInt64(ns_per_ms));
    }

    void emit_select_recv_impl(llvm::Value* selection, llvm::Value* received, llvm::Value* status,
                               const std::string& name, kir::SemTypeId type) {
        const auto& result = std::get<kir::ResultTypeSem>(tp_.get(type).kind);
        const auto error_type = result.err;
        auto* result_layout = llvm_type(type);
        auto* error_layout = llvm::cast<llvm::StructType>(llvm_type(error_type));
        auto* slot = create_entry_alloca(result_layout, name);
        scopes_.back()[name] = {slot, type};

        auto* ok = builder_.CreateICmpEQ(status, builder_.getInt64(1));
        builder_.CreateStore(llvm::Constant::getNullValue(result_layout), slot);
        builder_.CreateStore(ok, builder_.CreateStructGEP(result_layout, slot, 0));
        auto* success = llvm::BasicBlock::Create(ctx_, "select.recv.ok", cur_llvm_fn_);
        auto* failure = llvm::BasicBlock::Create(ctx_, "select.recv.err", cur_llvm_fn_);
        auto* done = llvm::BasicBlock::Create(ctx_, "select.recv.done", cur_llvm_fn_);
        builder_.CreateCondBr(ok, success, failure);

        builder_.SetInsertPoint(success);
        auto* value = received ? received : builder_.CreateCall(fn_map_.at("keel_abi_select_value"), {selection});
        builder_.CreateStore(unpack_channel_slot(value, llvm_type(result.ok)),
                             builder_.CreateStructGEP(result_layout, slot, 1));
        builder_.CreateBr(done);

        builder_.SetInsertPoint(failure);
        const auto& variants = std::get<kir::EnumTypeSem>(tp_.get(error_type).kind).variants;
        const auto tag = [&](std::string_view name) {
            const auto found = std::ranges::find(variants, name, &kir::EnumVariantSem::name);
            return llvm::ConstantInt::get(error_layout->getElementType(0), found - variants.begin());
        };
        llvm::Value* error = tag("Other");
        for (const auto& [code, variant] : {std::pair{2, "Canceled"}, {3, "TimedOut"}, {4, "Closed"}}) {
            error = builder_.CreateSelect(builder_.CreateICmpEQ(status, builder_.getInt64(code)), tag(variant), error);
        }
        auto* error_slot = builder_.CreateStructGEP(result_layout, slot, 2);
        builder_.CreateStore(error, builder_.CreateStructGEP(error_layout, error_slot, 0));
        builder_.CreateBr(done);
        builder_.SetInsertPoint(done);
    }

    void emit_select_recv(llvm::Value* selection, llvm::Value* status, const std::string& name, kir::SemTypeId type) {
        emit_select_recv_impl(selection, nullptr, status, name, type);
    }

    llvm::Value* emit_select_inline(const ir::IrSelect& select, kir::SemTypeId type) {
        using Kind = ir::IrSelectArm::Kind;
        const auto call = [&](const char* name, llvm::ArrayRef<llvm::Value*> args) {
            return builder_.CreateCall(fn_map_.at(name), args);
        };

        // Evaluate every operand before allocating scratch storage. An operand
        // can exit the enclosing function through try or return.
        std::vector<std::vector<llvm::Value*>> operands;
        for (const auto& arm : select.arms) {
            auto& values = operands.emplace_back();
            if (arm.operand) {
                auto* value = emit_expr(*arm.operand);
                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                values.push_back(arm.kind == Kind::Tick ? select_delay_ns(value, arm.operand->type) : value);
            }
            if (arm.payload) {
                auto* payload = emit_expr(*arm.payload);
                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                values.push_back(payload);
            }
        }

        auto* arm_layout = llvm::StructType::get(ctx_, {i64_ty(), i64_ty(), i64_ty()});
        auto* arms = create_entry_alloca(llvm::ArrayType::get(arm_layout, select.arms.size()), "select.arms");
        auto* value_slot = create_entry_alloca(i64_ty(), "select.value");
        auto* status_slot = create_entry_alloca(i64_ty(), "select.status");
        builder_.CreateStore(builder_.getInt64(0), value_slot);
        builder_.CreateStore(builder_.getInt64(6), status_slot);  // KEEL_SYNC_WAIT_INIT_FAILED

        std::vector<std::pair<size_t, llvm::Value*>> boxed_sends;
        for (size_t i = 0; i < select.arms.size(); ++i) {
            const auto& arm = select.arms[i];
            int64_t kind = 3;  // KEEL_SELECT_CANCEL
            llvm::Value* arg0 = builder_.getInt64(0);
            llvm::Value* arg1 = builder_.getInt64(0);
            switch (arm.kind) {
                case Kind::Recv:
                    kind = 0;  // KEEL_SELECT_RECV
                    arg0 = operands[i][0];
                    break;
                case Kind::Send: {
                    kind = 1;  // KEEL_SELECT_SEND
                    arg0 = operands[i][0];
                    auto* payload = coerce_value(operands[i][1], arm.payload->type, arm.element);
                    arg1 = pack_channel_slot(payload);
                    if (channel_boxed(payload->getType())) boxed_sends.emplace_back(i, arg1);
                    break;
                }
                case Kind::Tick:
                    kind = 4;  // KEEL_SELECT_DEADLINE
                    arg0 = operands[i][0];
                    break;
                case Kind::Canceled:
                    break;
            }
            auto* arm_ptr = builder_.CreateInBoundsGEP(
                llvm::ArrayType::get(arm_layout, select.arms.size()), arms,
                {builder_.getInt64(0), builder_.getInt64(i)});
            builder_.CreateStore(builder_.getInt64(kind), builder_.CreateStructGEP(arm_layout, arm_ptr, 0));
            builder_.CreateStore(arg0, builder_.CreateStructGEP(arm_layout, arm_ptr, 1));
            builder_.CreateStore(arg1, builder_.CreateStructGEP(arm_layout, arm_ptr, 2));
        }

        auto* winner = call("keel_abi_select_wait_inline_ex",
            {arms, builder_.getInt64(select.arms.size()), value_slot, status_slot});
        auto* status = builder_.CreateLoad(i64_ty(), status_slot);
        auto* value = builder_.CreateLoad(i64_ty(), value_slot);
        auto* success = builder_.CreateICmpEQ(status, builder_.getInt64(1));
        for (const auto& [index, payload] : boxed_sends) {
            auto* sent = builder_.CreateAnd(success, builder_.CreateICmpEQ(winner, builder_.getInt64(index)));
            discard_channel_box(builder_.CreateSelect(sent, builder_.getInt64(0), payload));
        }

        auto* layout = llvm_type(type);
        auto* slot = layout->isVoidTy() ? nullptr : create_entry_alloca(layout, "select.result");
        auto* failure = llvm::BasicBlock::Create(ctx_, "select.failed", cur_llvm_fn_);
        auto* done = llvm::BasicBlock::Create(ctx_, "select.done", cur_llvm_fn_);
        auto* dispatch = builder_.CreateSwitch(winner, failure, select.arms.size());
        builder_.SetInsertPoint(failure);
        builder_.CreateCall(platform_function("keel_trap", void_ty(), {ptr_ty()}),
                            {builder_.CreateGlobalString("select completed without a matching arm")});
        builder_.CreateUnreachable();
        for (size_t i = 0; i < select.arms.size(); ++i) {
            const auto& arm = select.arms[i];
            auto* entry = llvm::BasicBlock::Create(ctx_, "select.arm", cur_llvm_fn_);
            dispatch->addCase(builder_.getInt64(i), entry);
            builder_.SetInsertPoint(entry);
            push_scope();
            if (arm.kind == Kind::Recv) {
                if (!arm.binder.empty() && arm.binder != "_") {
                    emit_select_recv_impl(nullptr, value, status, arm.binder, arm.recv_type);
                } else if (channel_boxed(llvm_type(arm.element))) {
                    discard_channel_box(builder_.CreateSelect(success, value, builder_.getInt64(0)));
                }
            }
            auto* arm_value = emit_expr(*arm.body);
            if (!builder_.GetInsertBlock()->hasTerminator()) {
                if (slot && arm_value)
                    builder_.CreateStore(coerce_value(arm_value, arm.body->type, type), slot);
                builder_.CreateBr(done);
            }
            pop_scope();
        }
        builder_.SetInsertPoint(done);
        return slot ? builder_.CreateLoad(layout, slot) : nullptr;
    }

    llvm::Value* emit_select(const ir::IrSelect& select, kir::SemTypeId type) {
        if (!select.arms.empty() && select.arms.size() <= 16) return emit_select_inline(select, type);
        using Kind = ir::IrSelectArm::Kind;
        const auto call = [&](const char* name, llvm::ArrayRef<llvm::Value*> args) {
            return builder_.CreateCall(fn_map_.at(name), args);
        };

        // Evaluate all operands before acquiring scratch storage. An operand
        // can return from the enclosing function through try or return.
        std::vector<std::vector<llvm::Value*>> operands;
        for (const auto& arm : select.arms) {
            auto& values = operands.emplace_back();
            if (arm.operand) {
                auto* value = emit_expr(*arm.operand);
                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                values.push_back(arm.kind == Kind::Tick ? select_delay_ns(value, arm.operand->type) : value);
            }
            if (arm.payload) {
                auto* payload = emit_expr(*arm.payload);
                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                values.push_back(payload);
            }
        }

        auto* selection = call("keel_abi_select_create", {builder_.getInt64(select.arms.size())});
        emit_trap_branch(builder_.CreateICmpEQ(selection, builder_.getInt64(0)), "cannot allocate select");
        std::vector<std::pair<size_t, llvm::Value*>> boxed_sends;
        for (size_t i = 0; i < select.arms.size(); ++i) {
            const auto& arm = select.arms[i];
            std::vector<llvm::Value*> args{selection, builder_.getInt64(i)};
            args.insert(args.end(), operands[i].begin(), operands[i].end());
            switch (arm.kind) {
                case Kind::Recv: call("keel_abi_select_set_recv", args); break;
                case Kind::Send: {
                    auto* payload = coerce_value(args.back(), arm.payload->type, arm.element);
                    args.back() = pack_channel_slot(payload);
                    if (channel_boxed(payload->getType())) boxed_sends.emplace_back(i, args.back());
                    call("keel_abi_select_set_send", args);
                    break;
                }
                case Kind::Tick: call("keel_abi_select_set_tick", args); break;
                case Kind::Canceled: call("keel_abi_select_set_canceled", args); break;
            }
        }
        auto* winner = call("keel_abi_select_wait", {selection});
        auto* status = call("keel_abi_select_status", {selection});
        auto* success = builder_.CreateICmpEQ(status, builder_.getInt64(1));
        for (const auto& [index, payload] : boxed_sends) {
            auto* sent = builder_.CreateAnd(success, builder_.CreateICmpEQ(winner, builder_.getInt64(index)));
            discard_channel_box(builder_.CreateSelect(sent, builder_.getInt64(0), payload));
        }
        auto* layout = llvm_type(type);
        auto* slot = layout->isVoidTy() ? nullptr : create_entry_alloca(layout, "select.result");
        auto* failure = llvm::BasicBlock::Create(ctx_, "select.failed", cur_llvm_fn_);
        auto* done = llvm::BasicBlock::Create(ctx_, "select.done", cur_llvm_fn_);
        auto* dispatch = builder_.CreateSwitch(winner, failure, select.arms.size());
        builder_.SetInsertPoint(failure);
        call("keel_abi_select_destroy", {selection});
        builder_.CreateCall(platform_function("keel_trap", void_ty(), {ptr_ty()}),
                            {builder_.CreateGlobalString("select completed without a matching arm")});
        builder_.CreateUnreachable();
        for (size_t i = 0; i < select.arms.size(); ++i) {
            const auto& arm = select.arms[i];
            auto* entry = llvm::BasicBlock::Create(ctx_, "select.arm", cur_llvm_fn_);
            dispatch->addCase(builder_.getInt64(i), entry);
            builder_.SetInsertPoint(entry);
            push_scope();
            if (arm.kind == Kind::Recv) {
                if (!arm.binder.empty() && arm.binder != "_") {
                    emit_select_recv(selection, status, arm.binder, arm.recv_type);
                } else if (channel_boxed(llvm_type(arm.element))) {
                    auto* value = call("keel_abi_select_value", {selection});
                    discard_channel_box(builder_.CreateSelect(success, value, builder_.getInt64(0)));
                }
            }
            call("keel_abi_select_destroy", {selection});
            auto* value = emit_expr(*arm.body);
            if (!builder_.GetInsertBlock()->hasTerminator()) {
                if (slot && value) builder_.CreateStore(coerce_value(value, arm.body->type, type), slot);
                builder_.CreateBr(done);
            }
            pop_scope();
        }
        builder_.SetInsertPoint(done);
        return slot ? builder_.CreateLoad(layout, slot) : nullptr;
    }

#include "llvm_evacuate.inc"

    llvm::Value* emit_island_activation(const ir::IrWithExpr& expression, kir::SemTypeId type) {
        const auto& island = expression.island;
        auto* handle = emit_expr(*expression.island_handle);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        llvm::Value* unpin = nullptr;
        if (island.pin) {
            // The slot belongs to the logical execution record across migration.
            auto* fiber = builder_.CreatePtrToInt(island_runtime("keel_current_frame_slot", ptr_ty(), {}), i64_ty());
            island_runtime("keel_island_pin_mut", void_ty(), {handle, fiber});
            unpin = push_island_unpin(handle, fiber);
        }
        if (expression.save_evacuation_destination)
            evacuation_destinations_.push_back(island_runtime("keel_mem_current", ptr_ty(), {}));
        std::optional<Evidence> manager;
        if (island.push_manager) manager = push_evidence(0, "mem", island_manager(handle));

        auto* exit = llvm::BasicBlock::Create(ctx_, "activation.exit", cur_llvm_fn_);
        auto* result = type == tp_.void_type() ? nullptr : create_entry_alloca(llvm_type(type), "activation.result");
        const auto previous = std::exchange(activation_return_, ActivationReturn{exit, result});
        const auto previous_type = std::exchange(cur_fn_ret_, type);
        push_scope();
        if (island.binder != "_") {
            auto* root = island_runtime("keel_island_get_root", ptr_ty(), {handle});
            root->addRetAttr(llvm::Attribute::NonNull);
            auto* slot = create_entry_alloca(ptr_ty(), island.binder);
            builder_.CreateStore(root, slot);
            scopes_.back()[island.binder] = {slot, island.root_type};
        }
        emit_stmts(expression.body_stmts);
        if (!builder_.GetInsertBlock()->hasTerminator()) {
            auto* tail = expression.body_tail ? emit_expr(*expression.body_tail) : nullptr;
            if (!builder_.GetInsertBlock()->hasTerminator()) {
                if (result) {
                    tail = tail ? coerce_value(tail, expression.body_tail->type, type)
                                : llvm::Constant::getNullValue(llvm_type(type));
                }
                emit_return(tail);
            }
        }
        pop_scope();
        if (expression.save_evacuation_destination) evacuation_destinations_.pop_back();
        activation_return_ = previous;
        cur_fn_ret_ = previous_type;

        builder_.SetInsertPoint(exit);
        if (manager) pop_evidence(*manager);
        if (unpin) {
            auto* previous = builder_.CreateLoad(ptr_ty(), builder_.CreateStructGEP(cleanup_layout(), unpin, 0));
            island_runtime("keel_cleanup_unwind_to", void_ty(), {previous, builder_.getInt32(KEEL_CLEANUP_NORMAL)});
        }
        return result ? builder_.CreateLoad(llvm_type(type), result) : nullptr;
    }

    llvm::Value* emit_expr(const ir::IrExpr& expr) {
        return std::visit(
            [&](const auto& e) -> llvm::Value* {
                using T = std::decay_t<decltype(e)>;
                if constexpr (std::is_same_v<T, ir::IrIntLit>) {
                    llvm::Type* it = llvm_type(expr.type);
                    return llvm::ConstantInt::get(it->isIntegerTy() ? it : static_cast<llvm::Type*>(i64_ty()),
                                                  static_cast<uint64_t>(e.value), !tp_.is_unsigned_int(expr.type),
                                                  /*ImplicitTrunc=*/true);
                } else if constexpr (std::is_same_v<T, ir::IrFloatLit>) {
                    llvm::Type* ft = llvm_type(expr.type);
                    return llvm::ConstantFP::get(ft->isFloatingPointTy() ? ft : f64_ty(), e.value);
                } else if constexpr (std::is_same_v<T, ir::IrStringLit>) {
                    return string_literal(e.value);
                } else if constexpr (std::is_same_v<T, ir::IrBoolLit>) {
                    return llvm::ConstantInt::get(i1_ty(), e.value ? 1 : 0);
                } else if constexpr (std::is_same_v<T, ir::IrVoidLit>) {
                    return nullptr;
                } else if constexpr (std::is_same_v<T, ir::IrSizeOf>) {
                    auto* subject = llvm_type(e.subject);
                    const auto size = subject->isSized() ? llvm_mod_->getDataLayout().getTypeAllocSize(subject).getFixedValue() : 0;
                    return llvm::ConstantInt::get(i64_ty(), size);
                } else if constexpr (std::is_same_v<T, ir::IrVar>) {
                    if (auto* found = lookup_var(e.name)) {
                        return managed_load(found->second, found->first,
                                            place_alignment(expr, llvm_type(found->second)), e.name);
                    }
                    return llvm::Constant::getNullValue(llvm_type(expr.type));
                } else if constexpr (std::is_same_v<T, ir::IrTemplate>) {
                    return emit_template(e);
                } else if constexpr (std::is_same_v<T, ir::IrSliceLit>) {
                    return emit_slice(e, expr.type);
                } else if constexpr (std::is_same_v<T, ir::IrSliceLen>) {
                    auto* value = emit_expr(*e.base);
                    if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                    auto* length_type = llvm::cast<llvm::IntegerType>(llvm_type(expr.type));
                    if (const auto* array = tp_.fixed_array(e.base->type))
                        return llvm::ConstantInt::get(length_type, array->length);
                    return builder_.CreateZExtOrTrunc(slice_value(value, e.base->type).length, length_type);
                } else if constexpr (std::is_same_v<T, ir::IrSliceByte>) {
                    auto* address = slice_element_address(e, /*read_only=*/true);
                    return address ? builder_.CreateAlignedLoad(llvm_type(expr.type), address,
                        place_alignment(expr, llvm_type(expr.type))) : nullptr;
                } else if constexpr (std::is_same_v<T, ir::IrSliceSub>) {
                    auto* base = emit_expr(*e.base);
                    if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                    const auto slice = slice_value(base, e.base->type);
                    auto* start = emit_expr(*e.start);
                    if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                    auto* end = emit_expr(*e.end);
                    if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                    auto* length = checked_slice_length(start, end, slice.length);
                    return slice_pair(llvm_type(expr.type),
                        builder_.CreateGEP(slice_element(e.base->type), slice.data, start), length);
                } else if constexpr (std::is_same_v<T, ir::IrNew>) {
                    llvm::Value* manager = e.manager ? manager_handle(*e.manager)
                        : llvm::ConstantPointerNull::get(ptr_ty());
                    llvm::Value* init_val = emit_expr(*e.init);
                    llvm::Type* inner_ty = llvm_type(e.init->type);
                    llvm::Value* heap_ptr = allocate_storage(inner_ty, manager);
                    builder_.CreateStore(init_val, heap_ptr);
                    return heap_ptr;
                } else if constexpr (std::is_same_v<T, ir::IrEvacuate>) {
                    return emit_evacuate(e);
                } else if constexpr (std::is_same_v<T, ir::IrIntOp>) {
                    return emit_intop(e, expr.type);
                } else if constexpr (std::is_same_v<T, ir::IrEnumLit>) {
                    llvm::Type* et = llvm_type(expr.type);
                    auto* slot = create_entry_alloca(et, "enum_val");
                    builder_.CreateStore(llvm::Constant::getNullValue(et), slot);
                    auto* tag_type = llvm::cast<llvm::IntegerType>(llvm::cast<llvm::StructType>(et)->getElementType(0));
                    builder_.CreateStore(llvm::ConstantInt::get(tag_type, e.tag),
                                         builder_.CreateStructGEP(et, slot, 0));
                    if (!e.payload.empty()) {
                        llvm::Value* payload_ptr = builder_.CreateStructGEP(et, slot, 1);
                        uint64_t off = 0;
                        for (const auto& pe : e.payload) {
                            llvm::Value* pv = emit_expr(*pe);
                            llvm::Value* gep = builder_.CreateInBoundsGEP(
                                i8_ty(), payload_ptr, llvm::ConstantInt::get(i64_ty(), off));
                            builder_.CreateAlignedStore(pv, gep, llvm::Align(1));
                            off += enum_payload_slot_size(pv->getType());
                        }
                    }
                    return builder_.CreateLoad(et, slot);
                } else if constexpr (std::is_same_v<T, ir::IrWidenError>) {
                    llvm::Value* inner = emit_expr(*e.inner);
                    return pack_error_union(expr.type, e.member_index, inner);
                } else if constexpr (std::is_same_v<T, ir::IrDisarm>) {
                    auto* value = emit_expr(*e.value);
                    disarm_cleanup(e.cleanup);
                    return value;
                } else if constexpr (std::is_same_v<T, ir::IrUnary>) {
                    llvm::Value* v = emit_expr(*e.operand);
                    if (e.op == TokenKind::Star)
                        return managed_load(expr.type, v, natural_alignment(llvm_type(expr.type)));
                    if (e.op == TokenKind::Minus) {
                        if (tp_.is_float_type(expr.type)) return builder_.CreateFNeg(v);
                        if (tp_.is_signed_int(expr.type)) {
                            return emit_overflow_op(llvm::Intrinsic::ssub_with_overflow,
                                                    llvm::ConstantInt::get(v->getType(), 0), v,
                                                    "integer negation overflow");
                        }
                        return builder_.CreateNeg(v);
                    }
                    if (e.op == TokenKind::Bang || e.op == TokenKind::Tilde) return builder_.CreateNot(v);
                    return v;
                } else if constexpr (std::is_same_v<T, ir::IrBinary>) {
                    if (e.op == TokenKind::AmpAmp || e.op == TokenKind::PipePipe) {
                        return emit_logical_binary(e);
                    }
                    llvm::Value* l = emit_expr(*e.lhs);
                    llvm::Value* r = emit_expr(*e.rhs);
                    return emit_binary_op(e.op, l, r, e.lhs->type);
                } else if constexpr (std::is_same_v<T, ir::IrCast>) {
                    return emit_cast(e);
                } else if constexpr (std::is_same_v<T, ir::IrFnAddr>) {
                    return fn_map_.at(runtime_symbol(e.target));
                } else if constexpr (std::is_same_v<T, ir::IrSpawnClosure>) {
                    return emit_spawn(e);
                } else if constexpr (std::is_same_v<T, ir::IrIsolate>) {
                    return emit_isolate(e, expr.type);
                } else if constexpr (std::is_same_v<T, ir::IrHeapBox>) {
                    return emit_heap_box(e, expr.type);
                } else if constexpr (std::is_same_v<T, ir::IrChannelSlot>) {
                    return emit_channel_slot(e);
                } else if constexpr (std::is_same_v<T, ir::IrIndirectCall>) {
                    auto* callee = emit_expr(*e.callee);
                    if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                    const auto& fn = *tp_.function(e.callee->type);
                    std::vector<llvm::Type*> params;
                    std::vector<llvm::Value*> args;
                    for (size_t i = 0; i < e.args.size(); ++i) {
                        params.push_back(llvm_type(fn.params[i]));
                        auto* value = emit_expr(*e.args[i]);
                        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                        args.push_back(coerce_value(value, e.args[i]->type, fn.params[i]));
                    }
                    auto* signature = llvm::FunctionType::get(llvm_type(fn.ret), params, false);
                    auto* call = builder_.CreateCall(signature, callee, args);
                    return signature->getReturnType()->isVoidTy() ? nullptr : call;
                } else if constexpr (std::is_same_v<T, ir::IrCall>) {
                    if (e.callee == "$kir.array.lit") return emit_array_lit(e, expr.type);
                    if (e.callee == "$kir.array.repeat") return emit_array_repeat(e, expr.type);
                    if (e.callee == "$kir.array.get") return emit_array_get(e, expr.type);
                    if (e.callee == "$kir.array.with") return emit_array_with(e, expr.type);
                    if (e.callee == "$kir.array.set") {
                        emit_array_set(e);
                        return nullptr;
                    }
                    if (e.callee == "$kir.closure.make") return emit_closure(e, expr.type);
                    if (e.callee == "$kir.closure.invoke") return invoke_closure(e, expr.type);
                    if (e.callee == "$kir.assert") {
                        auto* cond = emit_expr(*e.args[0]);
                        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                        auto* msg = emit_expr(*e.args[1]);
                        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                        emit_trap_branch(builder_.CreateNot(cond), msg, KEEL_TRAP_KIND_EXPLICIT_PANIC);
                        return nullptr;
                    }
                    if (e.callee == "$kir.array.sub" || e.callee == "$kir.string.sub") return emit_range(e, expr.type);
                    if (e.callee.starts_with("$kir.storage.")) return emit_typed_storage(e, expr.type);
                    if (e.callee == "__keel_likely" || e.callee == "__keel_unlikely") {
                        auto* condition = emit_expr(*e.args.front());
                        if (!condition || builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                        return builder_.CreateIntrinsic(llvm::Intrinsic::expect, {i1_ty()},
                            {condition, builder_.getInt1(e.callee == "__keel_likely")});
                    }
                    const auto target = runtime_symbol(e.callee);
                    if (target == "keel_str_concat") {
                        auto* a = emit_expr(*e.args[0]);
                        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                        auto* b = emit_expr(*e.args[1]);
                        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                        return concat_strings(a, b);
                    }
                    if (target == "$kir.string.evacuate") {
                        auto* value = emit_expr(*e.args[0]);
                        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                        return evacuate_text(value);
                    }
                    llvm::Function* callee = fn_map_[target];
                    if (!callee && (target == "keel_island_freeze" || target == "keel_island_import_frozen" ||
                                    target == "keel_island_adopt")) {
                        llvm::SmallVector<llvm::Value*> args;
                        for (const auto& operand : e.args) {
                            args.push_back(emit_expr(*operand));
                            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                        }
                        return island_runtime(target, ptr_ty(), args);
                    }
                    if (!callee) return nullptr;
                    std::vector<llvm::Value*> args;
                    const auto borrowed = borrowed_functions_.find(callee);
                    for (size_t i = 0; i < e.args.size(); ++i) {
                        const auto& operand = *e.args[i];
                        if (borrowed != borrowed_functions_.end() && i < borrowed->second.size() &&
                            borrowed->second[i] != kir::kInvalidType) {
                            const auto parameter = borrowed->second[i];
                            const bool borrow = e.borrow_args.empty() || (i < e.borrow_args.size() && e.borrow_args[i]);
                            const auto* ref = tp_.heap_ref(operand.type);
                            if (borrow && ref && ref->inner == parameter) {
                                args.push_back(emit_expr(operand));
                                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                                continue;
                            }
                            auto* address = borrow ? emit_lvalue_ptr(operand) : nullptr;
                            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                            if (!address) {
                                auto* value = emit_expr(operand);
                                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                                address = create_entry_alloca(llvm_type(parameter), "mut.argument");
                                builder_.CreateStore(coerce_value(value, operand.type, parameter), address);
                            }
                            args.push_back(address);
                            continue;
                        }
                        llvm::Value* av = emit_expr(operand);
                        // Auto-deref HeapRefSem if method takes value `self`
                        if (i == 0 && tp_.is_heap_ref(e.args[i]->type) &&
                            callee->arg_size() > 0 && !callee->getArg(0)->getType()->isPointerTy()) {
                            kir::SemTypeId inner = std::get<kir::HeapRefSem>(tp_.get(e.args[i]->type).kind).inner;
                            av = builder_.CreateLoad(llvm_type(inner), av);
                        }
                        if (arena_ffi_name(target) && callee->getArg(i)->getType()->isPointerTy() &&
                            av->getType()->isIntegerTy()) av = builder_.CreateIntToPtr(av, ptr_ty());
                        if (target == "keel_cleanup_push" && i == 2 && tp_.function(operand.type) &&
                            callee->getArg(i)->getType() == i64_ty()) {
                            av = builder_.CreatePtrToInt(av, i64_ty());
                        }
                        if (av && av->getType() == german_text_type() && callee->getArg(i)->getType()->isPointerTy())
                            av = string_to_c(av);
                        args.push_back(av);
                    }
                    if (target == "keel_err_mgr_push") {
                        auto* handler = llvm::dyn_cast<llvm::Function>(args.front());
                        if (handler && handler->getName().starts_with("keel_fn_$evidence.legacy.decide.")) {
                            push_legacy_error_evidence(handler, args[1]);
                            return nullptr;
                        }
                    }
                    if (target == "keel_err_mgr_pop" && !legacy_error_evidence_.empty()) {
                        pop_evidence(legacy_error_evidence_.back());
                        legacy_error_evidence_.pop_back();
                        return nullptr;
                    }
                    if (target == "keel_rt_trap_try_call" && !legacy_error_evidence_.empty())
                        args[2] = llvm::ConstantPointerNull::get(ptr_ty());
                    if (const auto* chunk = wasm_chunk(); chunk && chunk->lazy_modules) {
                        const auto it = chunk->lazy_modules->find(target);
                        // Stage-1 KIR supplies the package graph instead of per-call lazy markers.
                        if (it != chunk->lazy_modules->end() && (e.lazy_import || (chunk->stage1_abi &&
                            !it->second.starts_with("keel:" + std::string(current_package_) + "@")))) {
                            const auto require = llvm_mod_->getOrInsertFunction(kWasmRequireChunk, void_ty(), ptr_ty());
                            builder_.CreateCall(require, {builder_.CreateGlobalString(it->second)});
                        }
                    }
                    if (!e.must_tail) {
                        if (auto* math = emit_wasm_math(callee, args)) return math;
                    }
                    llvm::CallInst* ci = builder_.CreateCall(callee, args);
                    if (e.must_tail) ci->setTailCallKind(llvm::CallInst::TCK_MustTail);
                    if (arena_ffi_name(target) && ci->getType()->isPointerTy() && expr.type == tp_.i64_type()) {
                        return builder_.CreatePtrToInt(ci, i64_ty());
                    }
                    return callee->getReturnType()->isVoidTy() ? nullptr : static_cast<llvm::Value*>(ci);
                } else if constexpr (std::is_same_v<T, ir::IrField>) {
                    if (tp_.is_heap_ref(e.base->type)) {
                        kir::SemTypeId inner = std::get<kir::HeapRefSem>(tp_.get(e.base->type).kind).inner;
                        llvm::Value* heap_ptr = emit_expr(*e.base);
                        llvm::Value* gep = field_address(llvm_type(inner), heap_ptr, e.field_index, e.field);
                        return managed_load(expr.type, gep, place_alignment(expr, llvm_type(expr.type)));
                    }
                    llvm::Value* bv = emit_expr(*e.base);
                    return extract_field(bv, e.field_index, e.field);
                } else if constexpr (std::is_same_v<T, ir::IrStructLit>) {
                    if (tp_.fixed_array(expr.type) && e.fields.empty() && !e.spread_base)
                        return llvm::Constant::getNullValue(llvm_type(expr.type));
                    llvm::Type* st = llvm_type(expr.type);
                    auto* slot = e.spread_base ? reusable_struct_slot(*e.spread_base, expr.type) : nullptr;
                    if (!slot) {
                        slot = create_entry_alloca(st, e.struct_name);
                        builder_.CreateStore(e.spread_base ? emit_expr(*e.spread_base)
                                                           : llvm::Constant::getNullValue(st), slot);
                    }
                    const auto& st_sem = std::get<kir::StructTypeSem>(tp_.get(expr.type).kind);
                    for (const auto& f : e.fields) {
                        uint32_t fidx = 0;
                        kir::SemTypeId fty = tp_.i64_type();
                        for (size_t i = 0; i < st_sem.fields.size(); ++i) {
                            if (st_sem.fields[i].name == f.first) {
                                fidx = static_cast<uint32_t>(i);
                                fty = st_sem.fields[i].type;
                                break;
                            }
                        }
                        llvm::Value* fv = emit_expr(*f.second);
                        if (fv) {
                            const auto alignment = st_sem.packed ? llvm::Align(1)
                                                                 : natural_alignment(llvm_type(fty));
                            builder_.CreateAlignedStore(coerce_value(fv, f.second->type, fty),
                                field_address(st, slot, fidx), alignment);
                        }
                    }
                    return builder_.CreateLoad(st, slot);
                } else if constexpr (std::is_same_v<T, ir::IrWrap>) {
                    llvm::Type* wt = llvm_type(expr.type);
                    if (tp_.is_niche_option(expr.type)) {
                        return e.kind == ir::IrWrap::Kind::Some ? emit_expr(*e.value)
                                                               : llvm::Constant::getNullValue(wt);
                    }
                    auto* slot = create_entry_alloca(wt, "wrap");
                    builder_.CreateStore(llvm::Constant::getNullValue(wt), slot);
                    if (e.kind == ir::IrWrap::Kind::Ok) {
                        builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 1), builder_.CreateStructGEP(wt, slot, 0));
                        if (e.value) {
                            const auto& rs = std::get<kir::ResultTypeSem>(tp_.get(expr.type).kind);
                            llvm::Value* v = emit_expr(*e.value);
                            if (v && !tp_.is_unknown(rs.ok) && rs.ok != tp_.void_type()) {
                                builder_.CreateStore(coerce_value(v, e.value->type, rs.ok),
                                                     builder_.CreateStructGEP(wt, slot, 1));
                            }
                        }
                    } else if (e.kind == ir::IrWrap::Kind::Err) {
                        builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 0), builder_.CreateStructGEP(wt, slot, 0));
                        if (e.value) {
                            const auto& rs = std::get<kir::ResultTypeSem>(tp_.get(expr.type).kind);
                            llvm::Value* v = emit_expr(*e.value);
                            if (v && !tp_.is_unknown(rs.err) && rs.err != tp_.void_type()) {
                                builder_.CreateStore(coerce_value(v, e.value->type, rs.err),
                                                     builder_.CreateStructGEP(wt, slot, 2));
                            }
                        }
                    } else if (e.kind == ir::IrWrap::Kind::Some) {
                        builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 1), builder_.CreateStructGEP(wt, slot, 0));
                        if (e.value) {
                            const auto& os = std::get<kir::OptionTypeSem>(tp_.get(expr.type).kind);
                            llvm::Value* v = emit_expr(*e.value);
                            if (v && !tp_.is_unknown(os.inner)) {
                                builder_.CreateStore(coerce_value(v, e.value->type, os.inner),
                                                     builder_.CreateStructGEP(wt, slot, 1));
                            }
                        }
                    } else {
                        builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 0), builder_.CreateStructGEP(wt, slot, 0));
                    }
                    return builder_.CreateLoad(wt, slot);
                } else if constexpr (std::is_same_v<T, ir::IrTry>) {
                    llvm::Value* rv = emit_expr(*e.expr);
                    if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                    llvm::Value* is_ok = builder_.CreateExtractValue(rv, 0, "try.is_ok");
                    auto* ok_bb = llvm::BasicBlock::Create(ctx_, "try.ok", cur_llvm_fn_);
                    auto* err_bb = llvm::BasicBlock::Create(ctx_, "try.err", cur_llvm_fn_);
                    builder_.CreateCondBr(is_ok, ok_bb, err_bb,
                                          llvm::MDBuilder(ctx_).createBranchWeights(64, 1));

                    builder_.SetInsertPoint(err_bb);
                    emit_stmts(e.cleanup_on_err);
                    const auto& in_r = std::get<kir::ResultTypeSem>(tp_.get(e.expr->type).kind);
                    if (!builder_.GetInsertBlock()->hasTerminator())
                        emit_function_error(builder_.CreateExtractValue(rv, 2, "try.err_val"), in_r.err);

                    builder_.SetInsertPoint(ok_bb);
                    return builder_.CreateExtractValue(rv, 1, "try.ok_val");
                } else if constexpr (std::is_same_v<T, ir::IrOrelse>) {
                    llvm::Value* ov = emit_expr(*e.lhs);
                    llvm::Value* is_some = option_present(ov);
                    llvm::Type* res_t = llvm_type(expr.type);
                    auto* res_slot = create_entry_alloca(res_t, "orelse.res");

                    auto* some_bb = llvm::BasicBlock::Create(ctx_, "orelse.some", cur_llvm_fn_);
                    auto* none_bb = llvm::BasicBlock::Create(ctx_, "orelse.none", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "orelse.end", cur_llvm_fn_);
                    builder_.CreateCondBr(is_some, some_bb, none_bb);

                    builder_.SetInsertPoint(some_bb);
                    builder_.CreateStore(option_payload(ov), res_slot);
                    builder_.CreateBr(end_bb);

                    builder_.SetInsertPoint(none_bb);
                    push_scope();
                    emit_stmts(e.fallback_stmts);
                    if (!builder_.GetInsertBlock()->hasTerminator()) {
                        if (e.fallback) {
                            llvm::Value* fb = emit_expr(*e.fallback);
                            if (fb && !builder_.GetInsertBlock()->hasTerminator()) {
                                builder_.CreateStore(coerce_value(fb, e.fallback->type, expr.type), res_slot);
                            }
                        }
                        if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(end_bb);
                    }
                    pop_scope();

                    builder_.SetInsertPoint(end_bb);
                    return builder_.CreateLoad(res_t, res_slot);
                } else if constexpr (std::is_same_v<T, ir::IrCatch>) {
                    llvm::Value* rv = emit_expr(*e.lhs);
                    llvm::Value* is_ok = builder_.CreateExtractValue(rv, 0, "catch.is_ok");
                    const auto& res_sem = std::get<kir::ResultTypeSem>(tp_.get(e.lhs->type).kind);
                    llvm::Type* ok_t = llvm_type(expr.type);
                    llvm::Value* res_slot = ok_t->isVoidTy() ? nullptr : create_entry_alloca(ok_t, "catch.res");

                    auto* ok_bb = llvm::BasicBlock::Create(ctx_, "catch.ok", cur_llvm_fn_);
                    auto* err_bb = llvm::BasicBlock::Create(ctx_, "catch.err", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "catch.end", cur_llvm_fn_);
                    builder_.CreateCondBr(is_ok, ok_bb, err_bb);

                    builder_.SetInsertPoint(ok_bb);
                    if (res_slot) builder_.CreateStore(builder_.CreateExtractValue(rv, 1), res_slot);
                    builder_.CreateBr(end_bb);

                    builder_.SetInsertPoint(err_bb);
                    push_scope();
                    if (!e.err_binding.empty() && e.err_binding != "_") {
                        auto* eslot = create_entry_alloca(llvm_type(res_sem.err), e.err_binding);
                        builder_.CreateStore(builder_.CreateExtractValue(rv, 2), eslot);
                        scopes_.back()[e.err_binding] = {eslot, res_sem.err};
                    }
                    emit_stmts(e.handler_stmts);
                    if (!builder_.GetInsertBlock()->hasTerminator()) {
                        if (e.handler_tail) {
                            llvm::Value* hv = emit_expr(*e.handler_tail);
                            if (res_slot && hv && !builder_.GetInsertBlock()->hasTerminator()) {
                                builder_.CreateStore(coerce_value(hv, e.handler_tail->type, expr.type), res_slot);
                            }
                        }
                        if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(end_bb);
                    }
                    pop_scope();

                    builder_.SetInsertPoint(end_bb);
                    return res_slot ? builder_.CreateLoad(ok_t, res_slot) : nullptr;
                } else if constexpr (std::is_same_v<T, ir::IrIfExpr>) {
                    llvm::Value* cond = emit_expr(*e.cond);
                    llvm::Type* rt = llvm_type(expr.type);
                    llvm::Value* res_slot = rt->isVoidTy() ? nullptr : create_entry_alloca(rt, "if.res");

                    auto* then_bb = llvm::BasicBlock::Create(ctx_, "ifx.then", cur_llvm_fn_);
                    auto* else_bb = llvm::BasicBlock::Create(ctx_, "ifx.else", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "ifx.end", cur_llvm_fn_);
                    branch(*e.cond, cond, then_bb, else_bb);

                    builder_.SetInsertPoint(then_bb);
                    push_scope();
                    emit_stmts(e.then_stmts);
                    if (e.then_tail && !builder_.GetInsertBlock()->hasTerminator()) {
                        llvm::Value* tv = emit_expr(*e.then_tail);
                        if (res_slot && tv && !builder_.GetInsertBlock()->hasTerminator()) {
                            builder_.CreateStore(coerce_value(tv, e.then_tail->type, expr.type), res_slot);
                        }
                    }
                    pop_scope();
                    if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(end_bb);

                    builder_.SetInsertPoint(else_bb);
                    push_scope();
                    emit_stmts(e.else_stmts);
                    if (e.else_tail && !builder_.GetInsertBlock()->hasTerminator()) {
                        llvm::Value* ev = emit_expr(*e.else_tail);
                        if (res_slot && ev && !builder_.GetInsertBlock()->hasTerminator()) {
                            builder_.CreateStore(coerce_value(ev, e.else_tail->type, expr.type), res_slot);
                        }
                    }
                    pop_scope();
                    if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(end_bb);

                    builder_.SetInsertPoint(end_bb);
                    return res_slot ? builder_.CreateLoad(rt, res_slot) : nullptr;
                } else if constexpr (std::is_same_v<T, ir::IrSelect>) {
                    return emit_select(e, expr.type);
                } else if constexpr (std::is_same_v<T, ir::IrMatch>) {
                    llvm::Value* scr_val = emit_expr(*e.scrutinee);
                    if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                    llvm::Type* scr_t = llvm_type(e.scrutinee->type);
                    const bool planned = !e.arms.empty() && e.arms.front().plan.has_value();
                    auto* scr_slot = !planned || e.snapshot_enum ? create_entry_alloca(scr_t, "match.snapshot") : nullptr;
                    if (scr_slot) builder_.CreateStore(scr_val, scr_slot);
                    if (e.snapshot_enum) scr_val = builder_.CreateLoad(scr_t, scr_slot);

                    llvm::Type* res_t = llvm_type(expr.type);
                    llvm::Value* res_slot = res_t->isVoidTy() ? nullptr : create_entry_alloca(res_t, "match.res");
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "match.end", cur_llvm_fn_);

                    auto* failed = planned ? llvm::BasicBlock::Create(ctx_, "match.impossible", cur_llvm_fn_) : end_bb;
                    if (planned) {
                        const auto point = builder_.saveIP();
                        builder_.SetInsertPoint(failed);
                        builder_.CreateUnreachable();
                        builder_.restoreIP(point);
                    }
                    for (size_t i = 0; i < e.arms.size(); ++i) {
                        const auto& arm = e.arms[i];
                        auto* arm_bb = llvm::BasicBlock::Create(ctx_, "match.arm", cur_llvm_fn_);
                        auto* next_bb = (i + 1 < e.arms.size())
                                            ? llvm::BasicBlock::Create(ctx_, "match.next", cur_llvm_fn_)
                                            : failed;

                        if (arm.plan) {
                            push_scope();
                            pattern_bindings(arm.plan->bindings);
                            match_pattern(arm.plan->pattern, scr_val, next_bb);
                            if (arm.guard) {
                                auto* guard = emit_expr(*arm.guard);
                                if (!builder_.GetInsertBlock()->hasTerminator()) branch(*arm.guard, guard, arm_bb, next_bb);
                            } else {
                                    builder_.CreateBr(arm_bb);
                                }
                                builder_.SetInsertPoint(arm_bb);
                            } else {

                            llvm::Value* matched = nullptr;
                            switch (arm.pat_kind) {
                                case ir::IrMatchArm::PatKind::Wildcard:
                                    matched = llvm::ConstantInt::get(i1_ty(), 1);
                                    break;
                                case ir::IrMatchArm::PatKind::Int:
                                    matched = builder_.CreateICmpEQ(
                                        scr_val, llvm::ConstantInt::get(scr_t, static_cast<uint64_t>(arm.int_val), true));
                                    break;
                                case ir::IrMatchArm::PatKind::Bool:
                                    matched = builder_.CreateICmpEQ(
                                        scr_val, llvm::ConstantInt::get(i1_ty(), arm.int_val ? 1 : 0));
                                    break;
                                case ir::IrMatchArm::PatKind::Some:
                                case ir::IrMatchArm::PatKind::Ok:
                                    matched = option_present(scr_val);
                                    break;
                                case ir::IrMatchArm::PatKind::None:
                                case ir::IrMatchArm::PatKind::Err:
                                    matched = builder_.CreateNot(option_present(scr_val));
                                    break;
                                case ir::IrMatchArm::PatKind::EnumVariant: {
                                    llvm::Value* tag = builder_.CreateExtractValue(scr_val, 0);
                                    matched = builder_.CreateICmpEQ(
                                        tag, llvm::ConstantInt::get(tag->getType(), static_cast<uint64_t>(arm.int_val)));
                                    break;
                                }
                                case ir::IrMatchArm::PatKind::ErrorUnionVariant: {
                                    llvm::Value* midx = builder_.CreateExtractValue(scr_val, 0);
                                    llvm::Value* m_ok = builder_.CreateICmpEQ(
                                        midx, llvm::ConstantInt::get(i32_ty(), static_cast<uint32_t>(arm.union_member_idx)));
                                    llvm::Value* payload_ptr = builder_.CreateStructGEP(scr_t, scr_slot, 1);
                                    llvm::Value* inner_enum = builder_.CreateAlignedLoad(
                                        llvm_type(arm.enum_type), payload_ptr, llvm::Align(1));
                                    llvm::Value* etag = builder_.CreateExtractValue(inner_enum, 0);
                                    llvm::Value* t_ok = builder_.CreateICmpEQ(
                                        etag, llvm::ConstantInt::get(etag->getType(), static_cast<uint64_t>(arm.int_val)));
                                    matched = builder_.CreateAnd(m_ok, t_ok);
                                    break;
                                }
                            }
                            builder_.CreateCondBr(matched, arm_bb, next_bb);

                            builder_.SetInsertPoint(arm_bb);
                            push_scope();
                            if (!arm.bindings.empty()) {
                                if (arm.pat_kind == ir::IrMatchArm::PatKind::Some ||
                                    arm.pat_kind == ir::IrMatchArm::PatKind::Ok) {
                                    if (arm.bindings[0] != "_" && !arm.binding_types.empty()) {
                                        llvm::Type* bt = llvm_type(arm.binding_types[0]);
                                        auto* bslot = create_entry_alloca(bt, arm.bindings[0]);
                                        builder_.CreateStore(option_payload(scr_val), bslot);
                                        scopes_.back()[arm.bindings[0]] = {bslot, arm.binding_types[0]};
                                    }
                                } else if (arm.pat_kind == ir::IrMatchArm::PatKind::Err) {
                                    if (arm.bindings[0] != "_" && !arm.binding_types.empty()) {
                                        llvm::Type* bt = llvm_type(arm.binding_types[0]);
                                        auto* bslot = create_entry_alloca(bt, arm.bindings[0]);
                                        builder_.CreateStore(builder_.CreateExtractValue(scr_val, 2), bslot);
                                        scopes_.back()[arm.bindings[0]] = {bslot, arm.binding_types[0]};
                                    }
                                } else if (arm.pat_kind == ir::IrMatchArm::PatKind::EnumVariant ||
                                           arm.pat_kind == ir::IrMatchArm::PatKind::ErrorUnionVariant) {
                                    llvm::Value* enum_ptr = scr_slot;
                                    llvm::Type* enum_t = scr_t;
                                    if (arm.pat_kind == ir::IrMatchArm::PatKind::ErrorUnionVariant) {
                                        enum_ptr = builder_.CreateStructGEP(scr_t, scr_slot, 1);
                                        enum_t = llvm_type(arm.enum_type);
                                    }
                                    llvm::Value* payload_ptr = builder_.CreateStructGEP(enum_t, enum_ptr, 1);
                                    uint64_t off = 0;
                                    for (size_t bi = 0; bi < arm.bindings.size() && bi < arm.binding_types.size(); ++bi) {
                                        llvm::Type* bt = llvm_type(arm.binding_types[bi]);
                                        if (arm.bindings[bi] != "_") {
                                            llvm::Value* gep = builder_.CreateInBoundsGEP(
                                                i8_ty(), payload_ptr, llvm::ConstantInt::get(i64_ty(), off));
                                            llvm::Value* bv = builder_.CreateAlignedLoad(bt, gep, llvm::Align(1));
                                            auto* bslot = create_entry_alloca(bt, arm.bindings[bi]);
                                            builder_.CreateStore(bv, bslot);
                                            scopes_.back()[arm.bindings[bi]] = {bslot, arm.binding_types[bi]};
                                        }
                                        off += enum_payload_slot_size(bt);
                                    }
                                }
                            }
                        }

                        emit_stmts(arm.body_stmts);
                        if (arm.body_tail && !builder_.GetInsertBlock()->hasTerminator()) {
                            llvm::Value* av = emit_expr(*arm.body_tail);
                            if (res_slot && av && !builder_.GetInsertBlock()->hasTerminator()) {
                                builder_.CreateStore(coerce_value(av, arm.body_tail->type, expr.type), res_slot);
                            }
                        }
                        pop_scope();
                        if (!builder_.GetInsertBlock()->hasTerminator()) builder_.CreateBr(end_bb);

                        if (next_bb != failed) builder_.SetInsertPoint(next_bb);
                    }

                    builder_.SetInsertPoint(end_bb);
                    return res_slot ? builder_.CreateLoad(res_t, res_slot) : nullptr;
                } else if constexpr (std::is_same_v<T, ir::IrContextGet>) {
                    auto* key = e.key ? emit_expr(*e.key) : llvm::ConstantInt::get(i64_ty(), e.context_type_id);
                    if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                    llvm::Type* opt_t = llvm_type(expr.type);
                    if (devirt_.absent_reads.contains(&expr)) return llvm::Constant::getNullValue(opt_t);
                    if (devirt_.lexical_load_reads.contains(&expr)) {
                        if (const auto id = ir::context_slot_id(e, tp_)) {
                            for (auto it = lexical_context_.rbegin(); it != lexical_context_.rend(); ++it) {
                                if (it->first != *id) continue;
                                if (tp_.is_niche_option(expr.type))
                                    return builder_.CreateLoad(llvm_type(e.value_type), it->second);
                                llvm::Value* some = builder_.CreateInsertValue(
                                    llvm::Constant::getNullValue(opt_t), builder_.getTrue(), 0);
                                if (e.value_type != tp_.void_type())
                                    some = builder_.CreateInsertValue(some,
                                        builder_.CreateLoad(llvm_type(e.value_type), it->second), 1);
                                return some;
                            }
                        }
                    }
                    llvm::Value* raw_ptr = builder_.CreateCall(fn_map_["keel_ctx_get"], {key});
                    llvm::Value* is_non_null = builder_.CreateICmpNE(
                        raw_ptr, llvm::ConstantPointerNull::get(ptr_ty()));

                    auto* opt_slot = create_entry_alloca(opt_t, "ctx.get");
                    builder_.CreateStore(llvm::Constant::getNullValue(opt_t), opt_slot);

                    auto* found_bb = llvm::BasicBlock::Create(ctx_, "ctx.found", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "ctx.end", cur_llvm_fn_);
                    builder_.CreateCondBr(is_non_null, found_bb, end_bb);

                    builder_.SetInsertPoint(found_bb);
                    if (tp_.is_niche_option(expr.type)) {
                        builder_.CreateStore(builder_.CreateLoad(llvm_type(e.value_type), raw_ptr), opt_slot);
                    } else {
                        builder_.CreateStore(builder_.getTrue(), builder_.CreateStructGEP(opt_t, opt_slot, 0));
                        if (e.value_type != tp_.void_type()) {
                            auto* loaded = builder_.CreateLoad(llvm_type(e.value_type), raw_ptr);
                            builder_.CreateStore(loaded, builder_.CreateStructGEP(opt_t, opt_slot, 1));
                        }
                    }
                    builder_.CreateBr(end_bb);

                    builder_.SetInsertPoint(end_bb);
                    return builder_.CreateLoad(opt_t, opt_slot);
                } else if constexpr (std::is_same_v<T, ir::IrMakeDyn>) {
                llvm::Value* raw_val = emit_expr(*e.value);
                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                llvm::Value* data_ptr = nullptr;
                if (tp_.is_heap_ref(e.value->type)) {
                    // Managed 8-byte heap reference: zero extra allocation!
                    data_ptr = raw_val;
                } else {
                    llvm::Type* val_ty = raw_val->getType();
                    data_ptr = allocate_storage(val_ty, llvm::ConstantPointerNull::get(ptr_ty()));
                    builder_.CreateStore(raw_val, data_ptr);
                }
                llvm::Value* vtbl_ptr = llvm::ConstantPointerNull::get(ptr_ty());
                if (auto vit = vtable_map_.find(e.trait_name + "::" + e.concrete_struct); vit != vtable_map_.end()) {
                    vtbl_ptr = vit->second;
                }
                llvm::Type* dt_ty = llvm_type(expr.type);
                llvm::Value* fat = llvm::UndefValue::get(dt_ty);
                fat = builder_.CreateInsertValue(fat, data_ptr, {0});
                fat = builder_.CreateInsertValue(fat, vtbl_ptr, {1});
                return fat;
            } else if constexpr (std::is_same_v<T, ir::IrDynCall>) {
                llvm::Value* fat = emit_expr(*e.receiver);
                llvm::Value* data_ptr = builder_.CreateExtractValue(fat, {0}, "dyn_data");
                std::vector<llvm::Type*> arg_tys;
                std::vector<llvm::Value*> call_args;
                arg_tys.push_back(ptr_ty());
                call_args.push_back(data_ptr);
                for (const auto& a : e.args) {
                    llvm::Value* av = emit_expr(*a);
                    arg_tys.push_back(av->getType());
                    call_args.push_back(av);
                }
                if (const auto target = devirt_.direct_call_targets.find(&expr);
                    target != devirt_.direct_call_targets.end()) {
                    auto thunks = vtable_thunks_.find(e.trait_name + "::" + target->second);
                    if (thunks != vtable_thunks_.end() && e.method_index < thunks->second.size() &&
                        thunks->second[e.method_index] != nullptr) {
                        return builder_.CreateCall(thunks->second[e.method_index], call_args);
                    }
                }
                llvm::Value* vtbl_ptr = builder_.CreateExtractValue(fat, {1}, "dyn_vtable");
                llvm::Value* slot_ptr = builder_.CreateInBoundsGEP(
                    ptr_ty(), vtbl_ptr, llvm::ConstantInt::get(i64_ty(), e.method_index), "vslot_ptr");
                auto* fn_ptr = builder_.CreateAlignedLoad(ptr_ty(), slot_ptr, natural_alignment(ptr_ty()), "vfn_ptr");
                fn_ptr->setMetadata(llvm::LLVMContext::MD_invariant_load, llvm::MDNode::get(ctx_, {}));
                llvm::Type* ret_ty = llvm_type(expr.type);
                auto* ft = llvm::FunctionType::get(ret_ty, arg_tys, false);
                return builder_.CreateCall(ft, fn_ptr, call_args);
            } else if constexpr (std::is_same_v<T, ir::IrWithExpr>) {
                    if (e.island_handle) return emit_island_activation(e, expr.type);
                    const auto saved_lexical = lexical_context_.size();
                    const auto saved_destinations = evacuation_destinations_.size();
                    const auto saved_evidence = evidence_.size();
                    for (size_t i = 0; i <= e.pushes.size(); ++i) {
                        if (e.mem_push && i == e.mem_position) {
                            auto* manager = manager_handle(*e.mem_push);
                            if (builder_.GetInsertBlock()->hasTerminator()) {
                                lexical_context_.resize(saved_lexical);
                                evacuation_destinations_.resize(saved_destinations);
                                evidence_.resize(saved_evidence);
                                return nullptr;
                            }
                            if (e.save_evacuation_destination)
                                evacuation_destinations_.push_back(island_runtime("keel_mem_current", ptr_ty(), {}));
                            evidence_.push_back(push_evidence(0, "mem", manager));
                        }
                        if (i == e.pushes.size()) break;
                        const auto& item = e.pushes[i];
                        using Slot = ir::IrWithExpr::PushItem::Slot;
                        auto* value = item.slot == Slot::Task ? manager_handle(*item.value) : emit_expr(*item.value);
                        if (builder_.GetInsertBlock()->hasTerminator()) {
                            lexical_context_.resize(saved_lexical);
                            evacuation_destinations_.resize(saved_destinations);
                            evidence_.resize(saved_evidence);
                            return nullptr;
                        }
                        if (item.slot == Slot::Task) {
                            evidence_.push_back(push_evidence(item.context_type_id, "task", value));
                        } else if (item.slot == Slot::Error) {
                            evidence_.push_back(push_evidence(item.context_type_id, "err", error_evidence(item, value)));
                        } else {
                            auto* slot = create_entry_alloca(value ? value->getType() : i8_ty(), "with.ctx");
                            if (value) builder_.CreateStore(value, slot);
                            auto* layout = llvm::StructType::get(ctx_, {i64_ty(), ptr_ty()});
                            auto* entry = create_entry_alloca(layout, "ctx.entry");
                            builder_.CreateStore(builder_.getInt64(item.context_type_id),
                                                 builder_.CreateStructGEP(layout, entry, 0));
                            builder_.CreateStore(slot, builder_.CreateStructGEP(layout, entry, 1));
                            evidence_.push_back(push_evidence(item.context_type_id, "ctx", entry));
                            if (devirt_.closed_world) lexical_context_.emplace_back(item.context_type_id, slot);
                        }
                    }

                    push_scope();
                    emit_stmts(e.body_stmts);
                    llvm::Value* tail_val = nullptr;
                    if (e.body_tail && !builder_.GetInsertBlock()->hasTerminator()) {
                        tail_val = emit_expr(*e.body_tail);
                    }
                    pop_scope();

                    if (!builder_.GetInsertBlock()->hasTerminator()) {
                        for (size_t i = evidence_.size(); i > saved_evidence; --i)
                            pop_evidence(evidence_[i - 1]);
                    }
                    lexical_context_.resize(saved_lexical);
                    evacuation_destinations_.resize(saved_destinations);
                    evidence_.resize(saved_evidence);
                    return tail_val;
                }
                return nullptr;
            },
            expr.kind);
    }
};

}  // namespace

namespace {

class LoopCallInlineBudgetPass : public llvm::OptionalPassInfoMixin<LoopCallInlineBudgetPass> {
public:
    llvm::PreservedAnalyses run(llvm::Module& module, llvm::ModuleAnalysisManager& am) {
        auto& fam = am.getResult<llvm::FunctionAnalysisManagerModuleProxy>(module).getManager();
        bool changed = false;
        for (auto& caller : module) {
            if (caller.isDeclaration() || caller.hasOptSize()) continue;
            const auto& loops = fam.getResult<llvm::LoopAnalysis>(caller);
            // LLVM still decides profitability and legality. Limit how many
            // callsites can exceed its ordinary O3 budget in any one caller.
            int remaining = 400;
            for (auto& block : caller) {
                for (auto& inst : block) {
                    auto* call = llvm::dyn_cast<llvm::CallInst>(&inst);
                    if (!call || call->isMustTailCall() || call->isNoInline() ||
                        call->hasFnAttr(llvm::Attribute::Cold)) continue;
                    auto* callee = call->getCalledFunction();
                    if (!callee || callee == &caller || !callee->hasExactDefinition() ||
                        callee->hasOptSize() || callee->isInterposable()) continue;
                    int bonus = 0;
                    if (loops.getLoopFor(&block)) {
                        // Large by-value arguments can require register and
                        // stack shuffling for every iteration of the caller.
                        uint64_t bytes = 0;
                        for (const auto& arg : call->args()) {
                            auto* type = arg->getType();
                            if (type->isAggregateType())
                                bytes += std::min<uint64_t>(160, module.getDataLayout().getTypeAllocSize(type));
                        }
                        if (bytes > 64) bonus = static_cast<int>(std::min<uint64_t>(200, (bytes - 64) / 8 * 20));
                    }
                    if (bonus < 100 && passes_constant_loop_bound(*call, *callee, fam)) bonus = 100;
                    if (!bonus || bonus > remaining) continue;
                    call->addFnAttr(llvm::Attribute::get(module.getContext(), "function-inline-threshold",
                        std::to_string(llvm::InlineConstants::OptAggressiveThreshold + bonus)));
                    remaining -= bonus;
                    changed = true;
                }
            }
        }
        return changed ? llvm::PreservedAnalyses::none() : llvm::PreservedAnalyses::all();
    }

private:
    static bool passes_constant_loop_bound(const llvm::CallInst& call, llvm::Function& callee,
                                           llvm::FunctionAnalysisManager& am) {
        for (auto& parameter : callee.args()) {
            if (!llvm::isa<llvm::ConstantInt>(call.getArgOperand(parameter.getArgNo()))) continue;
            for (auto* use : parameter.users()) {
                const auto* comparison = llvm::dyn_cast<llvm::ICmpInst>(use);
                if (!comparison) continue;
                for (auto* decision : comparison->users()) {
                    const auto* branch = llvm::dyn_cast<llvm::CondBrInst>(decision);
                    if (!branch) continue;
                    const auto* block = branch->getParent();
                    const auto* loop = am.getResult<llvm::LoopAnalysis>(callee).getLoopFor(block);
                    if (loop && loop->isLoopExiting(block)) return true;
                }
            }
        }
        return false;
    }
};

// Preserve the correlation between a by-value aggregate and a selector that
// is already passed to the same call. Specialize just the local call edge;
// the externally callable definition continues to accept arbitrary fields.
class SelectedAggregateCallPass : public llvm::OptionalPassInfoMixin<SelectedAggregateCallPass> {
public:
    llvm::PreservedAnalyses run(llvm::Module& module, llvm::ModuleAnalysisManager& am) {
        auto& fam = am.getResult<llvm::FunctionAnalysisManagerModuleProxy>(module).getManager();
        llvm::SmallVector<Specialization, 8> work;
        llvm::SmallPtrSet<llvm::Function*, 8> scheduled;
        for (auto& caller : module) {
            if (caller.isDeclaration() || caller.hasOptSize()) continue;
            const auto& loops = fam.getResult<llvm::LoopAnalysis>(caller);
            for (auto& block : caller) {
                if (!loops.getLoopFor(&block)) continue;
                for (auto& inst : block) {
                    auto* call = llvm::dyn_cast<llvm::CallInst>(&inst);
                    if (!call || call->isMustTailCall() || call->isNoInline() ||
                        call->hasOperandBundles()) continue;
                    auto* callee = call->getCalledFunction();
                    if (!callee || callee == &caller || scheduled.contains(callee) ||
                        !callee->hasExactDefinition() || callee->isInterposable() || callee->hasOptSize() ||
                        callee->isVarArg() || callee->getInstructionCount() > 256) continue;
                    if (auto candidate = selected_argument(*call)) {
                        work.push_back(*candidate);
                        scheduled.insert(callee);
                    }
                }
            }
        }
        for (const auto& [call, aggregate, selector, choice] : work) {
            llvm::ValueToValueMapTy values;
            auto* clone = llvm::CloneFunction(call->getCalledFunction(), values);
            clone->setLinkage(llvm::GlobalValue::InternalLinkage);
            clone->setVisibility(llvm::GlobalValue::DefaultVisibility);
            clone->setComdat(nullptr);
            clone->setDSOLocal(true);
            auto& entry = clone->getEntryBlock();
            llvm::IRBuilder<> builder(&entry, entry.getFirstInsertionPt());
            auto* selected = builder.CreateSelect(clone->getArg(selector), choice->getTrueValue(),
                                                   choice->getFalseValue(), "selected.aggregate");
            clone->getArg(aggregate)->replaceAllUsesWith(selected);
            // A defined condition is unchanged. Freeze picks one allowed
            // value even if LLVM can see undef/poison in an incoming edge.
            // Both operands of the specialized call use that same choice.
            builder.SetInsertPoint(call);
            auto* condition = builder.CreateFreeze(choice->getCondition(), "aggregate.selector");
            call->setArgOperand(selector, condition);
            call->setArgOperand(aggregate, builder.CreateSelect(condition, choice->getTrueValue(),
                                                               choice->getFalseValue()));
            call->setCalledFunction(clone);
        }
        return work.empty() ? llvm::PreservedAnalyses::all() : llvm::PreservedAnalyses::none();
    }

private:
    struct Specialization {
        llvm::CallInst* call;
        unsigned aggregate;
        unsigned selector;
        llvm::SelectInst* choice;
    };

    static std::optional<Specialization> selected_argument(llvm::CallInst& call) {
        for (unsigned index = 0; index < call.arg_size(); ++index) {
            auto* choice = llvm::dyn_cast<llvm::SelectInst>(call.getArgOperand(index));
            if (!choice || !choice->getType()->isAggregateType() ||
                !llvm::isa<llvm::Constant>(choice->getTrueValue()) ||
                !llvm::isa<llvm::Constant>(choice->getFalseValue())) continue;
            for (unsigned selector = 0; selector < call.arg_size(); ++selector) {
                if (call.getArgOperand(selector) == choice->getCondition())
                    return Specialization{&call, index, selector, choice};
            }
        }
        return std::nullopt;
    }
};

// Work on the SSA shared by native and KIR lowering. Meet independent facts
// at the use, and join PHI inputs at their own program points. A cyclic input
// without an independently established bound contributes the full range.
class IntegerRanges {
public:
    IntegerRanges(llvm::Function& function, llvm::FunctionAnalysisManager& am)
        : lvi_(am.getResult<llvm::LazyValueAnalysis>(function)),
          scev_(am.getResult<llvm::ScalarEvolutionAnalysis>(function)),
          query_(function.getDataLayout(), &am.getResult<llvm::DominatorTreeAnalysis>(function),
                 &am.getResult<llvm::AssumptionAnalysis>(function)) {}

    llvm::ConstantRange at(llvm::Value* value, llvm::Instruction* point) {
        return range(value, point, 0);
    }

private:
    llvm::LazyValueInfo& lvi_;
    llvm::ScalarEvolution& scev_;
    llvm::SimplifyQuery query_;
    llvm::SmallPtrSet<llvm::Value*, 16> active_;

    llvm::ConstantRange range(llvm::Value* value, llvm::Instruction* point, unsigned depth) {
        using llvm::ConstantRange;
        if (const auto* literal = llvm::dyn_cast<llvm::ConstantInt>(value))
            return ConstantRange(literal->getValue());
        const auto width = value->getType()->getIntegerBitWidth();
        if (llvm::isa<llvm::UndefValue>(value)) return ConstantRange::getFull(width);
        auto facts = lvi_.getConstantRange(value, point, /*UndefAllowed=*/false);
        facts = facts.intersectWith(llvm::computeConstantRangeIncludingKnownBits(
            value, /*ForSigned=*/true, query_.getWithInstruction(point)));
        if (facts.isSingleElement() || facts.isEmptySet()) return facts;

        const auto* evolution = scev_.getSCEV(value);
        facts = facts.intersectWith(scev_.getSignedRange(evolution));
        facts = facts.intersectWith(scev_.getUnsignedRange(evolution));
        // Bound work and break recurrences; the facts above are valid
        // independently of our recursive transfer functions.
        if (depth == 8 || !active_.insert(value).second) return facts;
        auto derived = transfer(value, point, depth + 1);
        active_.erase(value);
        return facts.intersectWith(derived);
    }

    llvm::ConstantRange transfer(llvm::Value* value, llvm::Instruction* point, unsigned depth) {
        using llvm::ConstantRange;
        const auto width = value->getType()->getIntegerBitWidth();
        const auto operand = [&](llvm::Value* v) { return range(v, point, depth); };
        if (auto* phi = llvm::dyn_cast<llvm::PHINode>(value)) {
            auto joined = ConstantRange::getEmpty(width);
            for (unsigned i = 0; i < phi->getNumIncomingValues(); ++i) {
                auto* incoming = phi->getIncomingValue(i);
                auto* pred = phi->getIncomingBlock(i);
                joined = joined.unionWith(range(incoming, pred->getTerminator(), depth),
                                          ConstantRange::Signed);
                if (joined.isFullSet()) break;
            }
            return joined;
        }
        if (auto* select = llvm::dyn_cast<llvm::SelectInst>(value))
            return operand(select->getTrueValue()).unionWith(operand(select->getFalseValue()));
        if (auto* cast = llvm::dyn_cast<llvm::CastInst>(value);
            cast && cast->getSrcTy()->isIntegerTy()) {
            switch (cast->getOpcode()) {
                case llvm::Instruction::ZExt: return operand(cast->getOperand(0)).zeroExtend(width);
                case llvm::Instruction::SExt: return operand(cast->getOperand(0)).signExtend(width);
                case llvm::Instruction::Trunc: return operand(cast->getOperand(0)).truncate(width);
                default: break;
            }
        }
        if (auto* extract = llvm::dyn_cast<llvm::ExtractValueInst>(value);
            extract && extract->getNumIndices() == 1 && extract->getIndices().front() == 0) {
            if (auto* checked = llvm::dyn_cast<llvm::WithOverflowInst>(extract->getAggregateOperand()))
                // The value field of a checked operation is the modular result.
                return operand(checked->getLHS()).binaryOp(checked->getBinaryOp(), operand(checked->getRHS()));
        }
        if (auto* binary = llvm::dyn_cast<llvm::BinaryOperator>(value)) {
            const auto opcode = binary->getOpcode();
            // A mask bounds its result even when the other operand is a loop PHI.
            if (opcode == llvm::Instruction::And) {
                if (auto* mask = llvm::dyn_cast<llvm::ConstantInt>(binary->getOperand(1)))
                    return ConstantRange::getFull(width).binaryAnd(ConstantRange(mask->getValue()));
            }
            return operand(binary->getOperand(0)).binaryOp(opcode, operand(binary->getOperand(1)));
        }
        return ConstantRange::getFull(width);
    }
};

bool never_overflows(const llvm::WithOverflowInst& operation, const llvm::ConstantRange& lhs,
                     const llvm::ConstantRange& rhs) {
    if (lhs.isEmptySet() || rhs.isEmptySet()) return false;
    const auto width = lhs.getBitWidth();
    const bool signed_op = operation.isSigned();
    // At twice the operand width all signed products and all unsigned
    // products fit. An unsigned negative difference wraps high and fails fits().
    const auto extend = [&](const llvm::APInt& value) {
        return signed_op ? value.sext(2 * width) : value.zext(2 * width);
    };
    const auto fits = [&](const llvm::APInt& value) {
        return signed_op ? value.isSignedIntN(width) : value.isIntN(width);
    };
    const auto a = extend(signed_op ? lhs.getSignedMin() : lhs.getUnsignedMin());
    const auto b = extend(signed_op ? lhs.getSignedMax() : lhs.getUnsignedMax());
    const auto c = extend(signed_op ? rhs.getSignedMin() : rhs.getUnsignedMin());
    const auto d = extend(signed_op ? rhs.getSignedMax() : rhs.getUnsignedMax());
    switch (operation.getBinaryOp()) {
        case llvm::Instruction::Add: return fits(a + c) && fits(b + d);
        case llvm::Instruction::Sub: return fits(a - d) && fits(b - c);
        case llvm::Instruction::Mul: return fits(a * c) && fits(a * d) && fits(b * c) && fits(b * d);
        default: return false;
    }
}

class ProveIntegerChecksPass : public llvm::OptionalPassInfoMixin<ProveIntegerChecksPass> {
public:
    llvm::PreservedAnalyses run(llvm::Function& fn, llvm::FunctionAnalysisManager& am) {
        IntegerRanges ranges(fn, am);
        llvm::SmallVector<llvm::WithOverflowInst*, 8> arithmetic;
        llvm::SmallVector<std::pair<llvm::ICmpInst*, bool>, 8> comparisons;
        for (auto& block : fn) {
            for (auto& inst : block) {
                if (auto* checked = llvm::dyn_cast<llvm::WithOverflowInst>(&inst);
                    checked && checked->getLHS()->getType()->isIntegerTy()) {
                    if (never_overflows(*checked, ranges.at(checked->getLHS(), checked),
                                        ranges.at(checked->getRHS(), checked)))
                        arithmetic.push_back(checked);
                } else if (auto* cmp = llvm::dyn_cast<llvm::ICmpInst>(&inst);
                           cmp && cmp->getOperand(0)->getType()->isIntegerTy() &&
                           (llvm::isa<llvm::ConstantInt>(cmp->getOperand(0)) ||
                            llvm::isa<llvm::ConstantInt>(cmp->getOperand(1)))) {
                    const auto lhs = ranges.at(cmp->getOperand(0), cmp);
                    const auto rhs = ranges.at(cmp->getOperand(1), cmp);
                    if (lhs.isEmptySet() || rhs.isEmptySet()) continue;
                    if (lhs.icmp(cmp->getPredicate(), rhs)) comparisons.emplace_back(cmp, true);
                    else if (lhs.icmp(cmp->getInversePredicate(), rhs)) comparisons.emplace_back(cmp, false);
                }
            }
        }
        // Keep all analyses on the original graph until every proof is recorded.
        for (auto* checked : arithmetic) {
            auto* value = llvm::BinaryOperator::Create(checked->getBinaryOp(), checked->getLHS(),
                                                       checked->getRHS(), "checked.value", checked->getIterator());
            if (checked->isSigned()) value->setHasNoSignedWrap();
            else value->setHasNoUnsignedWrap();
            llvm::IRBuilder<> builder(checked);
            auto* result = builder.CreateInsertValue(llvm::PoisonValue::get(checked->getType()), value, 0);
            result = builder.CreateInsertValue(result, builder.getFalse(), 1);
            checked->replaceAllUsesWith(result);
            checked->eraseFromParent();
        }
        for (auto [cmp, result] : comparisons) {
            cmp->replaceAllUsesWith(llvm::ConstantInt::getBool(fn.getContext(), result));
            cmp->eraseFromParent();
        }
        return arithmetic.empty() && comparisons.empty() ? llvm::PreservedAnalyses::all()
                                                        : llvm::PreservedAnalyses::none();
    }
};

class ContextLoopEffects {
public:
    ContextLoopEffects(llvm::Function& lookup, llvm::Function& trap) : lookup_(lookup), trap_(trap) {}

    bool preserves_binding(const llvm::Instruction& inst) {
        if (const auto* call = llvm::dyn_cast<llvm::CallBase>(&inst)) {
            const auto* target = call->getCalledFunction();
            if (!target || call->isConvergent() || call->hasOperandBundles()) return false;
            if (target == &lookup_ || target == &trap_) return true;
            if (llvm::isa<llvm::IntrinsicInst>(call))
                return call->doesNotAccessMemory() && llvm::isSafeToSpeculativelyExecute(call);
            if (!target->hasExactDefinition() || target->isInterposable()) return false;
            const auto [entry, inserted] = safe_functions_.try_emplace(target, false);
            if (!inserted) return entry->second;
            // The initial false also makes recursion a barrier.
            for (const auto& block : *target) {
                if (!llvm::all_of(block, [&](const auto& i) { return preserves_binding(i); })) return false;
            }
            safe_functions_[target] = true;
            return true;
        }
        if (const auto* load = llvm::dyn_cast<llvm::LoadInst>(&inst)) return load->isSimple();
        if (const auto* store = llvm::dyn_cast<llvm::StoreInst>(&inst))
            return store->isSimple() &&
                   llvm::isa<llvm::AllocaInst>(llvm::getUnderlyingObject(store->getPointerOperand()));
        return !inst.isAtomic() && !inst.mayWriteToMemory();
    }

private:
    llvm::Function& lookup_;
    llvm::Function& trap_;
    std::unordered_map<const llvm::Function*, bool> safe_functions_;
};

// Lower the runtime's two-pointer C result according to the target ABI.
class RuntimeCarrierQuery {
public:
    explicit RuntimeCarrierQuery(llvm::Module& module) : module_(module) {
        static_assert(sizeof(keel_current_carrier_t) == 2 * sizeof(void*));
        static_assert(offsetof(keel_current_carrier_t, hooks) == sizeof(void*));
        const auto& triple = module_.getTargetTriple();
        auto& ctx = module_.getContext();
        auto* ptr = llvm::PointerType::getUnqual(ctx);
        if (triple.isAArch64())
            result_ = llvm::ArrayType::get(module_.getDataLayout().getIntPtrType(ctx), 2);
        else if (triple.getArch() == llvm::Triple::x86_64 || triple.isWasm())
            result_ = llvm::StructType::get(ctx, {ptr, ptr});
        if (!result_) return;
        indirect_ = triple.isWasm() || (triple.isOSWindows() && !triple.isAArch64());
        type_ = indirect_ ? llvm::FunctionType::get(llvm::Type::getVoidTy(ctx), {ptr}, false)
                          : llvm::FunctionType::get(result_, false);
    }

    bool available() const {
        if (!type_) return false;
        auto* existing = module_.getNamedValue("keel_current_carrier");
        if (!existing) return true;
        const auto* fn = llvm::dyn_cast<llvm::Function>(existing);
        return fn && fn->isDeclaration() && fn->getFunctionType() == type_ &&
               fn->getCallingConv() == llvm::CallingConv::C &&
               (!indirect_ || fn->hasParamAttribute(0, llvm::Attribute::StructRet));
    }

    llvm::Value* is_coroutine(llvm::IRBuilder<>& builder) const {
        auto callee = module_.getOrInsertFunction("keel_current_carrier", type_);
        llvm::Value* hooks;
        if (indirect_) {
            auto& entry = builder.GetInsertBlock()->getParent()->getEntryBlock();
            llvm::IRBuilder<> allocas(&entry, entry.getFirstInsertionPt());
            auto* slot = allocas.CreateAlloca(result_, nullptr, "current.carrier");
            const auto sret = llvm::Attribute::getWithStructRetType(module_.getContext(), result_);
            llvm::cast<llvm::Function>(callee.getCallee())->addParamAttr(0, sret);
            auto* call = builder.CreateCall(callee, {slot});
            call->addParamAttr(0, sret);
            hooks = builder.CreateLoad(builder.getPtrTy(), builder.CreateStructGEP(result_, slot, 1));
        } else {
            hooks = builder.CreateExtractValue(builder.CreateCall(callee), 1);
            if (hooks->getType()->isIntegerTy()) hooks = builder.CreateIntToPtr(hooks, builder.getPtrTy());
        }
        static_assert(sizeof(keel_carrier_hooks_t::is_coro) == 1);
        static_assert(offsetof(keel_carrier_hooks_t, is_coro) == 4 * sizeof(void*));
        const auto target = describe_target(module_.getTargetTriple(), module_.getDataLayout());
        auto* kind = builder.CreateConstGEP1_32(builder.getInt8Ty(), hooks, 4 * target.pointer_bytes());
        return builder.CreateIsNotNull(builder.CreateAlignedLoad(builder.getInt8Ty(), kind, llvm::Align(1)),
                                       "ctx.on.coroutine");
    }

private:
    llvm::Module& module_;
    llvm::Type* result_ = nullptr;
    llvm::FunctionType* type_ = nullptr;
    bool indirect_ = false;
};

class HoistContextLookupPass : public llvm::OptionalPassInfoMixin<HoistContextLookupPass> {
public:
    llvm::PreservedAnalyses run(llvm::Function& fn, llvm::FunctionAnalysisManager& am) {
        auto& module = *fn.getParent();
        auto* lookup = module.getFunction("keel_ctx_get");
        auto* trap = module.getFunction("keel_trap");
        if (!lookup || !trap || lookup->use_empty()) return llvm::PreservedAnalyses::all();
        RuntimeCarrierQuery carrier(module);
        if (!carrier.available()) return llvm::PreservedAnalyses::all();
        auto& loops = am.getResult<llvm::LoopAnalysis>(fn);
        const auto ordered_loops = loops.getLoopsInPreorder();
        ContextLoopEffects effects(*lookup, *trap);
        bool changed = false;
        for (auto* loop : llvm::reverse(ordered_loops)) {
            auto* preheader = loop->getLoopPreheader();
            if (!preheader) continue;
            auto* call = first_lookup(*loop->getHeader(), lookup);
            if (!call || !loop->hasLoopInvariantOperands(call) ||
                !llvm::all_of(loop->blocks(), [&](const auto* block) {
                    return llvm::all_of(*block, [&](const auto& i) { return effects.preserves_binding(i); });
                })) continue;

            // The preheader already passed the trip guard. The lookup is the
            // first observable operation of the header, including on a thread
            // whose carrier has not been initialized. Coroutines keep their
            // per-lookup registry synchronization through the original call.
            llvm::IRBuilder<> builder(preheader->getTerminator());
            auto* on_coro = carrier.is_coroutine(builder);
            auto* on_thread = builder.CreateNot(on_coro);
            auto* thread = llvm::SplitBlockAndInsertIfThen(on_thread, preheader->getTerminator(), false,
                                                         nullptr, nullptr, &loops);
            auto* loop_entry = thread->getSuccessor(0);
            builder.SetInsertPoint(thread);
            auto* cached = builder.CreateCall(lookup, {call->getArgOperand(0)}, "ctx.cached");
            builder.SetInsertPoint(loop_entry, loop_entry->begin());
            auto* binding = builder.CreatePHI(call->getType(), 2, "ctx.thread.binding");
            binding->addIncoming(cached, thread->getParent());
            binding->addIncoming(llvm::ConstantPointerNull::get(builder.getPtrTy()), preheader);

            auto* header = call->getParent();
            auto* fallback = llvm::SplitBlockAndInsertIfThen(on_coro, call, false, nullptr, nullptr, &loops);
            auto* resume = call->getParent();
            builder.SetInsertPoint(resume, call->getIterator());
            auto* selected = builder.CreatePHI(call->getType(), 2, "ctx.binding");
            call->replaceAllUsesWith(selected);
            call->moveBeforePreserving(fallback->getIterator());
            call->setMetadata("keel.ctx.carrier.checked", llvm::MDNode::get(fn.getContext(), {}));
            selected->addIncoming(binding, header);
            selected->addIncoming(call, fallback->getParent());
            changed = true;
        }
        return changed ? llvm::PreservedAnalyses::none() : llvm::PreservedAnalyses::all();
    }

private:
    static llvm::CallInst* first_lookup(llvm::BasicBlock& header, const llvm::Function* lookup) {
        for (auto& inst : header) {
            if (llvm::isa<llvm::PHINode>(inst)) continue;
            if (auto* call = llvm::dyn_cast<llvm::CallInst>(&inst);
                call && call->getCalledFunction() == lookup &&
                !call->getMetadata("keel.ctx.carrier.checked")) return call;
            if (inst.mayReadOrWriteMemory() || !llvm::isSafeToSpeculativelyExecute(&inst)) break;
        }
        return nullptr;
    }
};

std::optional<llvm::OptimizationLevel> optimization_level(const CodegenOptions& opts, std::string& error_out) {
    switch (opts.opt_level) {
        case -1: return opts.release_opt ? llvm::OptimizationLevel::O3 : llvm::OptimizationLevel::O0;
        case 0: return llvm::OptimizationLevel::O0;
        case 2: return llvm::OptimizationLevel::O2;
        case 3: return llvm::OptimizationLevel::O3;
        // LLVM 23 uses function attributes for the size-optimized O2 pipelines.
        case build::opt_size:
        case build::opt_min_size: return llvm::OptimizationLevel::O2;
        default:
            error_out = "unsupported optimization level: " + std::to_string(opts.opt_level);
            return std::nullopt;
    }
}

bool use_release_line_tables(const CodegenOptions& opts) {
    return opts.release_symbols == CodegenOptions::ReleaseSymbols::LineTables &&
           (opts.opt_level == 2 || opts.opt_level == 3 || (opts.opt_level == -1 && opts.release_opt));
}

// LLVM 23 switched-resume coroutines need these passes even at -O0 so CI can
// exercise stackless parity with fast debug builds.
void run_coroutine_passes(llvm::Module& module, llvm::ModuleAnalysisManager& mam) {
    llvm::ModulePassManager coro;
    coro.addPass(llvm::CoroEarlyPass());
    coro.addPass(llvm::createModuleToPostOrderCGSCCPassAdaptor(llvm::CoroSplitPass()));
    coro.addPass(llvm::createModuleToFunctionPassAdaptor(llvm::CoroElidePass()));
    coro.addPass(llvm::CoroCleanupPass());
    coro.run(module, mam);
}

void prepare_wasm_trace(llvm::Module& module, build::WasmTraceSymbols& symbols) {
    std::unordered_map<const llvm::Function*, uint32_t> ids;
    for (uint32_t id = 0; id < symbols.functions.size(); ++id) {
        auto& symbol = symbols.functions[id];
        symbol.fn_id = id;
        if (auto* fn = module.getFunction("keel_fn_" + symbol.name); fn && !fn->isDeclaration()) {
            ids.emplace(fn, id);
            fn->addFnAttr("keel.trace.id", std::to_string(id));
        }
    }
    for (const auto& [fn, id] : ids) {
        auto& calls = symbols.functions[id].calls;
        calls.clear();
        std::set<std::pair<uint32_t, uint32_t>> edges;
        for (const auto& block : *fn) {
            for (const auto& instruction : block) {
                const auto* call = llvm::dyn_cast<llvm::CallBase>(&instruction);
                if (!call) continue;
                const auto line = call->getDebugLoc() ? call->getDebugLoc().getLine() : 0;
                if (const auto* target = llvm::dyn_cast<llvm::Function>(call->getCalledOperand()->stripPointerCasts())) {
                    if (const auto it = ids.find(target); it != ids.end()) edges.emplace(it->second, line);
                } else if (!call->isInlineAsm()) {
                    for (const auto& [candidate, target_id] : ids) {
                        if (candidate->hasAddressTaken()) edges.emplace(target_id, line);
                    }
                }
            }
        }
        for (const auto& [callee, line] : edges) calls.push_back({callee, false, line});
    }
}

void instrument_wasm_trace(llvm::Module& module) {
    auto& ctx = module.getContext();
    auto* i32 = llvm::Type::getInt32Ty(ctx);
    const auto enter = module.getOrInsertFunction("keel_wasm_trace_enter", i32, i32);
    const auto leave = module.getOrInsertFunction("keel_wasm_trace_leave", llvm::Type::getVoidTy(ctx), i32);
    for (auto& fn : module) {
        if (fn.isDeclaration() || !fn.hasFnAttribute("keel.trace.id")) continue;
        unsigned id = 0;
        if (fn.getFnAttribute("keel.trace.id").getValueAsString().getAsInteger(10, id)) continue;
        // CoroSplit preserves the attribute on resume functions. Each native
        // activation restores its caller before returning or suspending.
        llvm::IRBuilder<> builder(&*fn.getEntryBlock().getFirstInsertionPt());
        auto* caller = builder.CreateCall(enter, {builder.getInt32(id)});
        caller->setDoesNotThrow();
        for (auto& block : fn) {
            if (!llvm::isa<llvm::ReturnInst>(block.getTerminator())) continue;
            builder.SetInsertPoint(block.getTerminator());
            builder.CreateCall(leave, {caller})->setDoesNotThrow();
        }
    }
}

void collect_coro_frame_evidence(llvm::Module& module, const KirModuleContracts* contracts,
                                 std::vector<CoroFrameEvidence>& output) {
    std::map<std::string, CoroFrameEvidence> records;
    const auto record = [&](llvm::StringRef linker_symbol) -> CoroFrameEvidence& {
        linker_symbol.consume_front("keel_fn_");
        auto [result, inserted] = records.try_emplace(linker_symbol.str());
        if (inserted) {
            result->second.symbol = result->first;
            if (contracts) {
                const auto specialization = contracts->generic_specializations.find(result->first);
                if (specialization != contracts->generic_specializations.end())
                    result->second.generic_specialization = specialization->second;
            }
        }
        return result->second;
    };
    for (auto& fn : module) {
        auto* frame = fn.hasFnAttribute(kCoroFrameOrigin) ?
            &record(fn.getFnAttribute(kCoroFrameOrigin).getValueAsString()) : nullptr;
        for (auto& block : fn) for (auto& instruction : block) {
            const auto* call = llvm::dyn_cast<llvm::CallBase>(&instruction);
            if (!call) continue;
            const auto* callee = call->getCalledFunction();
            if (!callee) continue;
            const auto name = callee->getName();
            if (frame && (name == "keel_async_frame_alloc" || name == "keel_async_slab_alloc")) {
                if (const auto* size = llvm::dyn_cast<llvm::ConstantInt>(call->getArgOperand(call->arg_size() - 1)))
                    frame->frame_bytes = std::max(frame->frame_bytes.value_or(0), size->getZExtValue());
            } else if (name == "keel_vthread_spawn_native" && call->arg_size() == 3) {
                const auto* root = llvm::dyn_cast<llvm::Function>(call->getArgOperand(1)->stripPointerCasts());
                record(root ? root->getName() : fn.getName()).stackful_fallback = true;
            }
        }
    }
    output.clear();
    for (auto& [_, evidence] : records) output.push_back(std::move(evidence));
}

bool instrument_ephemeral_probe(llvm::Module& module, const EphemeralProbeOptions& options,
                                std::string& error) {
    auto* function = module.getFunction("keel_fn_" + options.symbol);
    if (!function || function->isDeclaration()) {
        error = "ephemeral probe target was not emitted";
        return false;
    }
    auto& entry = function->getEntryBlock();
    auto* first = &*entry.getFirstInsertionPt();
    llvm::IRBuilder<> builder(first);
    auto* i64 = builder.getInt64Ty();
    const auto field = [&](const std::string& name) -> llvm::Value* {
        const auto binding = options.arguments.find(name);
        if (binding == options.arguments.end() || binding->second.index >= function->arg_size()) return nullptr;
        const auto& projection = binding->second;
        llvm::Value* value = function->getArg(projection.index);
        if (projection.field) {
            const auto* structure = llvm::dyn_cast<llvm::StructType>(value->getType());
            if (!structure || *projection.field >= structure->getNumElements()) return nullptr;
            value = builder.CreateExtractValue(value, *projection.field);
        }
        if (!value->getType()->isIntegerTy() || value->getType()->getIntegerBitWidth() > 64) return nullptr;
        return builder.CreateIntCast(value, i64, projection.is_signed);
    };
    llvm::SmallVector<llvm::Value*, build::ephemeral_probe_max_ops> values;
    for (const auto& node : options.spec->predicate()) {
        using build::ProbeOp;
        llvm::Value* value = nullptr;
        switch (node.op) {
        case ProbeOp::field: value = field(node.field); break;
        case ProbeOp::integer: case ProbeOp::boolean: value = builder.getInt64(node.value); break;
        case ProbeOp::eq: value = builder.CreateICmpEQ(values[node.left], values[node.right]); break;
        case ProbeOp::ne: value = builder.CreateICmpNE(values[node.left], values[node.right]); break;
        case ProbeOp::lt: value = builder.CreateICmpSLT(values[node.left], values[node.right]); break;
        case ProbeOp::le: value = builder.CreateICmpSLE(values[node.left], values[node.right]); break;
        case ProbeOp::gt: value = builder.CreateICmpSGT(values[node.left], values[node.right]); break;
        case ProbeOp::ge: value = builder.CreateICmpSGE(values[node.left], values[node.right]); break;
        case ProbeOp::logical_and: value = builder.CreateAnd(values[node.left], values[node.right]); break;
        case ProbeOp::logical_or: value = builder.CreateOr(values[node.left], values[node.right]); break;
        case ProbeOp::logical_not: value = builder.CreateICmpEQ(values[node.left], builder.getInt64(0)); break;
        }
        if (!value) {
            error = "ephemeral probe predicate field is unavailable in LLVM";
            return false;
        }
        values.push_back(builder.CreateZExtOrTrunc(value, i64));
    }
    llvm::SmallVector<llvm::Value*, build::ephemeral_probe_max_fields> captures;
    for (const auto& name : options.spec->capture()) {
        if (auto* value = field(name)) captures.push_back(value);
        else {
            error = "ephemeral probe capture is unavailable in LLVM";
            return false;
        }
    }
    if (!values.empty()) {
        const auto match = builder.CreateICmpNE(values.back(), builder.getInt64(0));
        builder.SetInsertPoint(llvm::SplitBlockAndInsertIfThen(match, first, false));
    }
    auto* stored = builder.CreateAlloca(i64, builder.getInt32(static_cast<unsigned>(std::max<size_t>(1, captures.size()))));
    for (unsigned i = 0; i < captures.size(); ++i)
        builder.CreateStore(captures[i], builder.CreateInBoundsGEP(i64, stored, builder.getInt32(i)));
    const auto hit = module.getOrInsertFunction("keel_rt_ephemeral_probe_hit", builder.getVoidTy(),
        stored->getType(), builder.getInt32Ty(), builder.getInt32Ty());
    builder.CreateCall(hit, {stored, builder.getInt32(static_cast<unsigned>(captures.size())),
        builder.getInt32(options.spec->max_hits())})->setDoesNotThrow();
    return true;
}

std::unique_ptr<llvm::Module> build_llvm_module(const ir::IrModule& mod, llvm::LLVMContext& ctx,
                                               llvm::TargetMachine& tm, llvm::OptimizationLevel level,
                                               std::string& error_out, const CodegenOptions& opts,
                                               CodegenTimings* timings, bool internalize,
                                               int shard_index, int shard_count,
                                               const KirSourceLocationTable* locations,
                                               std::string split_dwarf_file = {}) {
    const bool optimized = level != llvm::OptimizationLevel::O0;
    const bool line_tables = use_release_line_tables(opts);
    const auto* contracts = opts.contracts;
    const auto opt_level = opts.opt_level;
    const int64_t lower_start = monotonic_now_ns();
    auto module = LlvmLowerer(mod, ctx, tm, optimized, opts.verify_llvm, internalize,
                             opts.shared_library, contracts, shard_index, shard_count, locations,
                             std::move(split_dwarf_file), line_tables, opts.path_virtualizer,
                             opts.native_dylib_symbols, opts.bridge_entry).build(error_out);
    if (timings) timings->llvm_lower_us = elapsed_us(lower_start);
    if (!module) return nullptr;
    if (opts.wasm_trace) prepare_wasm_trace(*module, *opts.wasm_trace);
    llvm::LoopAnalysisManager lam;
    llvm::FunctionAnalysisManager fam;
    llvm::CGSCCAnalysisManager cgam;
    llvm::ModuleAnalysisManager mam;
    llvm::PassBuilder pb(&tm);
    pb.registerPipelineEarlySimplificationEPCallback([](llvm::ModulePassManager& mpm,
                                                       llvm::OptimizationLevel opt, llvm::ThinOrFullLTOPhase) {
        if (opt == llvm::OptimizationLevel::O3) mpm.addPass(LoopCallInlineBudgetPass());
    });
    pb.registerScalarOptimizerLateEPCallback([](llvm::FunctionPassManager& fpm,
                                                llvm::OptimizationLevel opt) {
        if (opt != llvm::OptimizationLevel::O3) return;
        fpm.addPass(ProveIntegerChecksPass());
        fpm.addPass(llvm::InstCombinePass());
        fpm.addPass(llvm::SimplifyCFGPass());
    });
    pb.registerOptimizerEarlyEPCallback([](llvm::ModulePassManager& mpm,
                                           llvm::OptimizationLevel opt, llvm::ThinOrFullLTOPhase) {
        if (opt != llvm::OptimizationLevel::O3) return;
        // Hoist context lookups immediately after inlining and before loop
        // unswitching / integer-check proving, so hot loop bodies see the
        // cached binding rather than a repeated registry lookup.
        mpm.addPass(llvm::createModuleToFunctionPassAdaptor(llvm::LoopSimplifyPass()));
        mpm.addPass(llvm::createModuleToFunctionPassAdaptor(HoistContextLookupPass()));
        mpm.addPass(SelectedAggregateCallPass());
        mpm.addPass(llvm::DeadArgumentEliminationPass());
    });
    pb.registerVectorizerStartEPCallback([](llvm::FunctionPassManager& fpm, llvm::OptimizationLevel opt) {
        if (opt != llvm::OptimizationLevel::O3) return;
        fpm.addPass(llvm::LoopSimplifyPass());
    });
    pb.registerModuleAnalyses(mam);
    pb.registerCGSCCAnalyses(cgam);
    pb.registerFunctionAnalyses(fam);
    pb.registerLoopAnalyses(lam);
    pb.crossRegisterProxies(lam, fam, cgam, mam);
    const bool legacy_stackless = coro_mode_enables_stackless(opts.coro_mode, opt_level, opts.release_opt);
    const bool has_effect_contracts = contracts && !contracts->may_suspend.empty();
    if (has_effect_contracts && effective_coro_mode(opts.coro_mode) == CoroMode::Stackful &&
        std::ranges::any_of(contracts->may_suspend, [](const auto& entry) { return entry.second; })) {
        error_out = "KIR may_suspend contracts require stackless lowering";
        return nullptr;
    }
    const bool optimize_size = opt_level == build::opt_size || opt_level == build::opt_min_size;
    if (optimize_size) {
        for (auto& fn : *module) {
            if (fn.isDeclaration() || fn.hasFnAttribute(llvm::Attribute::OptimizeNone)) continue;
            fn.addFnAttr(llvm::Attribute::OptimizeForSize);
            if (opt_level == build::opt_min_size) fn.addFnAttr(llvm::Attribute::MinSize);
        }
    }
    if (legacy_stackless || has_effect_contracts) {
        const auto* chunk = contracts ? contracts->wasm_chunk : nullptr;
        const bool compact_wasm = module->getTargetTriple().isWasm() && optimize_size && !opts.wasm_debug;
        if (!run_stackless_coro_lowering(*module, legacy_stackless, error_out,
                                        chunk && chunk->exports.contains("main"), compact_wasm,
                                        opts.coro_frame_evidence != nullptr)) return nullptr;
        run_coroutine_passes(*module, mam);
    }
    if (opts.coro_frame_evidence) collect_coro_frame_evidence(*module, contracts, *opts.coro_frame_evidence);
    if (opts.ephemeral_probe && !instrument_ephemeral_probe(*module, *opts.ephemeral_probe, error_out)) return nullptr;
    if (opts.instrument_wasm_trace) instrument_wasm_trace(*module);
    if (const auto* chunk = contracts ? contracts->wasm_chunk : nullptr) {
        for (auto& fn : *module) {
            auto name = fn.getName();
            const bool poll = name.consume_front("keel_sl_fn_");
            if (!poll && !name.consume_front("keel_fn_")) continue;
            if (fn.isDeclaration()) {
                if (const auto it = chunk->imports.find(name.str()); it != chunk->imports.end()) {
                    fn.addFnAttr("wasm-import-module", it->second);
                    auto provider = std::string_view(it->second);
                    if (provider.starts_with("keel:")) provider.remove_prefix(5);
                    if (chunk->stage1_abi && build::is_wasm_standard_package(provider.substr(0, provider.find('@'))))
                        fn.addFnAttr("wasm-import-name", "keel_s1_" + fn.getName().drop_front(5).str());
                    else
                        fn.addFnAttr("wasm-import-name", fn.getName());
                }
            } else if (poll && (name == "main" || !chunk->exports.contains(name.str()))) {
                // Keep private poll entries local. The entry point itself is
                // reached via the shared table by keel_wasm_start.
                fn.setLinkage(llvm::GlobalValue::InternalLinkage);
                fn.setDSOLocal(true);
            } else if (chunk->exports.contains(name.str())) {
                if (chunk->stage1_abi && build::is_wasm_standard_package(chunk->package))
                    fn.setName("keel_s1_" + fn.getName().drop_front(5).str());
                fn.addFnAttr("wasm-export-name", fn.getName());
            }
        }
    }
    auto pipeline = optimized ? pb.buildPerModuleDefaultPipeline(level) : pb.buildO0DefaultPipeline(level);
    const int64_t codegen_start = monotonic_now_ns();
    const auto mark_nounwind = [&] {
        for (auto& function : *module) function.addFnAttr(llvm::Attribute::NoUnwind);
    };
    if (line_tables) mark_nounwind();
    pipeline.run(*module, mam);
    if (line_tables) mark_nounwind(); // Include functions synthesized by the optimizer.
    if (timings) timings->llvm_codegen_us = elapsed_us(codegen_start);
    if (opts.verify_llvm) {
        std::string verify_error;
        llvm::raw_string_ostream diagnostics(verify_error);
        if (llvm::verifyModule(*module, &diagnostics)) {
            error_out = "LLVM IR verification failed after optimization:\n" + verify_error;
            return nullptr;
        }
    }
    return module;
}
}  // namespace

bool infer_wasm_chunk_effects(const ir::IrModule& program, std::string_view target,
                              KirModuleContracts& contracts, std::string& error) {
    const auto tm = create_target_machine(target, llvm::OptimizationLevel::O2, error);
    if (!tm) return false;
    llvm::LLVMContext ctx;
    auto module = LlvmLowerer(program, ctx, *tm, true, true, false, true, &contracts).build(error);
    if (!module) return false;
    const auto suspends = infer_stackless_functions(*module);
    for (const auto& fn : program.functions) {
        if (!fn.is_extern) contracts.may_suspend[fn.name] = suspends.contains("keel_fn_" + fn.name);
    }
    return true;
}

std::string_view coro_mode_name(CoroMode mode) noexcept {
    switch (mode) {
        case CoroMode::Stackful: return "stackful";
        case CoroMode::Stackless: return "stackless";
        case CoroMode::Auto: break;
    }
    return "auto";
}

std::optional<CoroMode> parse_coro_mode(std::string_view text) noexcept {
    if (text == "auto") return CoroMode::Auto;
    if (text == "stackful") return CoroMode::Stackful;
    if (text == "stackless") return CoroMode::Stackless;
    return std::nullopt;
}

CoroMode effective_coro_mode(CoroMode requested) noexcept {
    if (requested != CoroMode::Auto) return requested;
    if (const char* env = std::getenv("KEEL_CORO_MODE")) {
        if (const auto parsed = parse_coro_mode(env)) return *parsed;
    }
    return CoroMode::Auto;
}

bool coro_mode_enables_stackless(CoroMode mode, int opt_level, bool release_opt) noexcept {
    switch (effective_coro_mode(mode)) {
        case CoroMode::Stackful: return false;
        case CoroMode::Stackless: return true;
        case CoroMode::Auto: break;
    }
    const int level = opt_level < 0 ? (release_opt ? 3 : 0) : opt_level;
    return level >= 2;
}

bool LlvmBackend::emit_llvm_ir(const ir::IrModule& mod,
                               std::string& ir_out,
                               std::string& error_out,
                               const CodegenOptions& opts,
                               const KirSourceLocationTable* locations) {
    const auto level = optimization_level(opts, error_out);
    if (!level) return false;
    const auto tm = create_target_machine(opts.target_triple, *level, error_out, {}, opts.shared_library);
    if (!tm) return false;

    llvm::LLVMContext ctx;
    auto llvm_mod = build_llvm_module(mod, ctx, *tm, *level, error_out, opts, &timings_,
                                      /*internalize=*/false, -1, 1, locations);
    if (!llvm_mod) return false;
    llvm::raw_string_ostream os(ir_out);
    llvm_mod->print(os, nullptr);
    return true;
}

bool LlvmBackend::compile_object(const ir::IrModule& mod,
                                 const std::string& obj_path,
                                 std::string& error_out,
                                 const CodegenOptions& opts,
                                 const KirSourceLocationTable* locations) {
    return compile_object_shard(mod, obj_path, error_out, opts, -1, 1, locations);
}

bool LlvmBackend::compile_object_shard(const ir::IrModule& mod,
                                       const std::string& obj_path,
                                       std::string& error_out,
                                       const CodegenOptions& opts,
                                       int shard_index,
                                       int shard_count,
                                       const KirSourceLocationTable* locations,
                                       const std::string& split_dwarf_file,
                                       const std::string& split_dwarf_output) {
    const auto level = optimization_level(opts, error_out);
    if (!level) return false;
    std::string split;
    std::string split_out;
#if defined(__linux__)
    // Split DWARF is ELF-only. The sidecar must survive the link, so cached
    // shards name it after the published object rather than the temp file.
    if (*level == llvm::OptimizationLevel::O0 && !normalized_target(opts.target_triple).isWasm() &&
        !(opts.shared_library && opts.native_dylib_symbols)) {
        split = split_dwarf_file.empty() ? (obj_path + ".dwo") : split_dwarf_file;
        split_out = split_dwarf_output.empty() ? split : split_dwarf_output;
    }
#else
    (void)split_dwarf_file;
    (void)split_dwarf_output;
#endif
    const auto tm = create_target_machine(opts.target_triple, *level, error_out, split, opts.shared_library);
    if (!tm) return false;

    llvm::LLVMContext ctx;
    auto llvm_mod = build_llvm_module(mod, ctx, *tm, *level, error_out, opts, &timings_,
                                      /*internalize=*/true, shard_index, shard_count, locations, split);
    if (!llvm_mod) return false;

    std::error_code ec;
    llvm::raw_fd_ostream dest(obj_path, ec, llvm::sys::fs::OF_None);
    if (ec) {
        error_out = "cannot open object output `" + obj_path + "`: " + ec.message();
        return false;
    }
    std::unique_ptr<llvm::raw_fd_ostream> dwo_dest;
    if (!split_out.empty()) {
        dwo_dest = std::make_unique<llvm::raw_fd_ostream>(split_out, ec, llvm::sys::fs::OF_None);
        if (ec) {
            error_out = "cannot open split DWARF output `" + split_out + "`: " + ec.message();
            return false;
        }
    }

    llvm::legacy::PassManager pass;
    if (tm->addPassesToEmitFile(pass, dest, dwo_dest.get(), llvm::CodeGenFileType::ObjectFile)) {
        error_out = "LLVM TargetMachine cannot emit object file";
        return false;
    }
    const int64_t emit_start = monotonic_now_ns();
    pass.run(*llvm_mod);
    dest.flush();
    if (dwo_dest) dwo_dest->flush();
    timings_.llvm_codegen_us += elapsed_us(emit_start);
    return true;
}

std::string LlvmBackend::executable_directory() {
    const auto executable = llvm::sys::fs::getMainExecutable(
        "keelc", reinterpret_cast<void*>(&LlvmBackend::executable_directory));
    return std::filesystem::path(executable).parent_path().string();
}

static int execute_native_program(llvm::StringRef path, llvm::ArrayRef<llvm::StringRef> arguments,
                                  std::string& error) {
#if defined(_WIN32)
    std::ifstream sidecar(path.str() + ".keel-dll-paths");
    if (sidecar) {
        std::string search = "PATH=";
        for (std::string directory; std::getline(sidecar, directory);) search += directory + ";";
        std::vector<std::string> entries;
        if (auto* environment = GetEnvironmentStringsA()) {
            for (const char* entry = environment; *entry; entry += std::strlen(entry) + 1) {
                const llvm::StringRef value(entry);
                if (value.starts_with_insensitive("PATH=")) search += value.drop_front(5).str();
                else entries.emplace_back(entry);
            }
            FreeEnvironmentStringsA(environment);
        }
        entries.push_back(std::move(search));
        const std::vector<llvm::StringRef> environment(entries.begin(), entries.end());
        return llvm::sys::ExecuteAndWait(path, arguments, environment, {}, 0, 0, &error);
    }
#endif
    return llvm::sys::ExecuteAndWait(path, arguments, std::nullopt, {}, 0, 0, &error);
}

int LlvmBackend::run_executable(const std::string& path, std::string& error_out) {
    return execute_native_program(path, {path}, error_out);
}

bool LlvmBackend::link_wasm(const std::vector<std::string>& obj_paths,
                            const std::string& out_path, std::string& error_out,
                            const CodegenOptions& opts,
                            const std::vector<std::string>& extra_libs) {
    const auto triple = normalized_target(opts.target_triple);
    if (!triple.isWasm() || (obj_paths.empty() && extra_libs.empty())) {
        error_out = "Wasm linking requires a WebAssembly target and at least one linker input";
        return false;
    }

    std::vector<const char*> args{"wasm-ld", "-m", triple.isArch64Bit() ? "wasm64" : "wasm32"};
    if (opts.shared_library) {
        args.insert(args.end(), {"--experimental-pic", "-shared", "--allow-undefined", "--gc-sections"});
    } else {
        args.insert(args.end(), {"--no-entry", "--gc-sections", "--export-if-defined=keel_fn_main"});
        if (opts.instrument_wasm_trace) {
            args.insert(args.end(), {"--undefined=keel_wasm_trace_reset", "--export=keel_wasm_trace_reset",
                "--undefined=keel_wasm_trace_overflowed", "--export=keel_wasm_trace_overflowed"});
        }
        // The runtime archive is optional for raw object links. A standalone
        // compiler build includes it and must expose the full host bridge.
        const auto core = wasm_runtime_library(opts.target_triple);
        const auto micro = wasm_runtime_pack(opts.target_triple, "micro", false);
        if ((!core.empty() && std::ranges::find(extra_libs, core) != extra_libs.end()) ||
            (!micro.empty() && std::ranges::find(extra_libs, micro) != extra_libs.end())) {
            args.insert(args.end(), {"--undefined=keel_wasm_wake", "--export=keel_wasm_wake",
                                     "--undefined=keel_wasm_step", "--export=keel_wasm_step",
                                     "--undefined=keel_wasm_alloc_bytes", "--export=keel_wasm_alloc_bytes",
                                     "--undefined=keel_wasm_free_bytes", "--export=keel_wasm_free_bytes",
                                     "--export-if-defined=keel_wasm_last_trap_kind",
                                     "--export-if-defined=keel_wasm_last_trap_message"});
        }
    }
    const bool optimized = opts.opt_level < 0 ? opts.release_opt : opts.opt_level > 0;
    if (!opts.wasm_debug && (opts.shared_library || optimized)) {
        args.push_back("--strip-all");
        if (opts.instrument_wasm_trace) args.push_back("--keep-section=name");
    }
    args.insert(args.end(), {"-o", out_path.c_str()});
    for (const auto& object : obj_paths) args.push_back(object.c_str());
    for (const auto& library : extra_libs) args.push_back(library.c_str());

    std::string output;
    llvm::raw_string_ostream out(output), errors(error_out);
    error_out.clear();
    const auto result = lld::lldMain(args, out, errors, {{lld::Wasm, &lld::wasm::link}});
    return result.retCode == 0;
}

std::optional<uint64_t> measure_gzip_size(std::string_view bytes) {
    if (!llvm::compression::zlib::isAvailable()) return std::nullopt;
    llvm::SmallVector<uint8_t, 0> compressed;
    llvm::compression::zlib::compress(
        {reinterpret_cast<const uint8_t*>(bytes.data()), bytes.size()}, compressed);
    // Both formats use DEFLATE. Replace the 6-byte zlib framing with the 18-byte gzip framing.
    return compressed.size() + 12;
}

bool measure_wasm_trace_functions(const std::string& path, build::WasmTraceSymbols& symbols,
                                  std::string& error) {
    const auto buffer = llvm::MemoryBuffer::getFile(path, /*IsText=*/false, /*RequiresNullTerminator=*/false);
    if (!buffer) {
        error = buffer.getError().message();
        return false;
    }
    auto failure = llvm::Error::success();
    const llvm::object::WasmObjectFile object((*buffer)->getMemBufferRef(), failure);
    if (failure) {
        error = llvm::toString(std::move(failure));
        return false;
    }
    std::unordered_map<std::string, build::WasmTraceFunction*> names;
    for (auto& fn : symbols.functions) names.emplace("keel_fn_" + fn.name, &fn);
    for (const auto& symbol : object.symbols()) {
        const auto& wasm = object.getWasmSymbol(symbol);
        if (!wasm.isTypeFunction() || wasm.isUndefined()) continue;
        auto name = wasm.Info.Name;
        if (!names.contains(name.str())) name = name.split(".sl").first;
        const auto found = names.find(name.str());
        if (found != names.end()) found->second->raw_bytes += object.getSymbolSize(symbol);
    }
    return true;
}

static std::string native_runtime_archive(const char* built_path, const char* installed_name) {
    namespace fs = std::filesystem;
    const auto executable = LlvmBackend::executable_directory();
    if (!executable.empty()) {
        std::error_code error;
        const auto installed = fs::path(executable).parent_path() / "lib" / installed_name;
        if (fs::is_regular_file(installed, error)) return installed.string();
        const auto adjacent = fs::path(executable) / fs::path(built_path).filename();
        if (fs::is_regular_file(adjacent, error)) return adjacent.string();
    }
    return built_path;
}

static std::vector<std::string> native_runtime_libraries() {
    // These follow user libraries so LLD can extract crypto members for
    // references introduced by those libraries as well as by Keel objects.
    return {native_runtime_archive(KEEL_RT_LIB_PATH, "libkeel_rt.a"),
            native_runtime_archive(KEEL_CRYPTO_RT_LIB_PATH, "libkeel_crypto_rt.a")};
}

std::string LlvmBackend::shared_library_suffix() {
#if defined(__APPLE__)
    return ".dylib";
#elif defined(_WIN32)
    return ".dll";
#else
    return ".so";
#endif
}

std::string LlvmBackend::shared_runtime_library() {
    namespace fs = std::filesystem;
    const auto executable = fs::path(executable_directory());
    const auto filename = fs::path(KEEL_RT_SHARED_PATH).filename();
    const auto cache = build::GlobalCacheLayout(build::resolve_global_cache_root());
    for (const auto& directory : {executable, executable.parent_path() / "lib",
                                 cache.runtime_path(llvm::sys::getDefaultTargetTriple()),
                                 cache.root() / "rt", fs::path(KEEL_RT_SHARED_PATH).parent_path()}) {
        std::error_code error;
        const auto candidate = directory / filename;
        if (!directory.empty() && fs::is_regular_file(candidate, error)) {
#if defined(_WIN32)
            const auto import = directory / fs::path(KEEL_RT_SHARED_LINK_PATH).filename();
            if (!fs::is_regular_file(import, error)) continue;
#endif
            return fs::absolute(candidate).string();
        }
    }
    return {};
}

bool LlvmBackend::wants_dynamic_runtime(const CodegenOptions& opts) noexcept {
    return opts.linkage != LinkageMode::Static && !opts.release_opt && opts.opt_level <= 0;
}

namespace {

bool validate_dynamic_inputs(const std::vector<std::string>& inputs, std::string& error) {
    namespace fs = std::filesystem;
    for (const auto& input : inputs) {
        const auto filename = fs::path(input).filename().string();
        const bool runtime_name = filename.starts_with("libkeel_rt.") ||
            filename.starts_with("keel_rt.") || filename.starts_with("libkeel_rt_core.") ||
            filename.starts_with("libkeel_rt_sys.") || filename.starts_with("libkeel_rt_compact.") ||
            input == "-lkeel_rt";
        if (!runtime_name && filename == std::filesystem::path(KEEL_RT_SHARED_LINK_PATH).filename()) {
            std::error_code error;
            if (fs::equivalent(input, (fs::path(LlvmBackend::shared_runtime_library()).parent_path() /
                                     filename), error)) continue;
        }
        // Also reject copied/renamed archives by their defined runtime ABI.
        bool contains_runtime = false;
        if (!runtime_name) {
            llvm::file_magic magic;
            if (llvm::identify_magic(input, magic) || magic != llvm::file_magic::archive) continue;
            const auto buffer = llvm::MemoryBuffer::getFile(input, false, false);
            if (!buffer) {
                error = "cannot inspect dynamic link archive: " + input;
                return false;
            }
            auto archive = llvm::object::Archive::create((*buffer)->getMemBufferRef());
            if (!archive) {
                error = llvm::toString(archive.takeError());
                return false;
            }
            for (const auto& symbol : (*archive)->symbols()) {
                const auto name = symbol.getName();
                if (name == "keel_rt_domain_boot" || name == "_keel_rt_domain_boot" ||
                    name == "keel_chunk_mgr_create" || name == "_keel_chunk_mgr_create") {
                    contains_runtime = true;
                    break;
                }
            }
        }
        if (runtime_name || contains_runtime) {
            error = "dynamic link cannot embed the static Keel runtime: " + input +
                    " (use libkeel_rt_shared to share runtime state and TLS)";
            return false;
        }
    }
    return true;
}

std::vector<std::string> native_rpaths(const CodegenOptions& opts, const std::string& shared_runtime,
                                       const std::vector<std::string>& libraries) {
    namespace fs = std::filesystem;
    std::vector<std::string> paths;
    const auto add = [&](std::string path) {
        if (!path.empty() && std::ranges::find(paths, path) == paths.end()) paths.push_back(std::move(path));
    };
    if (!shared_runtime.empty()) {
#if defined(__APPLE__)
        add("@loader_path");
#elif !defined(_WIN32)
        add("$ORIGIN");
#endif
        add(fs::path(shared_runtime).parent_path().string());
        const auto executable = fs::path(LlvmBackend::executable_directory());
        if (!executable.empty()) add((executable.parent_path() / "lib").string());
        const auto cache = build::resolve_global_cache_root();
        add(fs::absolute(cache / "rt").string());
        add(fs::absolute(cache / "cas").string());
        for (const auto& library : libraries) {
            const auto path = fs::path(library);
            const auto extension = path.extension().string();
            if (extension == LlvmBackend::shared_library_suffix() || extension == ".lib" ||
                path.filename().string().find(".so.") != std::string::npos) {
                std::error_code error;
                if (fs::is_regular_file(path, error)) add(fs::absolute(path).parent_path().string());
            }
        }
    }
    for (const auto& path : opts.rpaths) add(path);
    return paths;
}

[[maybe_unused]] void append_native_rpaths(std::vector<std::string>& args, const std::vector<std::string>& paths) {
    for (const auto& path : paths) args.insert(args.end(), {"-rpath", path});
}

std::vector<std::string> dynamic_runtime_libraries(const std::string& shared_runtime) {
#if defined(_WIN32)
    const auto runtime = (std::filesystem::path(shared_runtime).parent_path() /
                          std::filesystem::path(KEEL_RT_SHARED_LINK_PATH).filename()).string();
#else
    const auto& runtime = shared_runtime;
#endif
    return {runtime, native_runtime_archive(KEEL_CRYPTO_RT_LIB_PATH, "libkeel_crypto_rt.a")};
}

#if defined(_WIN32)
bool stage_native_dlls(const std::string& executable, const std::vector<std::string>& paths,
                       std::string& error) {
    namespace fs = std::filesystem;
    const auto output = fs::path(executable).parent_path();
    std::vector<fs::path> images{executable};
    std::unordered_set<std::string> seen;
    while (!images.empty()) {
        const auto image = std::move(images.back());
        images.pop_back();
        const auto buffer = llvm::MemoryBuffer::getFile(image.string());
        if (!buffer) {
            error = image.string() + ": " + buffer.getError().message();
            return false;
        }
        auto binary = llvm::object::COFFObjectFile::create((*buffer)->getMemBufferRef());
        if (!binary) {
            error = image.string() + ": " + llvm::toString(binary.takeError());
            return false;
        }
        for (const auto& import : (*binary)->import_directories()) {
            llvm::StringRef name;
            if (auto failure = import.getName(name)) {
                error = image.string() + ": " + llvm::toString(std::move(failure));
                return false;
            }
            if (!seen.insert(name.lower()).second) continue;
            const auto filename = fs::path(name.str()).filename();
            const auto destination = output / filename;
            std::error_code ec;
            fs::path source;
            for (const auto& directory : paths) {
                const auto candidate = fs::path(directory) / filename;
                if (fs::is_regular_file(candidate, ec)) {
                    source = candidate;
                    break;
                }
            }
            if (source.empty() && fs::is_regular_file(destination, ec)) source = destination;
            // DLLs outside the link's search directories are resolved by Windows.
            if (source.empty()) continue;
            if (!fs::equivalent(source, destination, ec) &&
                !fs::copy_file(source, destination, fs::copy_options::overwrite_existing, ec)) {
                error = "cannot stage " + source.string() + " beside " + executable + ": " + ec.message();
                return false;
            }
            images.push_back(std::move(source));
        }
    }
    return true;
}

bool write_native_dll_paths(const std::string& executable, const std::vector<std::string>& paths,
                            std::string& error) {
    const auto sidecar = executable + ".keel-dll-paths";
    std::error_code ignored;
    std::filesystem::remove(sidecar, ignored);
    if (paths.empty()) return true;
    std::ofstream file(sidecar);
    for (const auto& path : paths) file << path << '\n';
    file.close();
    if (file) return true;
    error = "cannot write DLL search paths for " + executable;
    return false;
}
#endif

}  // namespace

static std::string find_wasm_archive(std::string_view name) {
    namespace fs = std::filesystem;
    const auto executable = LlvmBackend::executable_directory();
    const auto build_dir = fs::path(KEEL_RT_LIB_PATH).parent_path();
    for (const auto& dir : {fs::path(executable), fs::path(executable).parent_path() / "lib",
                           build_dir}) {
        std::error_code error;
        if (!dir.empty() && fs::is_regular_file(dir / name, error)) return (dir / name).string();
    }
    return {};
}

std::string wasm_runtime_library(std::string_view target_triple) {
    const auto triple = normalized_target(target_triple);
    if (!triple.isWasm()) return {};
    return find_wasm_archive(triple.isArch64Bit() ? "libkeel_rt_core_wasm64.a" : "libkeel_rt_core_wasm32.a");
}

std::string wasm_runtime_pack(std::string_view target_triple, std::string_view pack, bool pic) {
    const auto triple = normalized_target(target_triple);
    if (!triple.isWasm()) return {};
    return find_wasm_archive("libkeel_rt_" + std::string(pack) + (triple.isArch64Bit() ? "_wasm64" : "_wasm32")
                             + (pic ? "_pic.a" : ".a"));
}

bool append_wasm_archive_exports(const std::string& path, std::vector<std::string>& libraries,
                                 std::string& error) {
    auto buffer = llvm::MemoryBuffer::getFile(path);
    if (!buffer) {
        error = path + ": " + buffer.getError().message();
        return false;
    }
    auto archive = llvm::object::Archive::create((*buffer)->getMemBufferRef());
    if (!archive) {
        error = llvm::toString(archive.takeError());
        return false;
    }
    std::set<std::string> exports;
    llvm::Error children_error = llvm::Error::success();
    for (const auto& child : (*archive)->children(children_error)) {
        auto binary = child.getAsBinary();
        if (!binary) {
            error = llvm::toString(binary.takeError());
            llvm::consumeError(std::move(children_error));
            return false;
        }
        const auto* object = llvm::dyn_cast<llvm::object::WasmObjectFile>(binary->get());
        if (!object) continue;
        for (const auto& symbol : object->symbols()) {
            const auto& wasm = object->getWasmSymbol(symbol);
            if (!wasm.isDefined() || wasm.isBindingLocal() || wasm.isHidden()) continue;
            exports.insert(wasm.Info.Name.str());
        }
    }
    if (children_error) {
        error = llvm::toString(std::move(children_error));
        return false;
    }
    for (const auto& name : exports) libraries.push_back("--export-if-defined=" + name);
    libraries.push_back(path);
    return true;
}

void append_wasm_runtime_libraries(std::string_view target_triple, std::vector<std::string>& libraries) {
    const auto triple = normalized_target(target_triple);
    if (triple.isWasm() && !triple.isArch64Bit() && triple.getOS() == llvm::Triple::WASIp2) {
        if (auto wasi = find_wasm_archive("libkeel_rt_wasip2.a"); !wasi.empty())
            libraries.push_back(std::move(wasi));
    }
    if (auto micro = wasm_runtime_pack(target_triple, "micro", false); !micro.empty()) {
        for (const auto pack : {"gc", "collections", "bytes", "err", "json", "debug"}) {
            if (auto archive = wasm_runtime_pack(target_triple, pack, false); !archive.empty())
                libraries.push_back(std::move(archive));
        }
        libraries.push_back(std::move(micro));
    } else if (auto core = wasm_runtime_library(target_triple); !core.empty()) {
        libraries.push_back(std::move(core));
    }
}

std::vector<std::string> LlvmBackend::bootstrap_link_libraries() {
    namespace fs = std::filesystem;
    const auto name = "keel_backend_libs.rsp";
    std::vector<fs::path> candidates;
    if (const char* configured = std::getenv("KEEL_BACKEND_RSP"); configured && *configured) {
        candidates.emplace_back(configured);
    }
    std::error_code error;
    if (const auto cwd = fs::current_path(error); !error) candidates.push_back(cwd / name);
    candidates.push_back(fs::path(executable_directory()) / name);
    candidates.push_back(fs::path(KEEL_RT_LIB_PATH).parent_path() / name);

    fs::path rsp;
    for (const auto& candidate : candidates) {
        if (fs::is_regular_file(candidate, error)) {
            rsp = candidate;
            break;
        }
    }
    if (rsp.empty()) return {};
    std::ifstream input(rsp);
    std::vector<std::string> libraries;
    std::string line;
    while (std::getline(input, line)) {
        if (!line.empty() && line.back() == '\r') line.pop_back();
        if (line.empty()) continue;
        if (line.front() == '"') {
            std::istringstream entry(line);
            std::string argument;
            if (!(entry >> std::quoted(argument))) return {};
            line = std::move(argument);
        }
        if (!libraries.empty()) {
            auto& previous = libraries.back();
            // The legacy source driver deduplicates entries before passing them to LLD.
            if (previous == "-rpath") {
#if defined(__APPLE__)
                previous = "-Wl,-rpath," + line;
#else
                previous = "--rpath=" + line;
#endif
                continue;
            }
            if (previous == "-L" || previous == "-l" || previous == "-F") {
                previous += line;
                continue;
            }
        }
        libraries.push_back(std::move(line));
    }
    return libraries;
}

namespace {
#if !defined(_WIN32)
bool run_symbol_tool(llvm::StringRef name, llvm::StringRef fallback,
                     llvm::ArrayRef<llvm::StringRef> args, std::string& error) {
    auto tool = llvm::sys::findProgramByName(name, {KEEL_LLVM_TOOLS_DIR});
    if (!tool) tool = llvm::sys::findProgramByName(name);
    if (!tool && !fallback.empty()) tool = llvm::sys::findProgramByName(fallback);
    if (!tool) {
        error = "release symbols require " + name.str();
        return false;
    }
    llvm::SmallVector<llvm::StringRef> argv{*tool};
    argv.append(args.begin(), args.end());
    std::string detail;
    const int result = llvm::sys::ExecuteAndWait(*tool, argv, std::nullopt, {}, 0, 0, &detail);
    if (result == 0) return true;
    error = "release symbol tool " + *tool + " failed (exit " + std::to_string(result) + ")";
    if (!detail.empty()) error += ": " + detail;
    return false;
}

bool write_release_sidecar(const std::string& executable, std::string& error) {
#if defined(__APPLE__)
    const auto sidecar = executable + ".dSYM";
    return run_symbol_tool("dsymutil", "", {executable, "-o", sidecar}, error) &&
           run_symbol_tool("llvm-strip", "strip", {"-S", executable}, error);
#else
    const auto sidecar = executable + ".debug";
    const auto link = "--add-gnu-debuglink=" + sidecar;
    return run_symbol_tool("llvm-objcopy", "objcopy", {"--only-keep-debug", executable, sidecar}, error) &&
           run_symbol_tool("llvm-objcopy", "objcopy", {"--strip-debug", link, executable}, error);
#endif
}
#endif
}  // namespace

bool LlvmBackend::archive_objects(const std::vector<std::string>& objects,
                                  const std::string& output, std::string& error) {
    if (objects.empty()) {
        error = "a static library requires at least one object";
        return false;
    }
    std::vector<const char*> paths;
    paths.reserve(objects.size());
    for (const auto& object : objects) paths.push_back(object.c_str());
    char diagnostic[16384];
    const auto status = keel_llvm_write_archive(output.c_str(), static_cast<int64_t>(paths.size()),
                                                paths.data(), diagnostic, sizeof(diagnostic));
    if (status != 0) error = diagnostic;
    return status == 0;
}

bool LlvmBackend::link_executable(const std::string& obj_path,
                                  const std::string& exe_path,
                                  std::string& error_out,
                                  const std::vector<std::string>& extra_libs,
                                  const CodegenOptions& opts) {
    return link_executable(std::vector<std::string>{obj_path}, exe_path, error_out, extra_libs, opts);
}

bool LlvmBackend::link_executable(const std::vector<std::string>& obj_paths,
                                  const std::string& exe_path,
                                  std::string& error_out,
                                  const std::vector<std::string>& extra_libs,
                                  const CodegenOptions& opts) {
    if (obj_paths.empty()) {
        error_out = "link_executable requires at least one object file";
        return false;
    }
    if (opts.use_mold) {
#if defined(__linux__)
        const bool supported = !wants_dynamic_runtime(opts) || shared_runtime_library().empty();
#else
        const bool supported = false;
#endif
        if (!supported) {
            error_out = "--linker=mold requires a Linux static executable link";
            return false;
        }
    }
    const auto shared_runtime = wants_dynamic_runtime(opts) ? shared_runtime_library() : std::string{};
    if (wants_dynamic_runtime(opts) && shared_runtime.empty() && opts.linkage == LinkageMode::Dynamic) {
        error_out = "dynamic link requires libkeel_rt_shared";
        return false;
    }
    if (!shared_runtime.empty() &&
        (!validate_dynamic_inputs(obj_paths, error_out) || !validate_dynamic_inputs(extra_libs, error_out)))
        return false;
    if (shared_runtime.empty()) {
        for (const auto& library : extra_libs) {
            const auto name = std::filesystem::path(library).filename().string();
            if (name.starts_with("libkeel_rt_shared.") || name.starts_with("keel_rt_shared.") ||
                name.starts_with("libkeel_deps_")) {
                error_out = "static link requires static Keel libraries: " + library;
                return false;
            }
        }
    }
    const auto runtime = shared_runtime.empty() ? native_runtime_libraries()
                                                : dynamic_runtime_libraries(shared_runtime);
    const auto rpaths = native_rpaths(opts, shared_runtime, extra_libs);
    const bool release_sidecar = use_release_line_tables(opts);
    const bool optimized = opts.opt_level < 0 ? opts.release_opt : opts.opt_level > 0;
    std::string compact_runtime;
    if (shared_runtime.empty() && optimized && !release_sidecar) {
        const char* crash_output = std::getenv("KEEL_CRASH_OUT");
        const char* collect_counters = std::getenv("KEEL_BENCH_BUILD");
        if ((!crash_output || !*crash_output) && (!collect_counters || std::string_view(collect_counters) != "1")) {
            compact_runtime = native_runtime_archive(KEEL_RT_COMPACT_LIB_PATH, "libkeel_rt_compact.a");
        }
    }
#if defined(__APPLE__)
    const std::string sdk_path = find_first_existing({
#ifdef KEEL_MACOS_SDK_PATH
        std::string(KEEL_MACOS_SDK_PATH),
#endif
        "/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk",
        "/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk",
    });

    std::vector<std::string> arg_storage;
    arg_storage.push_back("ld64.lld");
    arg_storage.push_back("-arch");
#if defined(__aarch64__) || defined(__arm64__)
    arg_storage.push_back("arm64");
#else
    arg_storage.push_back("x86_64");
#endif
    arg_storage.push_back("-platform_version");
    arg_storage.push_back("macos");
    arg_storage.push_back(KEEL_MACOS_PROGRAM_MIN_VERSION);
    arg_storage.push_back(KEEL_MACOS_PROGRAM_MIN_VERSION);
    if (!sdk_path.empty()) {
        arg_storage.push_back("-syslibroot");
        arg_storage.push_back(sdk_path);
    }
    arg_storage.push_back("-dead_strip");
    arg_storage.push_back("-o");
    arg_storage.push_back(exe_path);
    for (const auto& obj : obj_paths) arg_storage.push_back(obj);
    if (!compact_runtime.empty()) arg_storage.push_back(compact_runtime);
    for (const auto& lib : extra_libs) {
        if (lib.rfind("-Wl,-rpath,", 0) == 0) {
            arg_storage.push_back("-rpath");
            arg_storage.push_back(lib.substr(11));
        } else {
            arg_storage.push_back(lib);
        }
    }
    arg_storage.insert(arg_storage.end(), runtime.begin(), runtime.end());
    append_native_rpaths(arg_storage, rpaths);
    arg_storage.push_back("-lSystem");

    std::vector<const char*> args;
    args.reserve(arg_storage.size());
    for (const auto& a : arg_storage) args.push_back(a.c_str());

    std::string out_buf, err_buf;
    llvm::raw_string_ostream out_os(out_buf);
    llvm::raw_string_ostream err_os(err_buf);

    lld::Result res = lld::lldMain(args, out_os, err_os, {{lld::Darwin, &lld::macho::link}});
    if (res.retCode != 0) {
        error_out = "embedded lld (Mach-O) failed (exit " + std::to_string(res.retCode) + "): " + err_buf;
        return false;
    }
    return !release_sidecar || write_release_sidecar(exe_path, error_out);
#elif defined(_WIN32)
    if (release_sidecar) {
        error_out = "release line-table sidecars require a Mach-O or ELF executable";
        return false;
    }
    std::vector<std::string> arg_storage;
    arg_storage.push_back("lld-link");
    arg_storage.push_back("/nologo");
    arg_storage.push_back("/machine:x64");
    arg_storage.push_back("/subsystem:console");
    arg_storage.push_back("/OPT:REF");
    arg_storage.push_back("/out:" + exe_path);
    if (const char* lib_env = std::getenv("LIB")) {
        std::string libs(lib_env);
        size_t start = 0;
        while (start < libs.size()) {
            size_t sep = libs.find(';', start);
            std::string dir = (sep == std::string::npos) ? libs.substr(start) : libs.substr(start, sep - start);
            if (!dir.empty()) arg_storage.push_back("/libpath:" + dir);
            if (sep == std::string::npos) break;
            start = sep + 1;
        }
    }
    for (const auto& obj : obj_paths) arg_storage.push_back(obj);
    if (!compact_runtime.empty()) arg_storage.push_back(compact_runtime);
    for (const auto& lib : extra_libs) arg_storage.push_back(lib);
    arg_storage.insert(arg_storage.end(), runtime.begin(), runtime.end());
#if defined(KEEL_WIN_CRT_DEBUG) && KEEL_WIN_CRT_DEBUG
    arg_storage.push_back("msvcrtd.lib");
    arg_storage.push_back("vcruntimed.lib");
    arg_storage.push_back("ucrtd.lib");
#else
    arg_storage.push_back("msvcrt.lib");
    arg_storage.push_back("vcruntime.lib");
    arg_storage.push_back("ucrt.lib");
#endif
    arg_storage.push_back("legacy_stdio_definitions.lib");
    arg_storage.push_back("kernel32.lib");
    arg_storage.push_back("ws2_32.lib");

    std::vector<const char*> args;
    args.reserve(arg_storage.size());
    for (const auto& a : arg_storage) args.push_back(a.c_str());

    std::string out_buf, err_buf;
    llvm::raw_string_ostream out_os(out_buf);
    llvm::raw_string_ostream err_os(err_buf);

    lld::Result res = lld::lldMain(args, out_os, err_os, {{lld::WinLink, &lld::coff::link}});
    if (res.retCode != 0) {
        error_out = "embedded lld (COFF) failed (exit " + std::to_string(res.retCode) + "): " + err_buf;
        return false;
    }
    return (shared_runtime.empty() || stage_native_dlls(exe_path, rpaths, error_out)) &&
           write_native_dll_paths(exe_path, rpaths, error_out);
#else
    const std::string scrt1 = find_first_existing({
        "/usr/lib/x86_64-linux-gnu/Scrt1.o",
        "/usr/lib/aarch64-linux-gnu/Scrt1.o",
        "/usr/lib64/Scrt1.o",
        "/usr/lib/Scrt1.o",
    });
    const std::string crti = find_first_existing({
        "/usr/lib/x86_64-linux-gnu/crti.o",
        "/usr/lib/aarch64-linux-gnu/crti.o",
        "/usr/lib64/crti.o",
        "/usr/lib/crti.o",
    });
    const std::string crtn = find_first_existing({
        "/usr/lib/x86_64-linux-gnu/crtn.o",
        "/usr/lib/aarch64-linux-gnu/crtn.o",
        "/usr/lib64/crtn.o",
        "/usr/lib/crtn.o",
    });
    const std::string dyn_linker = find_first_existing({
        "/lib64/ld-linux-x86-64.so.2",
        "/lib/ld-linux-aarch64.so.1",
        "/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2",
    });
    const std::string lib_dir = find_first_existing({
        "/usr/lib/x86_64-linux-gnu",
        "/usr/lib/aarch64-linux-gnu",
        "/usr/lib64",
        "/usr/lib",
    });

    std::vector<std::string> arg_storage;
    if (opts.use_mold) {
        const auto clang = llvm::sys::findProgramByName("clang", {KEEL_LLVM_TOOLS_DIR});
        if (!clang) {
            error_out = "mold linking requires clang";
            return false;
        }
        arg_storage = {*clang, "-fuse-ld=mold", "-pie", "-Wl,--gc-sections", "-o", exe_path};
        if (release_sidecar) arg_storage.push_back("-Wl,--build-id=sha1");
        arg_storage.insert(arg_storage.end(), obj_paths.begin(), obj_paths.end());
        if (!compact_runtime.empty()) arg_storage.push_back(compact_runtime);
        arg_storage.insert(arg_storage.end(), extra_libs.begin(), extra_libs.end());
        arg_storage.insert(arg_storage.end(), runtime.begin(), runtime.end());
        for (const auto& path : rpaths) arg_storage.push_back("-Wl,-rpath," + path);
        arg_storage.insert(arg_storage.end(), {"-pthread", "-ldl"});
        std::vector<llvm::StringRef> args(arg_storage.begin(), arg_storage.end());
        return llvm::sys::ExecuteAndWait(*clang, args, std::nullopt, {}, 0, 0, &error_out) == 0 &&
               (!release_sidecar || write_release_sidecar(exe_path, error_out));
    }
    arg_storage.push_back("ld.lld");
    arg_storage.push_back("-pie");
    arg_storage.push_back("--eh-frame-hdr");
    arg_storage.push_back("--gc-sections");
    if (release_sidecar) arg_storage.push_back("--build-id=sha1");
    if (!dyn_linker.empty()) {
        arg_storage.push_back("-dynamic-linker");
        arg_storage.push_back(dyn_linker);
    }
    arg_storage.push_back("-o");
    arg_storage.push_back(exe_path);
    if (!scrt1.empty()) arg_storage.push_back(scrt1);
    if (!crti.empty()) arg_storage.push_back(crti);
    for (const auto& obj : obj_paths) arg_storage.push_back(obj);
    if (!compact_runtime.empty()) arg_storage.push_back(compact_runtime);
    for (const auto& lib : extra_libs) {
        if (lib.starts_with("-Wl,-rpath,")) arg_storage.insert(arg_storage.end(), {"-rpath", lib.substr(11)});
        else arg_storage.push_back(lib);
    }
    arg_storage.insert(arg_storage.end(), runtime.begin(), runtime.end());
    append_native_rpaths(arg_storage, rpaths);
    if (!lib_dir.empty()) arg_storage.push_back("-L" + lib_dir);
#if defined(KEEL_LINK_LIBDL)
    arg_storage.push_back("-ldl");
#endif
    arg_storage.push_back("--as-needed");
    arg_storage.push_back("-lm");
    arg_storage.push_back("-lc");
    const std::string libgcc_s = find_first_existing({
        "/usr/lib/x86_64-linux-gnu/libgcc_s.so.1",
        "/lib/x86_64-linux-gnu/libgcc_s.so.1",
        "/usr/lib/aarch64-linux-gnu/libgcc_s.so.1",
        "/lib/aarch64-linux-gnu/libgcc_s.so.1",
        "/usr/lib64/libgcc_s.so.1",
        "/lib64/libgcc_s.so.1",
        "/usr/lib/libgcc_s.so.1",
    });
    if (!libgcc_s.empty()) {
        arg_storage.push_back("--as-needed");
        arg_storage.push_back(libgcc_s);
    }
    if (!crtn.empty()) arg_storage.push_back(crtn);

    std::vector<const char*> args;
    args.reserve(arg_storage.size());
    for (const auto& a : arg_storage) args.push_back(a.c_str());

    std::string out_buf, err_buf;
    llvm::raw_string_ostream out_os(out_buf);
    llvm::raw_string_ostream err_os(err_buf);

    lld::Result res = lld::lldMain(args, out_os, err_os, {{lld::Gnu, &lld::elf::link}});
    if (res.retCode != 0) {
        error_out = "embedded lld failed (exit " + std::to_string(res.retCode) + "): " + err_buf;
        return false;
    }
    return !release_sidecar || write_release_sidecar(exe_path, error_out);
#endif
}

bool LlvmBackend::link_shared_library(const std::string& obj_path,
                                      const std::string& lib_path,
                                      std::string& error_out,
                                      const std::vector<std::string>& extra_libs) {
    return link_shared_library(std::vector<std::string>{obj_path}, lib_path, error_out, extra_libs);
}

bool LlvmBackend::link_shared_library(const std::vector<std::string>& obj_paths,
                                      const std::string& lib_path,
                                      std::string& error_out,
                                      const std::vector<std::string>& extra_libs) {
    return link_shared_library(obj_paths, lib_path, error_out, extra_libs, {});
}

bool LlvmBackend::link_shared_library(const std::string& obj_path,
                                      const std::string& lib_path,
                                      std::string& error_out,
                                      const std::vector<std::string>& extra_libs,
                                      const CodegenOptions& opts) {
    return link_shared_library(std::vector<std::string>{obj_path}, lib_path, error_out, extra_libs, opts);
}

bool LlvmBackend::link_shared_library(const std::vector<std::string>& obj_paths,
                                      const std::string& lib_path,
                                      std::string& error_out,
                                      const std::vector<std::string>& extra_libs,
                                      const CodegenOptions& opts) {
    if (obj_paths.empty()) {
        error_out = "link_shared_library requires at least one object file";
        return false;
    }
    if (opts.linkage == LinkageMode::Static || opts.use_mold) {
        error_out = "shared library outputs require dynamic linkage with lld";
        return false;
    }
    if (!validate_dynamic_inputs(obj_paths, error_out) || !validate_dynamic_inputs(extra_libs, error_out))
        return false;
    const auto shared_runtime = shared_runtime_library();
    if (shared_runtime.empty()) {
        error_out = "shared library link requires libkeel_rt_shared";
        return false;
    }
    const auto runtime = dynamic_runtime_libraries(shared_runtime);
    const auto rpaths = native_rpaths(opts, shared_runtime, extra_libs);
    const std::string install_name = opts.shared_install_name.empty()
        ? std::filesystem::path(lib_path).filename().string() : opts.shared_install_name;
#if defined(__APPLE__)
    const std::string sdk_path = find_first_existing({
#ifdef KEEL_MACOS_SDK_PATH
        std::string(KEEL_MACOS_SDK_PATH),
#endif
        "/Library/Developer/CommandLineTools/SDKs/MacOSX.sdk",
        "/Applications/Xcode.app/Contents/Developer/Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk",
    });

    std::vector<std::string> arg_storage;
    arg_storage.push_back("ld64.lld");
    arg_storage.push_back("-dylib");
    arg_storage.push_back("-arch");
#if defined(__aarch64__) || defined(__arm64__)
    arg_storage.push_back("arm64");
#else
    arg_storage.push_back("x86_64");
#endif
    arg_storage.push_back("-platform_version");
    arg_storage.push_back("macos");
    arg_storage.push_back(KEEL_MACOS_PROGRAM_MIN_VERSION);
    arg_storage.push_back(KEEL_MACOS_PROGRAM_MIN_VERSION);
    if (!sdk_path.empty()) {
        arg_storage.push_back("-syslibroot");
        arg_storage.push_back(sdk_path);
    }
    arg_storage.push_back("-install_name");
    arg_storage.push_back(install_name.starts_with('@') ? install_name : "@rpath/" + install_name);
    arg_storage.push_back("-dead_strip");
    arg_storage.push_back("-o");
    arg_storage.push_back(lib_path);
    for (const auto& obj : obj_paths) {
        if (opts.merge_package_archives)
            arg_storage.insert(arg_storage.end(), {"-force_load", obj});
        else
            arg_storage.push_back(obj);
    }
    for (const auto& lib : extra_libs) {
        if (lib.rfind("-Wl,-rpath,", 0) == 0) {
            arg_storage.push_back("-rpath");
            arg_storage.push_back(lib.substr(11));
        } else {
            arg_storage.push_back(lib);
        }
    }
    arg_storage.insert(arg_storage.end(), runtime.begin(), runtime.end());
    append_native_rpaths(arg_storage, rpaths);
    arg_storage.push_back("-lSystem");

    std::vector<const char*> args;
    args.reserve(arg_storage.size());
    for (const auto& a : arg_storage) args.push_back(a.c_str());

    std::string out_buf, err_buf;
    llvm::raw_string_ostream out_os(out_buf);
    llvm::raw_string_ostream err_os(err_buf);

    lld::Result res = lld::lldMain(args, out_os, err_os, {{lld::Darwin, &lld::macho::link}});
    if (res.retCode != 0) {
        error_out = "embedded lld (Mach-O dylib) failed (exit " + std::to_string(res.retCode) +
            "): " + err_buf;
        return false;
    }
    return true;
#elif defined(_WIN32)
    std::vector<std::string> arg_storage;
    arg_storage.push_back("lld-link");
    arg_storage.push_back("/nologo");
    arg_storage.push_back("/machine:x64");
    arg_storage.push_back("/DLL");
    arg_storage.push_back("/OPT:REF");
    arg_storage.push_back("/out:" + lib_path);
    if (const char* lib_env = std::getenv("LIB")) {
        std::string libs(lib_env);
        size_t start = 0;
        while (start < libs.size()) {
            size_t sep = libs.find(';', start);
            std::string dir = (sep == std::string::npos) ? libs.substr(start) : libs.substr(start, sep - start);
            if (!dir.empty()) arg_storage.push_back("/libpath:" + dir);
            if (sep == std::string::npos) break;
            start = sep + 1;
        }
    }
    for (const auto& obj : obj_paths) {
        arg_storage.push_back(opts.merge_package_archives ? "/WHOLEARCHIVE:" + obj : obj);
    }
    for (const auto& lib : extra_libs) arg_storage.push_back(lib);
    arg_storage.insert(arg_storage.end(), runtime.begin(), runtime.end());
#if defined(KEEL_WIN_CRT_DEBUG) && KEEL_WIN_CRT_DEBUG
    arg_storage.push_back("msvcrtd.lib");
    arg_storage.push_back("vcruntimed.lib");
    arg_storage.push_back("ucrtd.lib");
#else
    arg_storage.push_back("msvcrt.lib");
    arg_storage.push_back("vcruntime.lib");
    arg_storage.push_back("ucrt.lib");
#endif
    arg_storage.push_back("legacy_stdio_definitions.lib");
    arg_storage.push_back("kernel32.lib");
    arg_storage.push_back("ws2_32.lib");

    std::vector<const char*> args;
    args.reserve(arg_storage.size());
    for (const auto& a : arg_storage) args.push_back(a.c_str());

    std::string out_buf, err_buf;
    llvm::raw_string_ostream out_os(out_buf);
    llvm::raw_string_ostream err_os(err_buf);

    lld::Result res = lld::lldMain(args, out_os, err_os, {{lld::WinLink, &lld::coff::link}});
    if (res.retCode != 0) {
        error_out = "embedded lld (COFF dll) failed (exit " + std::to_string(res.retCode) +
            "): " + err_buf;
        return false;
    }
    return true;
#else
    const std::string crti = find_first_existing({
        "/usr/lib/x86_64-linux-gnu/crti.o",
        "/usr/lib/aarch64-linux-gnu/crti.o",
        "/usr/lib64/crti.o",
        "/usr/lib/crti.o",
    });
    const std::string crtn = find_first_existing({
        "/usr/lib/x86_64-linux-gnu/crtn.o",
        "/usr/lib/aarch64-linux-gnu/crtn.o",
        "/usr/lib64/crtn.o",
        "/usr/lib/crtn.o",
    });
    const std::string lib_dir = find_first_existing({
        "/usr/lib/x86_64-linux-gnu",
        "/usr/lib/aarch64-linux-gnu",
        "/usr/lib64",
        "/usr/lib",
    });

    std::vector<std::string> arg_storage;
    arg_storage.push_back("ld.lld");
    arg_storage.push_back("-shared");
    arg_storage.push_back("--eh-frame-hdr");
    arg_storage.push_back("--gc-sections");
    if (!opts.merge_package_archives) arg_storage.push_back("--exclude-libs=ALL");
    arg_storage.push_back("-soname");
    arg_storage.push_back(install_name);
    arg_storage.push_back("-o");
    arg_storage.push_back(lib_path);
    if (!crti.empty()) arg_storage.push_back(crti);
    if (opts.merge_package_archives) arg_storage.push_back("--whole-archive");
    for (const auto& obj : obj_paths) arg_storage.push_back(obj);
    if (opts.merge_package_archives) arg_storage.push_back("--no-whole-archive");
    for (const auto& lib : extra_libs) {
        if (lib.starts_with("-Wl,-rpath,")) arg_storage.insert(arg_storage.end(), {"-rpath", lib.substr(11)});
        else arg_storage.push_back(lib);
    }
    append_native_rpaths(arg_storage, rpaths);
    if (opts.merge_package_archives) arg_storage.insert(arg_storage.end(), {"-z", "defs"});
    arg_storage.insert(arg_storage.end(), runtime.begin(), runtime.end());
    if (!lib_dir.empty()) arg_storage.push_back("-L" + lib_dir);
    arg_storage.push_back("-lpthread");
#if defined(KEEL_LINK_LIBDL)
    arg_storage.push_back("-ldl");
#endif
    arg_storage.push_back("-lm");
    arg_storage.push_back("-lc");
    if (!crtn.empty()) arg_storage.push_back(crtn);

    std::vector<const char*> args;
    args.reserve(arg_storage.size());
    for (const auto& a : arg_storage) args.push_back(a.c_str());

    std::string out_buf, err_buf;
    llvm::raw_string_ostream out_os(out_buf);
    llvm::raw_string_ostream err_os(err_buf);

    lld::Result res = lld::lldMain(args, out_os, err_os, {{lld::Gnu, &lld::elf::link}});
    if (res.retCode != 0) {
        error_out = "embedded lld (ELF shared) failed (exit " + std::to_string(res.retCode) +
            "): " + err_buf;
        return false;
    }
    return true;
#endif
}


namespace {

struct KirError {
    std::string message;
};

struct KirModuleSource {
    std::string global_text;
    std::unordered_map<std::string, std::string> function_text;
    KirSourceLocationTable locations;
    KirModuleContracts contracts;
};

class KirLine {
public:
    KirLine(std::string_view text, size_t number) : rest_(text), number_(number) {}

    char peek() {
        const auto first = rest_.find_first_not_of(" \t\r");
        rest_.remove_prefix(first == std::string_view::npos ? rest_.size() : first);
        return rest_.empty() ? '\0' : rest_.front();
    }

    bool take(char c) {
        if (peek() != c) return false;
        rest_.remove_prefix(1);
        return true;
    }

    void expect(char c) {
        if (!take(c)) fail(std::string("expected '") + c + "'");
    }

    std::string word(std::string_view extra_delimiters = {}) {
        peek();
        const auto end = rest_.find_first_of(" \t\r()[]\"");
        const auto extra = rest_.find_first_of(extra_delimiters);
        const auto count = std::min({end, extra, rest_.size()});
        if (count == 0) fail("expected an operand");
        std::string value(rest_.substr(0, count));
        rest_.remove_prefix(count);
        return value;
    }

    std::string quoted() {
        expect('"');
        std::string value;
        while (!rest_.empty()) {
            char c = rest_.front();
            rest_.remove_prefix(1);
            if (c == '"') return value;
            if (c == '\\' && !rest_.empty()) {
                c = rest_.front();
                rest_.remove_prefix(1);
                if (c == '0') c = '\0';
                else if (c == 'n') c = '\n';
                else if (c == 't') c = '\t';
                else if (c == 'r') c = '\r';
            }
            value.push_back(c);
        }
        fail("unterminated string literal");
    }

    void end() {
        if (peek()) fail("unexpected trailing operands");
    }

    [[noreturn]] void fail(const std::string& message) const {
        throw KirError{"line " + std::to_string(number_) + ": " + message};
    }

private:
    std::string_view rest_;
    size_t number_;
};

class KirDeserializer {
    using Type = kir::SemTypeId;
    using Body = std::vector<ir::IrStmtPtr>;
    using PatKind = ir::IrMatchArm::PatKind;

    struct MatchPattern {
        PatKind kind;
        int64_t tag = 0;
        int32_t member = -1;

        bool operator==(const MatchPattern&) const = default;
    };
    struct MatchFacts {
        const ir::IrVar* variable;
        std::optional<MatchPattern> required;
        std::vector<MatchPattern> excluded;
    };

    struct Branch {
        Body stmts;
        ir::IrExprPtr tail;
    };
    struct Signature {
        Type ret;
        std::vector<Type> params;
        bool runtime = false;
    };
    struct Binding {
        std::string name;
        Type type;
    };
    using Variables = std::unordered_map<std::string, Binding>;
    // Existing KIR defers are also consumed by the stackless transform.
    // Their lexical bodies run before a suspended frame is released.
    struct DeferredBlock {
        std::variant<size_t, KirLine> start;
        Variables vars;
    };
    using Cleanup = std::variant<DeferredBlock, ir::IrMemPop, ir::IrContextPop>;
    struct Scope {
        Variables vars;
        std::vector<Cleanup> cleanups;
        std::optional<size_t> loop_base;
        bool in_defer = false;
    };
    struct Line {
        std::string_view text;
        size_t number;
    };
    struct FunctionBody {
        size_t function;
        size_t start;
    };

public:
    KirDeserializer(std::string_view text, kir::TypePool& types, ir::IrModule& module,
                    KirModuleSource* source)
        : tp_(types), mod_(module), source_(source) {
        for (size_t number = 1; !text.empty(); ++number) {
            const auto end = text.find('\n');
            const auto line = text.substr(0, end);
            text.remove_prefix(end == text.npos ? text.size() : end + 1);
            const auto first = line.find_first_not_of(" \t\r");
            if (first == std::string::npos) continue;
            std::string_view content(line);
            content.remove_prefix(first);
            if (content.front() == ';') {
                record_comment(content.substr(1), number);
                continue;
            }
            lines_.push_back({line, number});
        }
    }

    void parse() {
        parse_declarations();
        parse_bodies();
    }

    void parse_declarations() {
        auto header = line_at(0);
        if (!header.peek() || header.word() != "KIR") header.fail("expected a KIR header");
        const auto version = header.word();
        if (version != "1" && version != "2") header.fail("unsupported KIR version " + version);
        header.end();
        legacy_ = version == "1";
        mod_.package_name = "stage1_kir";
        mod_.types = &tp_;
        register_runtime();
        // Register aggregate names before resolving any field or signature types.
        for (size_t i = 1; i < lines_.size(); ++i) {
            auto line = line_at(i);
            const auto key = line.word();
            if (key == "FN") {
                i = skip_function(i + 1);
            } else if (!legacy_ && (key == "STRUCT" || key == "STRUCT_C" || key == "ENUM" || key == "TRAIT")) {
                declare_type(key, line);
            }
        }

        if (!legacy_) register_template_aggregates();

        // Resolve slot aliases before parsing bodies so record order is immaterial.
        for (size_t i = 1; !legacy_ && i < lines_.size(); ++i) {
            auto line = line_at(i);
            const auto key = line.word();
            if (key == "FN") i = skip_function(i + 1);
            else if (key == "CTX_SLOT") {
                const auto alias = line.word();
                const auto fingerprint = line.quoted();
                const auto canonical_name = line.quoted();
                line.end();
                if (fingerprint.empty() || canonical_name.empty() ||
                    !context_aliases_.emplace(alias, keel_semantic_type_id_64(fingerprint, canonical_name)).second)
                    line.fail("invalid or duplicate context slot alias " + alias);
            }
        }
        std::vector<size_t> vtables;
        std::vector<size_t> attributes;
        for (size_t i = 1; i < lines_.size(); ++i) {
            auto line = line_at(i);
            const auto key = line.word();
            if (key == "EXT" || key == "FN") {
                if (key == "EXT") {
                    declare_function(line, true);
                } else {
                    const auto start = i;
                    bodies_.push_back({mod_.functions.size(), i + 1});
                    declare_function(line, false);
                    const auto function_name = mod_.functions.back().name;
                    i = skip_function(i + 1);
                    function_ranges_.push_back({start, i, function_name});
                }
            } else if (!legacy_ && (key == "STRUCT" || key == "STRUCT_C" || key == "ENUM" || key == "TRAIT")) {
                define_type(key, line);
            } else if (!legacy_ && key == "ATTR") {
                attributes.push_back(i);
            } else if (!legacy_ && key == "VTABLE") {
                vtables.push_back(i);
            } else if (!legacy_ && key == "CTX_KEY") {
                const auto id = context_id(line);
                check_context_type(id, parse_ty(line), line);
                line.end();
            } else if (!legacy_ && key == "CTX_SLOT") {
                // Resolved before declarations.
            } else if (!legacy_ && key == "PACKAGE") {
                if (has_package_) line.fail("duplicate package declaration");
                mod_.package_name = line.quoted();
                if (mod_.package_name.empty()) line.fail("empty package name");
                has_package_ = true;
                line.end();
            } else {
                line.fail("unexpected KIR directive " + key);
            }
        }
        for (auto index : attributes) {
            auto line = line_at(index);
            line.word();
            apply_attribute(line);
        }
        for (const auto& fn : mod_.functions) {
            const auto effect = suspension_contracts_.find(fn.name);
            if (effect != suspension_contracts_.end() && effect->second && !fn.export_symbol.empty())
                throw KirError{"may_suspend function " + fn.name + " already has a stackless export"};
        }
        if (source_) source_->contracts.may_suspend = std::move(suspension_contracts_);
        validate_aggregate_layouts();
        for (const auto i : vtables) {
            auto line = line_at(i);
            line.word();
            parse_vtable(line);
        }
        record_source();
    }

    void parse_bodies(const std::function<bool(size_t)>& include = {}) {
        for (const auto& body : bodies_) {
            if (include && !include(body.function)) continue;
            auto& fn = mod_.functions[body.function];
            return_type_ = fn.ret_type;
            parameter_types_.clear();
            for (const auto& param : fn.params) parameter_types_.push_back(param.type);
            assignments_.clear();
            Scope scope;
            for (auto& param : fn.params) {
                param.name = bind(scope, param.name, param.type);
            }
            size_t i = body.start;
            fn.body = parse_block(i, std::move(scope), {"ENDFN"});
            expect_directive(i, "ENDFN");
        }
        apply_c_array_types();
    }

    bool can_defer_bodies() const { return !legacy_ && c_arrays_.empty(); }

    void apply_c_array_types() {
        // Only flat declarations become native [N]T values. The legacy tree
        // keeps its recursive struct layout for Stage-0/Stage-1 compatibility.
        for (const auto& [type, array] : c_arrays_) {
            auto* structure = std::get_if<kir::StructTypeSem>(&tp_.get(type).kind);
            if (structure && structure->fields.empty()) tp_.get(type).kind = array;
        }
    }

    kir::TypePool c_layout_types() const {
        auto types = tp_;
        for (const auto& [id, array] : c_arrays_) types.get(id).kind = array;
        return types;
    }

    Type layout_type(std::string_view text) {
        KirLine line(text, 1);
        const auto type = parse_ty(line);
        line.end();
        return type;
    }

private:
    struct SourceComment {
        size_t source_line;
        enum class Kind { File, Loc };
        Kind kind;
        uint32_t file_id = 0;
        uint32_t line = 0;
        uint32_t column = 0;
        std::string path;
        bool is_pub = false;
    };
    struct FunctionRange {
        size_t first_line;
        size_t last_line;
        std::string name;
    };

    static void trim_left(std::string_view& text) {
        while (!text.empty() && (text.front() == ' ' || text.front() == '\t')) text.remove_prefix(1);
    }

    static bool parse_u32(std::string_view& text, uint32_t& value) {
        trim_left(text);
        const auto* first = text.data();
        const auto* last = text.data() + text.size();
        const auto result = std::from_chars(first, last, value);
        if (result.ec != std::errc{} || result.ptr == first) return false;
        text.remove_prefix(static_cast<size_t>(result.ptr - first));
        return true;
    }

    static bool parse_quoted(std::string_view& text, std::string& value) {
        trim_left(text);
        if (text.empty() || text.front() != '"') return false;
        text.remove_prefix(1);
        value.clear();
        while (!text.empty()) {
            char c = text.front();
            text.remove_prefix(1);
            if (c == '"') return true;
            if (c == '\\' && !text.empty()) {
                c = text.front();
                text.remove_prefix(1);
                if (c == 'n') c = '\n';
                else if (c == 't') c = '\t';
                else if (c == 'r') c = '\r';
            }
            value.push_back(c);
        }
        return false;
    }

    void record_comment(std::string_view text, size_t number) {
        trim_left(text);
        const auto directive = [&](std::string_view name) {
            return text.starts_with(name) &&
                (text.size() == name.size() || text[name.size()] == ' ' || text[name.size()] == '\t');
        };
        if (directive("@file")) {
            text.remove_prefix(5);
            SourceComment comment{number, SourceComment::Kind::File, 0, 0, 0, {}};
            if (!parse_u32(text, comment.file_id) || !parse_quoted(text, comment.path)) return;
            file_paths_.insert_or_assign(comment.file_id, comment.path);
            comments_.push_back(std::move(comment));
        } else if (directive("@loc")) {
            text.remove_prefix(4);
            SourceComment comment{number, SourceComment::Kind::Loc, 0, 0, 0, {}};
            if (!parse_u32(text, comment.file_id) || !parse_u32(text, comment.line) ||
                !parse_u32(text, comment.column)) return;
            trim_left(text);
            comment.is_pub = text == "pub";
            comments_.push_back(std::move(comment));
        } else if (source_ && directive("@wasm-package")) {
            text.remove_prefix(std::string_view("@wasm-package").size());
            trim_left(text);
            const auto separator = text.find_first_of(" \t");
            if (separator == text.npos) return;
            const std::string package(text.substr(0, separator));
            text.remove_prefix(separator);
            trim_left(text);
            if (text.size() == 64 && std::ranges::all_of(text, [](char c) {
                    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f');
                }))
                source_->contracts.wasm_package_contracts.emplace(package, text);
        } else if (source_ && directive("@specialization")) {
            text.remove_prefix(std::string_view("@specialization").size());
            trim_left(text);
            const auto space = text.find_first_of(" \t");
            if (space == text.npos || space == 0) return;
            const std::string symbol(text.substr(0, space));
            text.remove_prefix(space);
            std::string specialization;
            if (parse_quoted(text, specialization) && !specialization.empty())
                source_->contracts.generic_specializations.emplace(symbol, std::move(specialization));
        }
    }

    void record_source() {
        if (!source_) return;
        if (!file_paths_.empty()) {
            uint32_t max_file = 0;
            for (const auto& [id, path] : file_paths_) max_file = std::max(max_file, id);
            source_->locations.files.resize(max_file + 1);
            for (const auto& [id, path] : file_paths_) source_->locations.files[id] = path;
        }

        size_t comment_index = 0;
        for (const auto& range : function_ranges_) {
            std::string text;
            for (size_t i = range.first_line; i <= range.last_line && i < lines_.size(); ++i) {
                if (!text.empty()) text.push_back('\n');
                text += lines_[i].text;
            }
            source_->function_text.emplace(range.name, std::move(text));

            KirFunctionSourceLocations locations;
            const auto first = lines_[range.first_line].number;
            const auto last = lines_[range.last_line].number;
            const SourceComment* declaration = nullptr;
            while (comment_index < comments_.size() && comments_[comment_index].source_line <= last) {
                const auto& comment = comments_[comment_index++];
                if (comment.kind != SourceComment::Kind::Loc) continue;
                if (comment.source_line <= first) {
                    if (comment.source_line < first) declaration = &comment;
                    continue;
                }
                KirSourceLocation location{comment.file_id, comment.line, comment.column};
                if (locations.instructions.empty()) {
                    locations.first = location;
                    if (const auto* file = source_->locations.file(comment.file_id)) locations.file = *file;
                }
                locations.instructions.push_back(location);
            }
            if (declaration) {
                locations.first = {declaration->file_id, declaration->line, declaration->column};
                locations.is_pub = declaration->is_pub;
                locations.file.clear();
                if (const auto* file = source_->locations.file(declaration->file_id)) locations.file = *file;
            }
            source_->locations.functions.insert_or_assign(range.name, std::move(locations));
        }

        size_t cursor = 0;
        for (const auto& range : function_ranges_) {
            for (; cursor < range.first_line && cursor < lines_.size(); ++cursor) {
                if (!source_->global_text.empty()) source_->global_text.push_back('\n');
                source_->global_text += lines_[cursor].text;
            }
            cursor = std::max(cursor, range.last_line + 1);
        }
        for (; cursor < lines_.size(); ++cursor) {
            if (!source_->global_text.empty()) source_->global_text.push_back('\n');
            source_->global_text += lines_[cursor].text;
        }
    }

    kir::TypePool& tp_;
    ir::IrModule& mod_;
    KirModuleSource* source_;
    std::vector<Line> lines_;
    std::vector<FunctionBody> bodies_;
    std::vector<SourceComment> comments_;
    std::vector<FunctionRange> function_ranges_;
    std::unordered_map<uint32_t, std::string> file_paths_;
    std::unordered_map<std::string, Type> structs_;
    std::unordered_map<std::string, Type> enums_;
    std::unordered_map<std::string, std::vector<std::pair<std::string, Signature>>> traits_;
    std::unordered_map<std::string, Signature> functions_;
    std::unordered_map<Type, Signature> closures_;
    std::unordered_map<uint64_t, Type> context_types_;
    std::unordered_map<std::string, uint64_t> context_aliases_;
    std::unordered_map<std::string, bool> trait_visibility_;
    std::unordered_map<std::string, bool> suspension_contracts_;
    bool has_package_ = false;
    std::unordered_map<Type, kir::FixedArraySem> c_arrays_;
    bool legacy_ = false;
    bool cleanup_push_compatibility_ = false;
    Type return_type_ = kir::kInvalidType;
    kir::TemplateTypes template_types_{};
    std::vector<Type> parameter_types_;
    size_t next_binding_ = 0;
    std::vector<std::string> assignments_;

    KirLine line_at(size_t i) const {
        if (i == lines_.size()) return KirLine({}, lines_.empty() ? 1 : lines_.back().number + 1);
        return KirLine(lines_[i].text, lines_[i].number);
    }

    size_t skip_function(size_t i) const {
        for (; i < lines_.size(); ++i) {
            auto line = line_at(i);
            const auto key = line.word();
            if (key == "ENDFN") {
                line.end();
                return i;
            }
            if (key == "FN") line.fail("expected ENDFN before starting a function");
        }
        line_at(i).fail("missing ENDFN");
    }

    void expect_directive(size_t& i, const char* expected) const {
        auto line = line_at(i);
        if (!line.peek() || line.word() != expected) line.fail(std::string("expected ") + expected);
        line.end();
        ++i;
    }

    template <typename T>
    const T* as(Type type) const {
        return std::get_if<T>(&tp_.get(type).kind);
    }

    template <typename Map>
    const auto& lookup(const Map& map, const std::string& name, KirLine& line, const char* kind) const {
        const auto it = map.find(name);
        if (it == map.end()) line.fail(std::string("unknown ") + kind + " " + name);
        return it->second;
    }

    Type parse_ty(KirLine& line) {
        if (legacy_) {
            const auto name = line.word();
            if (name == "i64") return tp_.i64_type();
            if (name == "str" || name == "String") return tp_.string_type();
            if (name == "bool") return tp_.bool_type();
            return tp_.void_type();
        }
        if (line.take('(')) {
            const auto type = parse_ty(line);
            line.expect(')');
            return type;
        }
        const auto name = line.word(":,");
        if (name == "i8") return tp_.i8_type();
        if (name == "i16") return tp_.i16_type();
        if (name == "i32") return tp_.i32_type();
        if (name == "i64") return tp_.i64_type();
        if (name == "i128") return tp_.i128_type();
        if (name == "u8") return tp_.u8_type();
        if (name == "u16") return tp_.u16_type();
        if (name == "u32") return tp_.u32_type();
        if (name == "u64") return tp_.u64_type();
        if (name == "u128") return tp_.u128_type();
        if (name == "isize") return tp_.isize_type();
        if (name == "usize") return tp_.usize_type();
        if (name == "f32") return tp_.f32_type();
        if (name == "f64") return tp_.f64_type();
        if (name == "char") return tp_.char_type();
        if (name == "str" || name == "String") return tp_.string_type();
        if (name == "bool") return tp_.bool_type();
        if (name == "void") return tp_.void_type();
        if (name == "mem") return tp_.arena_mgr_type();
        if (name == "closure" || name == "fnptr") {
            line.expect(':');
            auto params = parameter_types(line);
            line.expect(':');
            auto result = parse_ty(line);
            if (name == "fnptr") return tp_.make_function(std::move(params), result, 0, true);
            for (const auto& [type, sig] : closures_) {
                if (sig.ret == result && sig.params == params) return type;
            }
            const auto ptr = tp_.make_raw_pointer(tp_.void_type(), false);
            auto shape = kir::StructTypeSem{};
            shape.name = "$kir.closure." + std::to_string(tp_.size());
            shape.fields = {{"entry", ptr}, {"env", ptr}};
            const auto type = tp_.add(kir::SemType{std::move(shape)});
            closures_.emplace(type, Signature{result, std::move(params)});
            return type;
        }
        if (name == "ptr" || name == "ptr_mut") {
            line.expect(':');
            return tp_.make_raw_pointer(parse_ty(line), name == "ptr_mut");
        }
        if (!legacy_ && (name == "slice" || name == "slice_mut")) {
            line.expect(':');
            const auto element = parse_ty(line);
            require_value(element, line);
            return tp_.make_slice(element, name == "slice_mut");
        }
        if (name == "struct" || name == "enum" || name == "dyn") {
            line.expect(':');
            const auto target = line.word(":,");
            if (name == "struct") return lookup(structs_, target, line, "struct");
            if (name == "enum") return lookup(enums_, target, line, "enum");
            lookup(traits_, target, line, "trait");
            return tp_.make_dyn_trait(target);
        }
        if (name == "heap" || name == "ref" || name == "REF" || name == "opt" ||
            name == "opt_ref" || name == "OPT_REF" || name == "res" || name == "errunion") {
            if (name == "ref" || name == "REF" || name == "opt_ref" || name == "OPT_REF") line.take(':');
            else line.expect(':');
            const auto inner = parse_ty(line);
            if (name == "opt_ref" || name == "OPT_REF") {
                require_value(inner, line);
                return tp_.make_option(tp_.is_heap_ref(inner) ? inner : tp_.make_heap_ref(inner));
            }
            if (name == "heap" || name == "ref" || name == "REF") {
                require_value(inner, line);
                return tp_.make_heap_ref(inner);
            }
            if (name == "opt") {
                require_value(inner, line);
                return tp_.make_option(inner);
            }
            if (name == "res") {
                line.expect(':');
                return tp_.make_result(inner, parse_ty(line));
            }
            if (line.take(':')) return tp_.make_result(inner, parse_error_union(line, parse_error_member(line)));
            if (!as<kir::EnumTypeSem>(inner)) line.fail("expected error enum members");
            return parse_error_union(line, inner);
        }
        if (const auto it = structs_.find(name); it != structs_.end()) return it->second;
        if (const auto it = enums_.find(name); it != enums_.end()) return it->second;
        line.fail("unknown type " + name);
    }

    Type parse_error_member(KirLine& line) {
        const auto name = line.word(":,");
        if (name != "enum") return lookup(enums_, name, line, "error enum");
        line.expect(':');
        return lookup(enums_, line.word(":,"), line, "error enum");
    }

    Type parse_error_union(KirLine& line, Type first) {
        // A comma followed by an enum type continues the error member list.
        // Parentheses delimit an error union used in a comma-separated type list.
        std::vector<Type> members{first};
        auto next = line;
        while (next.take(',') && next.peek() != '(' && next.peek() != ')') {
            auto name_cursor = next;
            const auto member = name_cursor.word(":,");
            if (member != "enum" && (!enums_.contains(member) || name_cursor.peek() == ':')) break;
            members.push_back(parse_error_member(next));
            line = next;
        }
        return tp_.make_error_union(std::move(members));
    }

    void require_value(Type ty, KirLine& line) const {
        if (ty == tp_.void_type()) line.fail("expected a non-void type");
    }

    bool assignable(Type expected, Type actual) const {
        if (expected == actual || tp_.error_union_member_index(expected, actual) >= 0) return true;
        if (tp_.is_error_union(expected) && tp_.is_error_union(actual)) return tp_.compatible(expected, actual);
        if (const auto* dst = as<kir::ResultTypeSem>(expected)) {
            if (const auto* src = as<kir::ResultTypeSem>(actual)) {
                return assignable(dst->ok, src->ok) && assignable(dst->err, src->err);
            }
        }
        return false;
    }

    void check_type(Type expected, Type actual, KirLine& line) const {
        if (!legacy_ && expected != actual) {
            line.fail("expected " + tp_.to_string(expected) + ", got " + tp_.to_string(actual));
        }
    }

    void check_assignment(Type expected, Type actual, KirLine& line) const {
        if (!legacy_ && !assignable(expected, actual)) check_type(expected, actual, line);
    }

    Type binding_type(Type expected, KirLine& line) {
        auto type = parse_ty(line);
        if (tp_.is_error_union(expected)) {
            // An error binding can use the error component of a Result descriptor.
            if (const auto* result = as<kir::ResultTypeSem>(type)) type = result->err;
        }
        check_type(expected, type, line);
        return type;
    }

    template <typename ParseItem>
    void declaration_list(KirLine& line, ParseItem parse_item) {
        const bool bracketed = !legacy_ && line.take('[');
        while (line.peek() && (!bracketed || line.peek() != ']')) parse_item();
        if (bracketed) line.expect(']');
        line.end();
    }

    std::vector<Type> parameter_types(KirLine& line) {
        line.expect('(');
        std::vector<Type> params;
        if (line.take(')')) return params;
        do {
            const auto type = parse_ty(line);
            require_value(type, line);
            params.push_back(type);
        } while (line.take(','));
        line.expect(')');
        return params;
    }

    void declare_type(const std::string& key, KirLine& line) {
        const auto name = line.word(":,");
        if (key == "TRAIT") {
            if (!traits_.try_emplace(name).second) line.fail("duplicate trait " + name);
            return;
        }
        if (structs_.contains(name) || enums_.contains(name)) line.fail("duplicate aggregate " + name);
        if (key == "ENUM") {
            const auto type = tp_.add(kir::SemType{kir::EnumTypeSem{.name = name}});
            enums_.emplace(name, type);
            mod_.enum_types.push_back(type);
        } else {
            kir::StructTypeSem type;
            type.name = name;
            type.is_repr_c = key == "STRUCT_C";
            const auto id = tp_.add(kir::SemType{std::move(type)});
            structs_.emplace(name, id);
            mod_.struct_types.push_back(id);
        }
    }

    void define_type(const std::string& key, KirLine& line) {
        const auto name = line.word(":,");
        if (key == "ENUM") {
            std::vector<kir::EnumVariantSem> variants;
            declaration_list(line, [&] {
                auto variant = line.word();
                if (std::ranges::any_of(variants, [&](const auto& v) { return v.name == variant; })) {
                    line.fail("duplicate variant " + variant);
                }
                auto payload = line.peek() == '(' ? parameter_types(line) : std::vector<Type>{};
                variants.push_back({std::move(variant), std::move(payload)});
            });
            std::get<kir::EnumTypeSem>(tp_.get(enums_.at(name)).kind).variants = std::move(variants);
        } else if (key == "TRAIT") {
            auto& methods = traits_.at(name);
            declaration_list(line, [&] {
                auto method = line.word();
                if (std::ranges::any_of(methods, [&](const auto& m) { return m.first == method; })) {
                    line.fail("duplicate trait method " + method);
                }
                // Like Stage-0 TraitMethodSig, the signature excludes the implicit receiver.
                auto params = parameter_types(line);
                line.expect('-');
                line.expect('>');
                methods.emplace_back(std::move(method), Signature{parse_ty(line), std::move(params)});
            });
        } else {
            std::vector<kir::StructFieldSem> fields;
            declaration_list(line, [&] {
                auto field = line.word(":");
                line.expect(':');
                if (std::ranges::any_of(fields, [&](const auto& f) { return f.name == field; })) {
                    line.fail("duplicate field " + field);
                }
                const auto type = parse_ty(line);
                require_value(type, line);
                fields.push_back({std::move(field), type});
            });
            std::get<kir::StructTypeSem>(tp_.get(structs_.at(name)).kind).fields = std::move(fields);
        }
    }

    void register_template_aggregates() {
        const auto param = enums_.find("SqlParam");
        const auto query = structs_.find("SqlQuery");
        const auto command = structs_.find("CmdSpec");
        if (param != enums_.end() && query != structs_.end() && command != structs_.end()) {
            template_types_ = {param->second, query->second, command->second};
            return;
        }
        template_types_ = kir::register_template_types(tp_);
        // Legacy KIR can carry arbitrary user-defined aggregate names. Template opcodes
        // check the intrinsic shapes before operating on an explicitly declared name.
        template_types_.sql_param = enums_.try_emplace("SqlParam", template_types_.sql_param).first->second;
        template_types_.sql_query = structs_.try_emplace("SqlQuery", template_types_.sql_query).first->second;
        template_types_.command = structs_.try_emplace("CmdSpec", template_types_.command).first->second;
    }

    void require_template_shape(bool sql, KirLine& line) {
        const auto* aggregate = as<kir::StructTypeSem>(sql ? template_types_.sql_query : template_types_.command);
        const auto& fields = aggregate->fields;
        if (fields.size() != 2 || fields[0].type != tp_.string_type() ||
            fields[0].name != (sql ? "sql" : "program") || fields[1].name != (sql ? "params" : "argv")) {
            line.fail("incompatible template aggregate");
        }
        const auto* slice = tp_.slice(fields[1].type);
        if (!slice || slice->element != (sql ? template_types_.sql_param : tp_.string_type()))
            line.fail("incompatible template parameter slice");
        if (!sql) return;
        const std::pair<std::string_view, Type> expected[] = {
            {"Signed", tp_.i64_type()}, {"Unsigned", tp_.u64_type()}, {"Real", tp_.f64_type()},
            {"Bool", tp_.bool_type()}, {"Text", tp_.string_type()}, {"Character", tp_.char_type()},
        };
        const auto* parameter = as<kir::EnumTypeSem>(template_types_.sql_param);
        if (parameter->variants.size() != std::size(expected)) line.fail("incompatible SqlParam variants");
        for (size_t i = 0; i < std::size(expected); ++i) {
            const auto& variant = parameter->variants[i];
            if (variant.name != expected[i].first || variant.payload_types != std::vector<Type>{expected[i].second})
                line.fail("incompatible SqlParam payload");
        }
    }

    void apply_attribute(KirLine& line) {
        const auto subject = line.word();
        const auto name = line.word();
        const auto attribute = line.word();
        if (subject == "fn") {
            const auto found = std::ranges::find(mod_.functions, name, &ir::IrFunction::name);
            if (found == mod_.functions.end()) line.fail("unknown function " + name);
            auto& fn = *found;
            using Inline = ir::IrFunction::Inline;
            if (attribute == "inlinehint" || attribute == "alwaysinline" || attribute == "noinline") {
                if (fn.inline_mode != Inline::Default) line.fail("conflicting inline attributes");
                fn.inline_mode = attribute == "inlinehint" ? Inline::Hint :
                    attribute == "alwaysinline" ? Inline::Always : Inline::Never;
            } else if (attribute == "hot" || attribute == "cold") {
                if (fn.hot || fn.cold) line.fail("conflicting temperature attributes");
                fn.hot = attribute == "hot";
                fn.cold = !fn.hot;
            } else if (attribute == "may_suspend" || attribute == "no_suspend") {
                if (!suspension_contracts_.emplace(name, attribute == "may_suspend").second)
                    line.fail("duplicate suspension contract " + name);
            } else if (attribute == "borrow_mut_self") {
                if (fn.is_extern || fn.borrow_mut_self || !fn.export_symbol.empty() || fn.params.empty() ||
                    !as<kir::StructTypeSem>(fn.params[0].type)) line.fail("invalid borrowed receiver ABI");
                fn.borrow_mut_self = true;
            } else if (attribute == "wasm_math_intrinsic") {
                if (!fn.is_extern || fn.wasm_math_intrinsic) line.fail("invalid or duplicate wasm math intrinsic");
                fn.wasm_math_intrinsic = true;
            } else if (attribute == "export") {
                auto symbol = line.quoted();
                if (symbol.empty() || symbol == "main" || symbol.starts_with("keel_fn_") || fn.is_extern || fn.borrow_mut_self ||
                    !fn.export_symbol.empty() || std::ranges::any_of(mod_.functions, [&](const auto& other) {
                        return other.export_symbol == symbol || (other.is_extern && other.name == symbol);
                    })) line.fail("invalid or duplicate export symbol");
                const auto c_types = c_layout_types();
                if (!kir::c_abi_type(c_types, fn.ret_type, true) || !std::ranges::all_of(fn.params, [&](const auto& param) {
                        return kir::c_abi_type(c_types, param.type);
                    })) line.fail("export signature does not use C ABI types");
                fn.export_symbol = std::move(symbol);
            } else line.fail("unknown function attribute " + attribute);
        } else if (subject == "trait") {
            lookup(traits_, name, line, "trait");
            if ((attribute != "private" && attribute != "public") ||
                !trait_visibility_.emplace(name, attribute == "public").second)
                line.fail("invalid or duplicate trait visibility " + name);
            if (attribute == "private" && source_) source_->contracts.private_traits.insert(name);
        } else if (subject == "field") {
            auto& aggregate = std::get<kir::StructTypeSem>(tp_.get(lookup(structs_, name, line, "struct")).kind);
            const auto field = std::ranges::find(aggregate.fields, attribute, &kir::StructFieldSem::name);
            if (field == aggregate.fields.end() || line.word() != "align") line.fail("invalid field attribute");
            const auto alignment = unsigned_int(line, line.word());
            if (!std::has_single_bit(alignment) || alignment > 4096 || field->alignment)
                line.fail("invalid or duplicate field alignment");
            field->alignment = static_cast<uint32_t>(alignment);
        } else if (subject == "struct" || subject == "enum") {
            const auto type = subject == "struct" ? lookup(structs_, name, line, "struct") :
                lookup(enums_, name, line, "enum");
            if (attribute == "package_fingerprint" && subject == "struct") {
                auto& structure = std::get<kir::StructTypeSem>(tp_.get(type).kind);
                if (!structure.package_fingerprint.empty()) line.fail("duplicate type package fingerprint");
                structure.package_fingerprint = line.quoted();
                if (structure.package_fingerprint.empty()) line.fail("empty type package fingerprint");
            } else if (attribute == "c_array" && subject == "struct") {
                const auto count = unsigned_int(line, line.word());
                const auto element = parse_ty(line);
                require_value(element, line);
                register_c_array(type, element, count, line);
            } else if (attribute == "align") {
                auto alignment = unsigned_int(line, line.word());
                if (!std::has_single_bit(alignment) || alignment > 4096) line.fail("invalid alignment");
                if (auto* st = std::get_if<kir::StructTypeSem>(&tp_.get(type).kind)) st->alignment = alignment;
                else std::get<kir::EnumTypeSem>(tp_.get(type).kind).alignment = alignment;
            } else if (attribute == "repr") {
                const auto mode = line.word();
                if (auto* st = std::get_if<kir::StructTypeSem>(&tp_.get(type).kind)) {
                    if (mode != "c" && mode != "packed" && mode != "transparent") line.fail("invalid representation");
                    st->is_repr_c = mode == "c";
                    st->packed = mode == "packed";
                    st->transparent = mode == "transparent";
                } else {
                    auto& en = std::get<kir::EnumTypeSem>(tp_.get(type).kind);
                    en.explicit_repr = true;
                    if (mode == "u8") en.tag_width = 8;
                    else if (mode == "u16") en.tag_width = 16;
                    else if (mode == "u64") en.tag_width = 64;
                    else if (mode != "u32" && mode != "i32" && mode != "c") line.fail("invalid enum representation");
                    if (en.tag_width < 64 && en.variants.size() > (uint64_t{1} << en.tag_width))
                        line.fail("enum discriminant does not fit");
                }
            } else line.fail("unknown type attribute " + attribute);
        } else line.fail("unknown attribute target " + subject);
        line.end();
    }

    void register_c_array(Type type, Type element, uint64_t count, KirLine& line) {
        const auto& record = *as<kir::StructTypeSem>(type);
        const auto& fields = record.fields;
        const auto branch = [&](const auto& field, std::string_view name, uint64_t size) {
            const auto found = c_arrays_.find(field.type);
            return field.name == name && found != c_arrays_.end() &&
                found->second.element == element && found->second.length == size;
        };
        // A flat empty struct is the native fixed-array declaration. The
        // legacy recursive tree remains valid for Stage-0/Stage-1 KIR.
        const bool flat = fields.empty();
        const bool valid = flat ||
            (count == 1 ? fields.size() == 1 && fields[0].name == "value" && fields[0].type == element :
             fields.size() == 2 && branch(fields[0], "left", count / 2) &&
                 branch(fields[1], "right", count - count / 2));
        if (!valid || record.is_repr_c || type == element ||
            !c_arrays_.emplace(type, kir::FixedArraySem{element, count}).second)
            line.fail("invalid or duplicate C array layout");
    }

    void validate_layout(Type id, std::vector<bool>& active, std::vector<bool>& done) const {
        if (done[id]) return;
        if (active[id]) throw KirError{"recursive by-value type " + tp_.to_string(id)};
        active[id] = true;
        if (const auto* st = as<kir::StructTypeSem>(id)) {
            for (const auto& field : st->fields) validate_layout(field.type, active, done);
        } else if (const auto* en = as<kir::EnumTypeSem>(id)) {
            for (const auto& variant : en->variants) {
                for (const auto type : variant.payload_types) validate_layout(type, active, done);
            }
        } else if (const auto* opt = as<kir::OptionTypeSem>(id)) {
            validate_layout(opt->inner, active, done);
        } else if (const auto* res = as<kir::ResultTypeSem>(id)) {
            validate_layout(res->ok, active, done);
            validate_layout(res->err, active, done);
        } else if (const auto* error_union = as<kir::ErrorUnionTypeSem>(id)) {
            for (const auto member : error_union->members) validate_layout(member, active, done);
        }
        active[id] = false;
        done[id] = true;
    }

    void validate_aggregate_layouts() const {
        for (const auto& [type, _] : c_arrays_) {
            const auto& record = *as<kir::StructTypeSem>(type);
            if (record.alignment || record.is_repr_c || record.packed || record.transparent ||
                std::ranges::any_of(record.fields, [](const auto& field) { return field.alignment != 0; }))
                throw KirError{"C array layout cannot have representation or alignment overrides"};
        }
        std::vector<bool> active(tp_.size()), done(tp_.size());
        for (auto type : mod_.struct_types) validate_layout(type, active, done);
        for (auto type : mod_.enum_types) validate_layout(type, active, done);
    }

    void register_runtime() {
        const auto v = tp_.void_type();
        const auto n = tp_.i64_type();
        const auto s = tp_.string_type();
        const auto m = tp_.arena_mgr_type();
        auto add = [&](const std::string& name, Type ret, std::vector<Type> args) {
            functions_.emplace(name, Signature{ret, args, true});
            functions_.emplace("keel_" + name, Signature{ret, std::move(args), true});
        };
        add("println", v, {s});
        add("print_str", v, {s});
        add("print_i64", v, {n});
        add("print_f64", v, {tp_.f64_type()});
        add("print_bool", v, {tp_.bool_type()});
        add("assert_eq", v, {n, n});
        functions_.emplace("__keel_likely", Signature{tp_.bool_type(), {tp_.bool_type()}, true});
        functions_.emplace("__keel_unlikely", Signature{tp_.bool_type(), {tp_.bool_type()}, true});
        add("arena_create", m, {n});
        add("arena_destroy", v, {m});
        add("arena_used", n, {m});
        add("arena_live", n, {m});
        functions_.emplace("keel_str_concat", Signature{s, {s, s}, true});
        functions_.emplace("$kir.string.evacuate", Signature{s, {s}, true});
        declare_select_abi(n, v, n, [&](const char* name, Type ret, std::vector<Type> arguments) {
            functions_.emplace(name, Signature{ret, std::move(arguments), true});
        });
        functions_.emplace("keel_trap", Signature{v, {s}, true});
    }

    bool is_cleanup_callback(Type type) const {
        const auto* function = tp_.function(type);
        return function && function->requires_unsafe && function->ret == tp_.void_type() &&
            function->params.size() == 2 && function->params[0] == tp_.i64_type() &&
            function->params[1] == tp_.i32_type();
    }

    bool is_cleanup_push_signature(const Signature& signature) const {
        const auto& params = signature.params;
        return signature.ret == tp_.void_type() && params.size() == 4 && params[0] == tp_.i64_type() &&
            params[1] == tp_.i32_type() && params[3] == tp_.i64_type() &&
            (params[2] == tp_.i64_type() || is_cleanup_callback(params[2]));
    }

    void declare_function(KirLine& line, bool external) {
        ir::IrFunction fn;
        fn.is_extern = external;
        fn.name = line.word();
        if (fn.name.starts_with("$kir.")) line.fail("reserved KIR intrinsic name " + fn.name);
        fn.ret_type = parse_ty(line);
        Signature sig{fn.ret_type, {}};
        declaration_list(line, [&] {
            std::string param;
            Type type;
            if (external) {
                param = "p" + std::to_string(fn.params.size());
                type = parse_ty(line);
            } else {
                param = line.word(":");
                if (line.take(':')) type = parse_ty(line);
                else if (legacy_) type = tp_.i64_type();
                else line.fail("expected a type for parameter " + param);
            }
            if (!legacy_) {
                require_value(type, line);
                if (param != "_" && std::ranges::any_of(fn.params, [&](const auto& p) { return p.name == param; })) {
                    line.fail("duplicate parameter " + param);
                }
            }
            sig.params.push_back(type);
            fn.params.push_back({std::move(param), type});
        });

        if (!legacy_ && fn.name == "main" && (external || !fn.params.empty())) {
            line.fail("main must be defined with no parameters");
        }
        if (const auto it = functions_.find(fn.name); it != functions_.end() && !legacy_) {
            if (external && fn.name == "keel_cleanup_push" && !cleanup_push_compatibility_ &&
                is_cleanup_push_signature(sig) && is_cleanup_push_signature(it->second) &&
                sig.params[2] != it->second.params[2]) {
                const auto prior = std::ranges::find(mod_.functions, fn.name, &ir::IrFunction::name);
                if (prior != mod_.functions.end() && prior->is_extern) {
                    // std.task already uses a word callback for this runtime ABI.
                    // Convert only the typed operand when both spellings coexist.
                    prior->params[2].type = tp_.i64_type();
                    it->second.params[2] = tp_.i64_type();
                    cleanup_push_compatibility_ = true;
                    return;
                }
            }
            if (external && it->second.runtime && it->second.ret == sig.ret && it->second.params == sig.params) {
                return;  // LlvmLowerer already declares this runtime function.
            }
            const bool arena_create = fn.name == "keel_arena_create";
            const bool arena_query = fn.name == "keel_arena_used" || fn.name == "keel_arena_live";
            const bool arena_destroy = fn.name == "keel_arena_destroy";
            if (external && (arena_create || arena_query || arena_destroy) &&
                sig.params == std::vector<Type>{tp_.i64_type()} &&
                sig.ret == (arena_destroy ? tp_.void_type() : tp_.i64_type())) {
                functions_.insert_or_assign(fn.name, std::move(sig));
                return;
            }
            line.fail("duplicate function or incompatible runtime declaration " + fn.name);
        }
        functions_.insert_or_assign(fn.name, std::move(sig));
        mod_.functions.push_back(std::move(fn));
    }

    void parse_vtable(KirLine& line) {
        ir::IrVtable table;
        table.global_name = line.word();
        table.trait_name = line.word();
        table.concrete_struct = line.word();
        const auto& methods = lookup(traits_, table.trait_name, line, "trait");
        const auto concrete = lookup(structs_, table.concrete_struct, line, "struct");
        for (const auto& existing : mod_.vtables) {
            if (existing.global_name == table.global_name ||
                (existing.trait_name == table.trait_name && existing.concrete_struct == table.concrete_struct)) {
                line.fail("duplicate vtable " + table.global_name);
            }
        }
        declaration_list(line, [&] { table.method_fns.push_back(line.word()); });
        if (table.method_fns.size() != methods.size()) line.fail("wrong number of vtable methods");
        for (size_t i = 0; i < methods.size(); ++i) {
            const auto& method = methods[i].second;
            const auto& name = table.method_fns[i];
            const auto& fn = lookup(functions_, name, line, "function");
            if (fn.runtime || fn.ret != method.ret || fn.params.size() != method.params.size() + 1 ||
                (fn.params[0] != concrete && unwrap_ref(fn.params[0]) != concrete) ||
                !std::equal(method.params.begin(), method.params.end(), fn.params.begin() + 1)) {
                line.fail("incompatible vtable method " + name);
            }
        }
        mod_.vtables.push_back(std::move(table));
    }

    Type unwrap_ref(Type type) const {
        if (const auto* ref = as<kir::HeapRefSem>(type)) return ref->inner;
        return type;
    }

    std::string bind(Scope& scope, const std::string& name, Type type) {
        if (name == "_") return name;
        // A deferred block must still see its original bindings at a shadowing exit site.
        auto lowered = legacy_ ? name : name + "." + std::to_string(next_binding_++);
        scope.vars.insert_or_assign(name, Binding{lowered, type});
        return lowered;
    }

    template <typename T>
    static ir::IrExprPtr expr(Type type, T node) {
        return std::make_unique<ir::IrExpr>(ir::IrExpr{type, std::move(node)});
    }

    template <typename T>
    static void append(Body& body, T node) {
        body.push_back(std::make_unique<ir::IrStmt>(ir::IrStmt{std::move(node)}));
    }

    ir::IrExprPtr variable(KirLine& line, const Scope& scope) {
        auto name = line.word();
        if (const auto it = scope.vars.find(name); it != scope.vars.end()) {
            return expr(it->second.type, ir::IrVar{it->second.name});
        }
        if (!legacy_) line.fail("unknown variable " + name);
        return expr(tp_.i64_type(), ir::IrVar{std::move(name)});
    }

    static int64_t signed_int(KirLine& line, const std::string& token, bool legacy = false) {
        try {
            size_t end = 0;
            const auto value = std::stoll(token, &end);
            if (end == token.size() || legacy) return value;
        } catch (const std::logic_error&) {
            if (legacy) return 0;
        }
        line.fail("invalid integer " + token);
    }

    static uint64_t unsigned_int(KirLine& line, const std::string& token) {
        try {
            size_t end = 0;
            const auto value = std::stoull(token, &end);
            if (token.front() != '-' && end == token.size()) return value;
        } catch (const std::logic_error&) {
        }
        line.fail("invalid unsigned integer " + token);
    }

    static bool flag(KirLine& line, const std::string& token) {
        if (token == "0") return false;
        if (token == "1") return true;
        line.fail("expected 0 or 1, got " + token);
    }

    static double floating(KirLine& line) {
        const auto token = line.word();
        try {
            size_t end = 0;
            const auto value = std::stod(token, &end);
            if (end == token.size()) return value;
        } catch (const std::logic_error&) {
        }
        line.fail("invalid float " + token);
    }

    ir::IrExprPtr scalar(KirLine& line) {
        const auto type = parse_ty(line);
        const auto token = line.word();
        if (type == tp_.bool_type()) return expr(type, ir::IrBoolLit{flag(line, token)});
        if (tp_.is_float_type(type)) {
            const bool single = type == tp_.f32_type();
            llvm::APFloat value(single ? llvm::APFloat::IEEEsingle() : llvm::APFloat::IEEEdouble());
            auto status = value.convertFromString(token, llvm::APFloat::rmNearestTiesToEven);
            if (!status) {
                llvm::consumeError(status.takeError());
                line.fail("invalid float " + token);
            }
            if ((*status & llvm::APFloat::opOverflow) || ((*status & llvm::APFloat::opUnderflow) && value.isZero())) {
                line.fail("float literal out of range for " + tp_.to_string(type) + ": " + token);
            }
            const double literal = single ? static_cast<double>(value.convertToFloat()) : value.convertToDouble();
            return expr(type, ir::IrFloatLit{literal});
        }

        // KIR integer literals carry the same 64-bit magnitude as source literals.
        const auto width = std::min(64u, tp_.int_bit_width(type));
        const bool is_char = tp_.is_char_type(type);
        if (!is_char && width == 0) line.fail("expected a scalar type");

        std::string_view digits = token;
        const bool negative = digits.front() == '-';
        if (negative || digits.front() == '+') digits.remove_prefix(1);
        const bool hex = digits.starts_with("0x") || digits.starts_with("0X");
        if (hex) digits.remove_prefix(2);
        uint64_t magnitude = 0;
        const auto* end = digits.data() + digits.size();
        const auto [next, error] = std::from_chars(digits.data(), end, magnitude, hex ? 16 : 10);
        if (next != end || error == std::errc::invalid_argument) line.fail("invalid integer " + token);

        if (is_char) {
            if (error != std::errc{} || negative || magnitude > kMaxUnicodeScalar ||
                (magnitude >= kFirstSurrogate && magnitude <= kLastSurrogate)) {
                line.fail("invalid unicode scalar literal " + token);
            }
        } else {
            const bool signed_int = tp_.is_signed_int(type);
            const auto limit = signed_int ? (uint64_t{1} << (width - 1)) - !negative
                                          : UINT64_MAX >> (64 - width);
            if (error != std::errc{} || (negative && !signed_int) || magnitude > limit) {
                line.fail("integer literal out of range for " + tp_.to_string(type) + ": " + token);
            }
        }
        const auto bits = negative ? uint64_t{0} - magnitude : magnitude;
        return expr(type, ir::IrIntLit{std::bit_cast<int64_t>(bits)});
    }

    ir::IrExprPtr parse_expr(KirLine& line, const Scope& scope, const MatchFacts* facts = nullptr) {
        line.expect('(');
        const auto head = line.word();
        auto result = expression(head, line, scope, facts);
        if (!line.take(')')) line.fail("expected ')' after " + head + " operands");
        return result;
    }

    std::vector<ir::IrExprPtr> arguments(KirLine& line, const Scope& scope) {
        std::vector<ir::IrExprPtr> args;
        while (line.peek() != ')') args.push_back(parse_expr(line, scope));
        return args;
    }

    void check_arguments(const std::string& target, const std::vector<Type>& params,
                         const std::vector<ir::IrExprPtr>& args, KirLine& line, bool auto_deref = false) const {
        if (args.size() != params.size()) line.fail("wrong number of operands for " + target);
        for (size_t i = 0; i < args.size(); ++i) {
            const auto type = args[i]->type;
            if (i == 2 && auto_deref && cleanup_push_compatibility_ && target == "keel_cleanup_push" &&
                is_cleanup_callback(type)) continue;
            if (auto_deref && i == 0 && unwrap_ref(type) == params[i] &&
                params[i] != tp_.string_type() && params[i] != tp_.arena_mgr_type() &&
                !tp_.is_heap_ref(params[i])) {
                continue;
            }
            check_type(params[i], type, line);
        }
    }

    ir::IrExprPtr unary(KirLine& line, const Scope& scope) {
        const auto op = line.word();
        auto value = parse_expr(line, scope);
        auto type = value->type;
        TokenKind token;
        if (op == "!") {
            token = TokenKind::Bang;
            check_type(tp_.bool_type(), type, line);
            type = tp_.bool_type();
        } else if (op == "~" && !legacy_) {
            token = TokenKind::Tilde;
            if (!tp_.is_int_type(type)) line.fail("bitwise complement requires an integer operand");
        } else if (op == "*" && !legacy_) {
            const auto* pointer = tp_.raw_pointer(type);
            if (!pointer || pointer->pointee == tp_.void_type()) line.fail("dereference requires a pointer to a sized value");
            token = TokenKind::Star;
            type = pointer->pointee;
        } else if (op == "-" || legacy_) {
            token = TokenKind::Minus;
            if (legacy_) type = tp_.i64_type();
            if (!tp_.is_int_type(type) && !tp_.is_float_type(type)) line.fail("negation requires a numeric operand");
        } else {
            line.fail("unknown unary operator " + op);
        }
        return expr(type, ir::IrUnary{token, std::move(value)});
    }

    ir::IrExprPtr binary(KirLine& line, const Scope& scope) {
        static const std::unordered_map<std::string, TokenKind> ops = {
            {"+", TokenKind::Plus}, {"-", TokenKind::Minus}, {"*", TokenKind::Star},
            {"/", TokenKind::Slash}, {"%", TokenKind::Percent}, {"++", TokenKind::PlusPlus},
            {"==", TokenKind::EqEq}, {"!=", TokenKind::BangEq}, {"<", TokenKind::Lt},
            {"<=", TokenKind::Le}, {">", TokenKind::Gt}, {">=", TokenKind::Ge},
            {"&&", TokenKind::AmpAmp}, {"||", TokenKind::PipePipe}, {"&", TokenKind::Amp},
            {"|", TokenKind::Pipe}, {"^", TokenKind::Caret}, {"<<", TokenKind::Shl}, {">>", TokenKind::Shr},
        };
        const auto op = line.word();
        const auto it = ops.find(op);
        if (it == ops.end() && !legacy_) line.fail("unknown binary operator " + op);
        auto lhs = parse_expr(line, scope);
        auto rhs = parse_expr(line, scope);
        check_type(lhs->type, rhs->type, line);
        auto type = legacy_ ? tp_.i64_type() : lhs->type;
        auto token = it == ops.end() ? TokenKind::Plus : it->second;
        const bool numeric = tp_.is_int_type(type) || tp_.is_float_type(type);
        const bool ordered = numeric || tp_.is_char_type(type);
        switch (token) {
            case TokenKind::PlusPlus:
                check_type(tp_.string_type(), lhs->type, line);
                type = tp_.string_type();
                break;
            case TokenKind::AmpAmp: case TokenKind::PipePipe:
                check_type(tp_.bool_type(), lhs->type, line);
                type = tp_.bool_type();
                break;
            case TokenKind::EqEq: case TokenKind::BangEq:
                if (!ordered && !tp_.supports_equality(type)) {
                    line.fail("equality is unavailable for " + tp_.to_string(type));
                }
                type = tp_.bool_type();
                break;
            case TokenKind::Lt: case TokenKind::Le: case TokenKind::Gt: case TokenKind::Ge:
                if (!ordered) line.fail("ordering requires numeric or char operands");
                type = tp_.bool_type();
                break;
            case TokenKind::Plus: case TokenKind::Minus: case TokenKind::Star: case TokenKind::Slash:
                if (!numeric) line.fail("arithmetic requires numeric operands");
                break;
            default:
                if (legacy_) token = TokenKind::Plus;  // KIR 1's fallback for unknown operators.
                if (!tp_.is_int_type(type)) line.fail("operator " + op + " requires integer operands");
                break;
        }
        return expr(type, ir::IrBinary{token, std::move(lhs), std::move(rhs)});
    }

    ir::IrExprPtr intop(KirLine& line, const Scope& scope) {
        auto op = line.word();
        const bool checked = op == "checked_add" || op == "checked_sub" || op == "checked_mul";
        if (!checked && op != "wrapping_add" && op != "wrapping_sub" && op != "wrapping_mul" &&
            op != "saturating_add" && op != "saturating_sub" && op != "saturating_mul" &&
            op != "overflowing_add" && op != "overflowing_sub" && op != "overflowing_mul") {
            line.fail("unknown integer operation " + op);
        }
        auto lhs = parse_expr(line, scope);
        auto rhs = parse_expr(line, scope);
        if (!tp_.is_int_type(lhs->type)) line.fail("intop requires integer operands");
        check_type(lhs->type, rhs->type, line);
        const auto type = checked ? tp_.make_option(lhs->type) : lhs->type;
        return expr(type, ir::IrIntOp{std::move(op), std::move(lhs), std::move(rhs)});
    }

    ir::IrExprPtr typed_storage(const std::string& head, KirLine& line, const Scope& scope) {
        const auto i64 = tp_.i64_type();
        std::vector<ir::IrExprPtr> args;
        if (head == "STACK_SLOT") {
            args.push_back(parse_expr(line, scope));
            require_value(args.back()->type, line);
            return expr(i64, ir::IrCall{"$kir.storage.stack", std::move(args)});
        }
        const auto type = parse_ty(line);
        require_value(type, line);
        if (head == "ALIGNOF" || head == "TYPED_ALLOC") {
            // An unevaluated layout operand carries the type through the shared IR.
            args.push_back(expr(i64, ir::IrSizeOf{type}));
            if (head == "ALIGNOF") return expr(i64, ir::IrCall{"$kir.storage.align", std::move(args)});
            args.push_back(parse_expr(line, scope));
            check_type(i64, args.back()->type, line);
            return expr(i64, ir::IrCall{"$kir.storage.alloc", std::move(args)});
        }
        args.push_back(parse_expr(line, scope));
        args.push_back(parse_expr(line, scope));
        check_type(i64, args[0]->type, line);
        check_type(i64, args[1]->type, line);
        if (head == "PTR_LOAD") return expr(type, ir::IrCall{"$kir.storage.load", std::move(args)});
        args.push_back(parse_expr(line, scope));
        check_type(type, args.back()->type, line);
        return expr(tp_.void_type(), ir::IrCall{"$kir.storage.store", std::move(args)});
    }

    const Signature& closure_signature(Type type, KirLine& line) const {
        auto it = closures_.find(type);
        if (it == closures_.end()) line.fail("expected a closure value");
        return it->second;
    }

    ir::IrExprPtr callable_address(const std::string& head, KirLine& line, const Scope& scope) {
        const auto type = parse_ty(line);
        auto target = line.word();
        const auto& actual = lookup(functions_, target, line, "function");
        const auto function = std::ranges::find(mod_.functions, target, &ir::IrFunction::name);
        if (function != mod_.functions.end() && function->borrow_mut_self)
            line.fail("a borrowed receiver entry point is not a function value");
        if (head == "FN_ADDR") {
            const auto* pointer = tp_.function(type);
            if (!pointer || pointer->params != actual.params || pointer->ret != actual.ret)
                line.fail("incompatible C callback signature");
            return expr(type, ir::IrFnAddr{std::move(target)});
        }
        const auto& closure = closure_signature(type, line);
        auto params = closure.params;
        const auto result = closure.ret;
        ir::IrExprPtr env;
        if (line.peek() != ')') {
            env = parse_expr(line, scope);
            if (!tp_.is_heap_ref(env->type)) line.fail("a closure environment must be a managed reference");
            params.insert(params.begin(), env->type);
        }
        if (actual.params != params || actual.ret != result) line.fail("incompatible closure entry point");
        const auto entry = tp_.make_function(std::move(params), result, 0);
        std::vector<ir::IrExprPtr> args;
        args.push_back(expr(entry, ir::IrFnAddr{std::move(target)}));
        if (env) args.push_back(std::move(env));
        return expr(type, ir::IrCall{"$kir.closure.make", std::move(args)});
    }

    ir::IrExprPtr invoke(KirLine& line, const Scope& scope) {
        auto callable = parse_expr(line, scope);
        auto args = arguments(line, scope);
        if (const auto* pointer = tp_.function(callable->type)) {
            check_arguments("C callback", pointer->params, args, line);
            return expr(pointer->ret, ir::IrIndirectCall{std::move(callable), std::move(args)});
        }
        const auto& closure = closure_signature(callable->type, line);
        check_arguments("closure", closure.params, args, line);
        args.insert(args.begin(), std::move(callable));
        return expr(closure.ret, ir::IrCall{"$kir.closure.invoke", std::move(args)});
    }

    ir::IrExprPtr struct_literal(KirLine& line, const Scope& scope, bool spread) {
        auto name = line.word();
        const auto type = lookup(structs_, name, line, "struct");
        ir::IrStructLit literal{std::move(name), {}, {}};
        if (spread) {
            literal.spread_base = parse_expr(line, scope);
            check_type(type, literal.spread_base->type, line);
        }
        while (line.peek() != ')') {
            auto field = line.word("=");
            line.expect('=');
            auto value = parse_expr(line, scope);
            const auto& fields = as<kir::StructTypeSem>(type)->fields;
            const auto it = std::ranges::find(fields, field, &kir::StructFieldSem::name);
            if (it == fields.end()) line.fail("unknown field " + field + " on " + literal.struct_name);
            if (std::ranges::any_of(literal.fields, [&](const auto& f) { return f.first == field; })) {
                line.fail("duplicate initializer for field " + field);
            }
            check_assignment(it->type, value->type, line);
            literal.fields.emplace_back(std::move(field), std::move(value));
        }
        return expr(type, std::move(literal));
    }

    const kir::EnumVariantSem& variant(Type type, uint64_t tag, KirLine& line) const {
        const auto& en = *as<kir::EnumTypeSem>(type);
        if (tag >= en.variants.size() || tag > INT32_MAX) {
            line.fail("invalid variant index " + std::to_string(tag) + " on " + en.name);
        }
        return en.variants[tag];
    }

    const kir::ResultTypeSem& result_type(Type type, KirLine& line) const {
        if (const auto* result = as<kir::ResultTypeSem>(type)) return *result;
        line.fail("expected a Result, got " + tp_.to_string(type));
    }

    const kir::OptionTypeSem& option_type(Type type, KirLine& line) const {
        if (const auto* opt = as<kir::OptionTypeSem>(type)) return *opt;
        line.fail("expected an Option, got " + tp_.to_string(type));
    }

    Type error_member(Type type, uint64_t index, KirLine& line) const {
        const auto* error_union = as<kir::ErrorUnionTypeSem>(type);
        if (!error_union || index >= error_union->members.size() || index > INT32_MAX) {
            line.fail("invalid error union member index " + std::to_string(index));
        }
        return error_union->members[index];
    }

    const kir::FixedArraySem& native_array(Type type, KirLine& line) const {
        const auto found = c_arrays_.find(type);
        const auto* structure = as<kir::StructTypeSem>(type);
        if (found == c_arrays_.end() || !structure || !structure->fields.empty())
            line.fail("expected a flat native fixed-array struct");
        return found->second;
    }

    ir::IrExprPtr array_named_expression(const std::string& head, KirLine& line, const Scope& scope) {
        const auto name = line.word();
        const auto type = lookup(structs_, name, line, "struct");
        const auto array = native_array(type, line);
        if (head == "ARRAY_LIT") {
            std::vector<ir::IrExprPtr> elements;
            while (line.peek() != ')') {
                auto value = parse_expr(line, scope);
                check_type(array.element, value->type, line);
                elements.push_back(std::move(value));
            }
            if (elements.size() != array.length) line.fail("fixed array literal has the wrong element count");
            return expr(type, ir::IrCall{"$kir.array.lit", std::move(elements)});
        }
        if (head == "ARRAY_REPEAT") {
            auto value = parse_expr(line, scope);
            check_type(array.element, value->type, line);
            std::vector<ir::IrExprPtr> args;
            args.push_back(std::move(value));
            return expr(type, ir::IrCall{"$kir.array.repeat", std::move(args)});
        }
        line.fail("internal error: unsupported array expression " + head);
    }

    ir::IrExprPtr wrap(KirLine& line, const Scope& scope) {
        const auto kind = line.word();
        const auto type = parse_ty(line);
        using Kind = ir::IrWrap::Kind;
        if (kind == "none") {
            option_type(type, line);
            return expr(type, ir::IrWrap{Kind::None, {}});
        }
        Kind tag;
        Type payload;
        if (kind == "ok" || kind == "err") {
            const auto& result = result_type(type, line);
            tag = kind == "ok" ? Kind::Ok : Kind::Err;
            payload = tag == Kind::Ok ? result.ok : result.err;
        } else if (kind == "some") {
            tag = Kind::Some;
            payload = option_type(type, line).inner;
        } else {
            line.fail("unknown wrapper " + kind);
        }
        ir::IrExprPtr value;
        if (line.peek() != ')' || payload != tp_.void_type()) {
            value = parse_expr(line, scope);
            check_assignment(payload, value->type, line);
        }
        return expr(type, ir::IrWrap{tag, std::move(value)});
    }

    uint64_t context_id(KirLine& line) const {
        const auto token = line.word();
        if (const auto found = context_aliases_.find(token); found != context_aliases_.end())
            return found->second;
        return unsigned_int(line, token);
    }

    void check_context_type(uint64_t id, Type type, KirLine& line) {
        require_value(type, line);
        const auto it = context_types_.try_emplace(id, type).first;
        check_type(it->second, type, line);
    }

    ir::IrExprPtr expression(const std::string& head, KirLine& line, const Scope& scope, const MatchFacts* facts) {
        if (!legacy_ && head == "CTX_ID")
            return expr(tp_.i64_type(), ir::IrIntLit{std::bit_cast<int64_t>(context_id(line))});
        if (head == "int") return expr(tp_.i64_type(), ir::IrIntLit{signed_int(line, line.word(), legacy_)});
        if (head == "str") return expr(tp_.string_type(), ir::IrStringLit{line.quoted()});
        if (head == "bool") {
            const auto value = line.word();
            return expr(tp_.bool_type(), ir::IrBoolLit{legacy_ ? value == "1" || value == "true" : flag(line, value)});
        }
        if (head == "var") return variable(line, scope);
        if (head == "un") return unary(line, scope);
        if (head == "bin") return binary(line, scope);
        if (!legacy_ && (head == "SPAWN_CLOSURE" || head == "SCOPE_SPAWN_CLOSURE")) {
            const bool scoped = head == "SCOPE_SPAWN_CLOSURE";
            const auto i64 = tp_.i64_type();
            auto handle = parse_expr(line, scope);
            check_type(i64, handle->type, line);
            auto trampoline = line.word();
            const auto& signature = lookup(functions_, trampoline, line, "trampoline");
            if (signature.runtime || signature.params != std::vector<Type>(scoped ? 3 : 1, i64) ||
                signature.ret != (scoped ? tp_.i32_type() : tp_.void_type()))
                line.fail("incompatible spawn trampoline signature " + trampoline);
            auto env = parse_expr(line, scope);
            check_type(i64, env->type, line);
            return expr(i64, ir::IrSpawnClosure{scoped, std::move(handle), std::move(trampoline), {}, std::move(env)});
        }
        if (!legacy_ && (head == "BOX_ALLOC" || head == "BOX_LOAD" || head == "BOX_FREE")) {
            using Operation = ir::IrHeapBox::Operation;
            auto type = head == "BOX_LOAD" ? parse_ty(line) :
                head == "BOX_FREE" ? tp_.void_type() : tp_.i64_type();
            auto operand = parse_expr(line, scope);
            if (head == "BOX_ALLOC") {
                require_value(operand->type, line);
                return expr(type, ir::IrHeapBox{Operation::Allocate, std::move(operand)});
            }
            if (head == "BOX_LOAD") require_value(type, line);
            check_type(tp_.i64_type(), operand->type, line);
            return expr(type, ir::IrHeapBox{head == "BOX_LOAD" ? Operation::Load : Operation::Free, std::move(operand)});
        }
        if (!legacy_ && (head == "CHANNEL_PACK" || head == "CHANNEL_UNPACK" || head == "CHANNEL_DISCARD")) {
            using Operation = ir::IrChannelSlot::Operation;
            const auto element = parse_ty(line);
            require_value(element, line);
            if (tp_.contains_view(element)) line.fail("channel payload cannot contain an escaping view");
            auto operand = parse_expr(line, scope);
            const auto i64 = tp_.i64_type();
            const auto operation = head == "CHANNEL_PACK" ? Operation::Pack :
                head == "CHANNEL_UNPACK" ? Operation::Unpack : Operation::Discard;
            check_type(operation == Operation::Pack ? element : i64, operand->type, line);
            const auto result = operation == Operation::Pack ? i64 :
                operation == Operation::Unpack ? element : tp_.void_type();
            return expr(result, ir::IrChannelSlot{operation, element, std::move(operand)});
        }
        if (!legacy_ && (head == "FMT_SPEC" || head == "fmt_spec" || head == "LOG_TEMPLATE" || head == "log_template")) {
            const bool log = head == "LOG_TEMPLATE" || head == "log_template";
            ir::IrTemplate format{{line.quoted()}, {}, {}, log};
            while (line.peek() != ')') {
                const auto spec = line.quoted();
                auto value = parse_expr(line, scope);
                if ((!spec.empty() && !valid_format_spec(spec)) || !kir::template_accepts(tp_, value->type, spec))
                    line.fail("invalid format specification or value type");
                format.specs.push_back(spec);
                format.values.push_back(std::move(value));
                format.parts.push_back(line.quoted());
            }
            return expr(log ? tp_.void_type() : tp_.string_type(), std::move(format));
        }
        if (!legacy_ && (head == "SQL_QUERY" || head == "sql_query" || head == "CMD_SPEC" || head == "cmd_spec")) {
            const bool sql = head == "SQL_QUERY" || head == "sql_query";
            require_template_shape(sql, line);
            auto text = line.quoted();
            auto values = arguments(line, scope);
            if (text.empty()) line.fail("expected a SQL template or command program");
            for (const auto& value : values) {
                if (sql ? !kir::template_accepts(tp_, value->type, "") : value->type != tp_.string_type())
                    line.fail("invalid SQL parameter or command argument type");
            }
            if (sql) return ir::sql_query(tp_, template_types_, std::move(text), std::move(values));
            return ir::command_spec(tp_, template_types_, std::move(text), std::move(values));
        }
        if (!legacy_ && (head == "ARRAY_LIT" || head == "ARRAY_REPEAT")) {
            return array_named_expression(head, line, scope);
        }
        if (!legacy_ && head == "ARRAY_GET") {
            auto base = parse_expr(line, scope);
            const auto array = native_array(base->type, line);
            auto index = parse_expr(line, scope);
            check_type(tp_.i64_type(), index->type, line);
            std::vector<ir::IrExprPtr> args;
            args.push_back(std::move(base));
            args.push_back(std::move(index));
            return expr(array.element, ir::IrCall{"$kir.array.get", std::move(args)});
        }
        if (!legacy_ && head == "ARRAY_WITH") {
            auto base = parse_expr(line, scope);
            const auto array = native_array(base->type, line);
            const auto type = base->type;
            auto index = parse_expr(line, scope);
            check_type(tp_.i64_type(), index->type, line);
            auto value = parse_expr(line, scope);
            check_type(array.element, value->type, line);
            std::vector<ir::IrExprPtr> args;
            args.push_back(std::move(base));
            args.push_back(std::move(index));
            args.push_back(std::move(value));
            return expr(type, ir::IrCall{"$kir.array.with", std::move(args)});
        }
        if (!legacy_ && head == "SLICE_LITERAL") {
            const auto type = parse_ty(line);
            const auto* slice = tp_.slice(type);
            if (!slice) line.fail("expected a slice type");
            const auto element = slice->element;
            require_value(element, line);
            auto items = arguments(line, scope);
            for (const auto& item : items) check_type(element, item->type, line);
            return expr(type, ir::IrSliceLit{std::move(items)});
        }
        if (!legacy_ && (head == "ALIGNOF" || head == "TYPED_ALLOC" || head == "STACK_SLOT" ||
                         head == "PTR_LOAD" || head == "PTR_STORE")) {
            return typed_storage(head, line, scope);
        }
        if (!legacy_ && (head == "CLOSURE" || head == "FN_ADDR")) return callable_address(head, line, scope);
        if (!legacy_ && head == "INVOKE") return invoke(line, scope);
        if (!legacy_ && head == "ASSERT") {
            std::vector<ir::IrExprPtr> args;
            args.push_back(condition(line, scope));
            args.push_back(parse_expr(line, scope));
            check_type(tp_.string_type(), args[1]->type, line);
            return expr(tp_.void_type(), ir::IrCall{"$kir.assert", std::move(args)});
        }
        if (!legacy_ && (head == "ARRAY_SUB" || head == "STRING_SUB")) {
            const bool string = head == "STRING_SUB";
            auto base = parse_expr(line, scope);
            const auto array = c_arrays_.find(base->type);
            if (string) check_type(tp_.string_type(), base->type, line);
            else if (array == c_arrays_.end()) line.fail("ARRAY_SUB requires a fixed array");
            auto start = parse_expr(line, scope);
            auto end = parse_expr(line, scope);
            const auto i64 = tp_.i64_type();
            check_type(i64, start->type, line);
            check_type(i64, end->type, line);
            std::vector<ir::IrExprPtr> args;
            args.push_back(std::move(base));
            args.push_back(std::move(start));
            args.push_back(std::move(end));
            if (string) return expr(tp_.string_type(), ir::IrCall{"$kir.string.sub", std::move(args)});
            args.push_back(expr(i64, ir::IrIntLit{static_cast<int64_t>(array->second.length)}));
            return expr(tp_.make_slice(array->second.element), ir::IrCall{"$kir.array.sub", std::move(args)});
        }
        if (!legacy_ && (head == "SLICE_LEN" || head == "slice_len" || head == "SLICE_BYTE" ||
                         head == "slice_byte" || head == "SLICE_SUB" || head == "slice_sub" || head == "SLICE_RANGE")) {
            auto base = parse_expr(line, scope);
            const auto* slice = tp_.slice(base->type);
            if (!slice && base->type != tp_.string_type()) line.fail("expected a slice or String");
            const auto element = slice ? slice->element : tp_.u8_type();
            if (head == "SLICE_LEN" || head == "slice_len")
                return expr(tp_.i64_type(), ir::IrSliceLen{std::move(base)});
            auto index = parse_expr(line, scope);
            check_type(tp_.i64_type(), index->type, line);
            if (head == "SLICE_BYTE" || head == "slice_byte")
                return expr(element, ir::IrSliceByte{std::move(base), std::move(index)});
            auto limit = parse_expr(line, scope);
            check_type(tp_.i64_type(), limit->type, line);
            const auto result = head == "SLICE_RANGE" && slice ? base->type : tp_.make_slice(element);
            return expr(result, ir::IrSliceSub{std::move(base), std::move(index), std::move(limit)});
        }
        if (!legacy_ && (head == "likely" || head == "unlikely")) {
            std::vector<ir::IrExprPtr> args;
            args.push_back(condition(line, scope));
            return expr(tp_.bool_type(), ir::IrCall{"__keel_" + head, std::move(args)});
        }
        if (head == "call") {
            auto name = line.word();
            auto args = arguments(line, scope);
            if (legacy_ && !functions_.contains(name)) {
                return expr(tp_.i64_type(), ir::IrCall{std::move(name), std::move(args)});
            }
            const auto& fn = lookup(functions_, name, line, "function");
            check_arguments(name, fn.params, args, line, true);
            return expr(fn.ret, ir::IrCall{std::move(name), std::move(args)});
        }
        if (head == "void" || legacy_) return expr(tp_.void_type(), ir::IrVoidLit{});
        if (head == "float") return expr(tp_.f64_type(), ir::IrFloatLit{floating(line)});
        if (head == "scalar") return scalar(line);
        if (head == "intop") return intop(line, scope);
        if (head == "cast") {
            const auto type = parse_ty(line);
            auto val = parse_expr(line, scope);
            const auto source = val->type;
            const bool integral = tp_.is_int_type(source) || tp_.is_char_type(source) || source == tp_.bool_type();
            const bool numeric_target = tp_.is_int_type(type) || tp_.is_float_type(type);
            // Stage-1 materializes stack storage through the legacy i64 address ABI.
            const bool pointer_cast = tp_.raw_pointer(type) &&
                                      (tp_.raw_pointer(source) || source == tp_.i64_type());
            const bool ref_cast = tp_.is_heap_ref(type) && tp_.is_heap_ref(source);
            if (type != source && !(numeric_target && (integral || tp_.is_float_type(source))) &&
                !(tp_.is_char_type(type) && integral) && !pointer_cast && !ref_cast) {
                line.fail("unsupported cast from " + tp_.to_string(source) + " to " + tp_.to_string(type));
            }
            return expr(type, ir::IrCast{std::move(val), type});
        }
        if (head == "struct" || head == "struct_spread") return struct_literal(line, scope, head == "struct_spread");
        if (head == "field") {
            auto base = parse_expr(line, scope);
            auto name = line.word();
            const auto index = unsigned_int(line, line.word());
            const auto* st = as<kir::StructTypeSem>(unwrap_ref(base->type));
            if (!st) line.fail("field base must be a struct or struct reference");
            if (index >= st->fields.size() || index > UINT32_MAX || st->fields[index].name != name) {
                line.fail("invalid field index " + std::to_string(index) + " for " + st->name + "." + name);
            }
            return expr(st->fields[index].type, ir::IrField{std::move(base), std::move(name), static_cast<uint32_t>(index)});
        }
        if (head == "enum") {
            auto name = line.word();
            const auto type = lookup(enums_, name, line, "enum");
            auto variant_name = line.word();
            const auto tag = unsigned_int(line, line.word());
            const auto& decl = variant(type, tag, line);
            if (decl.name != variant_name) line.fail("variant name does not match its index on " + name);
            const auto types = decl.payload_types;
            auto payload = arguments(line, scope);
            check_arguments(variant_name, types, payload, line);
            return expr(type, ir::IrEnumLit{std::move(name), std::move(variant_name), static_cast<int32_t>(tag), std::move(payload)});
        }
        if (head == "new" || head == "NEW" || head == "new_in" || head == "NEW_IN") {
            ir::IrExprPtr manager;
            if (head == "new_in" || head == "NEW_IN") {
                manager = parse_expr(line, scope);
                if (!is_kir_manager(*manager)) {
                    line.fail("NEW_IN requires a memory manager");
                }
            }
            auto value = parse_expr(line, scope);
            require_value(value->type, line);
            const auto type = tp_.make_heap_ref(value->type);
            return expr(type, ir::IrNew{std::move(value), std::move(manager)});
        }
        if (head == "sizeof") {
            const auto subject = parse_ty(line);
            return expr(tp_.i64_type(), ir::IrSizeOf{subject});
        }
        if (head == "wrap") return wrap(line, scope);
        if (head == "widen") {
            auto type = parse_ty(line);
            if (const auto* result = as<kir::ResultTypeSem>(type)) type = result->err;
            const auto member = unsigned_int(line, line.word());
            const auto expected = error_member(type, member, line);
            auto inner = parse_expr(line, scope);
            check_type(expected, inner->type, line);
            return expr(type, ir::IrWidenError{static_cast<int32_t>(member), std::move(inner)});
        }
        if (head == "try") {
            if (scope.in_defer) line.fail("try cannot propagate out of a DEFER block");
            auto value = parse_expr(line, scope);
            const auto result = result_type(value->type, line);
            check_assignment(result_type(return_type_, line).err, result.err, line);
            Body cleanups;
            emit_cleanups(scope, 0, cleanups);
            return expr(result.ok, ir::IrTry{std::move(value), std::move(cleanups)});
        }
        if (head == "orelse") {
            auto lhs = parse_expr(line, scope);
            const auto type = option_type(lhs->type, line).inner;
            auto fallback = expression_branch(line, scope, type);
            return expr(type, ir::IrOrelse{std::move(lhs), std::move(fallback.stmts), std::move(fallback.tail)});
        }
        if (head == "catch") {
            auto lhs = parse_expr(line, scope);
            const auto result = result_type(lhs->type, line);
            const auto name = line.word();
            const auto type = binding_type(result.err, line);
            if (name != "_") require_value(type, line);
            auto handler_scope = scope;
            auto binding = bind(handler_scope, name, type);
            auto handler = expression_branch(line, handler_scope, result.ok);
            return expr(result.ok, ir::IrCatch{
                std::move(lhs), std::move(binding), std::move(handler.stmts), std::move(handler.tail)});
        }
        if (head == "ifexpr") return if_expression(line, scope, facts);
        if (head == "match_expr") return inline_match(line, scope, facts);
        if (head == "with_expr") return with_expression(line, scope);
        if (head == "ctx_get") {
            const auto id = context_id(line);
            const auto value = parse_ty(line);
            check_context_type(id, value, line);
            return expr(tp_.make_option(value), ir::IrContextGet{id, value, nullptr});
        }
        if (head == "make_dyn") {
            auto trait = line.word();
            auto name = line.word();
            lookup(traits_, trait, line, "trait");
            const auto type = lookup(structs_, name, line, "struct");
            auto value = parse_expr(line, scope);
            check_type(type, unwrap_ref(value->type), line);
            if (!std::ranges::any_of(mod_.vtables, [&](const auto& table) {
                    return table.trait_name == trait && table.concrete_struct == name;
                })) {
                line.fail("missing vtable for " + trait + " on " + name);
            }
            const auto dyn = tp_.make_dyn_trait(trait);
            return expr(dyn, ir::IrMakeDyn{std::move(trait), std::move(name), std::move(value)});
        }
        if (head == "dyn_call") {
            auto trait = line.word();
            const auto& methods = lookup(traits_, trait, line, "trait");
            const auto index = unsigned_int(line, line.word());
            if (index >= methods.size() || index > UINT32_MAX) line.fail("invalid trait method index");
            const auto type = parse_ty(line);
            const auto& method = methods[index];
            check_type(method.second.ret, type, line);
            auto recv = parse_expr(line, scope);
            check_type(tp_.make_dyn_trait(trait), recv->type, line);
            auto args = arguments(line, scope);
            check_arguments(method.first, method.second.params, args, line);
            return expr(type, ir::IrDynCall{std::move(trait), static_cast<uint32_t>(index), std::move(recv), std::move(args)});
        }
        line.fail("unknown expression " + head);
    }

    ir::IrExprPtr condition(KirLine& line, const Scope& scope) {
        auto cond = parse_expr(line, scope);
        check_type(tp_.bool_type(), cond->type, line);
        return cond;
    }

    bool is_place(const ir::IrExpr& place) const {
        if (std::holds_alternative<ir::IrVar>(place.kind)) return true;
        if (const auto* unary = std::get_if<ir::IrUnary>(&place.kind); unary && unary->op == TokenKind::Star) {
            const auto* pointer = tp_.raw_pointer(unary->operand->type);
            return pointer && pointer->is_mut;
        }
        if (const auto* index = std::get_if<ir::IrSliceByte>(&place.kind)) {
            const auto* slice = tp_.slice(index->base->type);
            return slice && slice->is_mut;
        }
        if (const auto* field = std::get_if<ir::IrField>(&place.kind)) {
            return tp_.is_heap_ref(field->base->type) || is_place(*field->base);
        }
        return false;
    }

    static void check_bindings(const std::vector<std::string>& names, const std::string& name, KirLine& line) {
        if (name != "_" && std::ranges::find(names, name) != names.end()) {
            line.fail("duplicate pattern binding " + name);
        }
    }

    void pattern_binding(ir::IrMatchArm& arm, KirLine& line, Scope& scope, Type expected) {
        const auto name = line.word(":,");
        line.expect(':');
        const auto type = binding_type(expected, line);
        if (name != "_") require_value(type, line);
        if (scope.vars.contains(name)) check_bindings(arm.bindings, scope.vars.at(name).name, line);
        arm.bindings.push_back(bind(scope, name, type));
        arm.binding_types.push_back(type);
    }

    void pattern(ir::IrMatchArm& arm, KirLine& line, Scope& scope, Type scrutinee) {
        using Kind = ir::IrMatchArm::PatKind;
        const auto kind = line.word(":");
        if (kind == "none") {
            option_type(scrutinee, line);
            arm.pat_kind = Kind::None;
            return;
        }
        line.expect(':');
        if (kind == "int") {
            check_type(tp_.i64_type(), scrutinee, line);
            arm.pat_kind = Kind::Int;
            arm.int_val = signed_int(line, line.word());
        } else if (kind == "bool") {
            check_type(tp_.bool_type(), scrutinee, line);
            arm.pat_kind = Kind::Bool;
            arm.int_val = flag(line, line.word());
        } else if (kind == "some" || kind == "ok" || kind == "err") {
            Type type;
            if (kind == "some") {
                arm.pat_kind = Kind::Some;
                type = option_type(scrutinee, line).inner;
            } else {
                const auto& result = result_type(scrutinee, line);
                arm.pat_kind = kind == "ok" ? Kind::Ok : Kind::Err;
                type = kind == "ok" ? result.ok : result.err;
            }
            pattern_binding(arm, line, scope, type);
        } else if (kind == "variant" || kind == "errunion") {
            arm.pat_kind = Kind::EnumVariant;
            if (kind == "errunion") {
                const auto index = unsigned_int(line, line.word(":"));
                line.expect(':');
                scrutinee = error_member(scrutinee, index, line);
                arm.pat_kind = Kind::ErrorUnionVariant;
                arm.union_member_idx = static_cast<int32_t>(index);
            }
            const auto name = line.word(":");
            arm.enum_type = lookup(enums_, name, line, "enum");
            check_type(arm.enum_type, scrutinee, line);
            line.expect(':');
            const auto tag = unsigned_int(line, line.word(":"));
            // Parsing binding types can intern new types and move the TypePool storage.
            const auto payload = variant(arm.enum_type, tag, line).payload_types;
            arm.int_val = static_cast<int64_t>(tag);
            if (line.take(':')) {
                do {
                    const auto i = arm.bindings.size();
                    if (i >= payload.size()) line.fail("too many variant payload bindings");
                    pattern_binding(arm, line, scope, payload[i]);
                } while (line.take(','));
                if (arm.bindings.size() != payload.size()) line.fail("wrong number of variant payload bindings");
            }
        } else {
            line.fail("unknown match pattern " + kind);
        }
    }

    ir::IrExprPtr match_statement(size_t& i, KirLine& line, const Scope& scope) {
        ir::IrMatch match{parse_expr(line, scope), {}};
        require_value(match.scrutinee->type, line);
        line.end();
        bool has_default = false;
        while (i < lines_.size()) {
            auto arm_line = line_at(i);
            const auto key = arm_line.word();
            if (key == "ENDMATCH") break;
            ++i;
            auto arm_scope = scope;
            ir::IrMatchArm arm;
            if (has_default) arm_line.fail("DEFAULT must be the last match arm");
            if (key == "DEFAULT") has_default = true;
            else if (key == "ARM") pattern(arm, arm_line, arm_scope, match.scrutinee->type);
            else arm_line.fail("expected ARM, DEFAULT, or ENDMATCH");
            arm_line.end();
            arm.body_stmts = parse_block(i, std::move(arm_scope), {"ARM", "DEFAULT", "ENDMATCH"});
            match.arms.push_back(std::move(arm));
        }
        if (match.arms.empty()) line.fail("MATCH requires at least one arm");
        expect_directive(i, "ENDMATCH");
        return expr(tp_.void_type(), std::move(match));
    }

    static MatchPattern match_pattern(const ir::IrMatchArm& arm) {
        return {arm.pat_kind, arm.int_val, arm.union_member_idx};
    }

    bool exhaustive(const ir::IrMatch& match, const MatchFacts* facts = nullptr) const {
        const auto has_arm = [&](MatchPattern pattern) {
            return std::ranges::any_of(match.arms, [&](const auto& arm) {
                return match_pattern(arm) == pattern;
            });
        };
        if (has_arm({PatKind::Wildcard})) return true;
        if (facts && facts->required) return has_arm(*facts->required);
        const auto covers = [&](PatKind kind, int64_t tag = 0, int32_t member = -1) {
            const MatchPattern pattern{kind, tag, member};
            return has_arm(pattern) || (facts && std::ranges::find(facts->excluded, pattern) != facts->excluded.end());
        };
        const auto type = match.scrutinee->type;
        if (type == tp_.bool_type()) return covers(PatKind::Bool, 0) && covers(PatKind::Bool, 1);
        if (as<kir::OptionTypeSem>(type)) return covers(PatKind::Some) && covers(PatKind::None);
        if (as<kir::ResultTypeSem>(type)) return covers(PatKind::Ok) && covers(PatKind::Err);
        if (const auto* en = as<kir::EnumTypeSem>(type)) {
            for (size_t tag = 0; tag < en->variants.size(); ++tag) {
                if (!covers(PatKind::EnumVariant, tag)) return false;
            }
            return true;
        }
        if (const auto* eu = as<kir::ErrorUnionTypeSem>(type)) {
            for (size_t member = 0; member < eu->members.size(); ++member) {
                const auto* en = as<kir::EnumTypeSem>(eu->members[member]);
                for (size_t tag = 0; tag < en->variants.size(); ++tag) {
                    if (!covers(PatKind::ErrorUnionVariant, tag, member)) return false;
                }
            }
            return true;
        }
        return false;
    }

    ir::IrExprPtr if_expression(KirLine& line, const Scope& scope, const MatchFacts* facts) {
        const auto type = parse_ty(line);
        const auto first_assignment = assignments_.size();
        auto cond = condition(line, scope);
        const auto assigned = [&](const ir::IrVar& variable) {
            return std::find(assignments_.begin() + first_assignment, assignments_.end(), variable.name) != assignments_.end();
        };
        if (facts && assigned(*facts->variable)) facts = nullptr;

        // Stage-1 tests the pattern before evaluating its guard. A true result
        // proves that the same pattern matches again while binding the arm body.
        std::optional<MatchFacts> guard_facts;
        if (const auto* match = std::get_if<ir::IrMatch>(&cond->kind); match && match->arms.size() == 2) {
            const auto* variable = std::get_if<ir::IrVar>(&match->scrutinee->kind);
            const auto& fallback = match->arms[1];
            if (variable && !assigned(*variable) && fallback.pat_kind == PatKind::Wildcard &&
                fallback.body_stmts.empty() && fallback.body_tail) {
                const auto* value = std::get_if<ir::IrBoolLit>(&fallback.body_tail->kind);
                if (value && !value->value) guard_facts = MatchFacts{variable, match_pattern(match->arms[0]), {}};
            }
        }
        auto yes = expression_branch(line, scope, type, guard_facts ? &*guard_facts : facts);
        auto no = expression_branch(line, scope, type, facts);
        return expr(type, ir::IrIfExpr{
            std::move(cond), std::move(yes.stmts), std::move(yes.tail), std::move(no.stmts), std::move(no.tail)});
    }

    ir::IrExprPtr inline_match(KirLine& line, const Scope& scope, const MatchFacts* facts = nullptr) {
        const auto type = parse_ty(line);
        ir::IrMatch match{parse_expr(line, scope), {}};
        require_value(match.scrutinee->type, line);
        const auto* variable = std::get_if<ir::IrVar>(&match.scrutinee->kind);
        if (facts && (!variable || facts->variable->name != variable->name)) facts = nullptr;
        bool has_default = false;
        while (line.peek() != ')') {
            if (has_default) line.fail("default must be the last match arm");
            line.expect('(');
            const auto key = line.word();
            auto arm_scope = scope;
            ir::IrMatchArm arm;
            if (key == "default") has_default = true;
            else if (key == "arm") pattern(arm, line, arm_scope, match.scrutinee->type);
            else line.fail("expected an arm or default");

            std::optional<MatchFacts> fallback_facts;
            if (has_default && variable) {
                // No earlier arm body ran on the way to this default.
                fallback_facts = facts ? *facts : MatchFacts{variable, {}, {}};
                for (const auto& previous : match.arms) fallback_facts->excluded.push_back(match_pattern(previous));
            }
            auto branch = expression_branch(line, arm_scope, type, fallback_facts ? &*fallback_facts : nullptr);
            line.expect(')');
            arm.body_stmts = std::move(branch.stmts);
            arm.body_tail = std::move(branch.tail);
            match.arms.push_back(std::move(arm));
        }
        if (match.arms.empty()) line.fail("match requires at least one arm");
        if (type != tp_.void_type() && !exhaustive(match, facts)) line.fail("non-exhaustive value match");
        return expr(type, std::move(match));
    }

    bool is_kir_manager(const ir::IrExpr& operand) const {
        if (tp_.is_mem_manager(operand.type)) return true;
        if (operand.type != tp_.i64_type()) return false;
        const auto* field = std::get_if<ir::IrField>(&operand.kind);
        const auto* structure = field ? as<kir::StructTypeSem>(unwrap_ref(field->base->type)) : nullptr;
        return structure && field->field == "handle" &&
            (structure->name == "ArenaMgr" || structure->name == "std.mem.ArenaMgr");
    }

    void with_mem(KirLine& line, Scope& inner, ir::IrWithExpr& with) {
        with.mem_push = parse_expr(line, inner);
        if (!is_kir_manager(*with.mem_push)) {
            line.fail("WITH_MEM requires a memory manager");
        }
        inner.cleanups.emplace_back(ir::IrMemPop{});
    }

    void with_context(KirLine& line, Scope& inner, ir::IrWithExpr& with) {
        const auto id = context_id(line);
        auto value = parse_expr(line, inner);
        check_context_type(id, value->type, line);
        with.pushes.push_back({id, std::move(value)});
        inner.cleanups.emplace_back(ir::IrContextPop{id});
    }

    ir::IrExprPtr with_expression(KirLine& line, Scope inner) {
        const auto type = parse_ty(line);
        ir::IrWithExpr with;
        if (take_form(line, "mem")) {
            if (line.peek() == '(') with_mem(line, inner, with);
            else if (line.word() != "none") line.fail("expected an arena expression or none");
            line.expect(')');
        } else if (line.word() != "none") {
            line.fail("expected a (mem ...) clause or none");
        }
        while (take_form(line, "ctx")) {
            with_context(line, inner, with);
            line.expect(')');
        }
        // The body runs with every binding active. IrWithExpr pops them on normal
        // completion, so the block only appends its own defers on fallthrough.
        auto block = inline_block(line, inner, type);
        const bool exits = !falls_through(block.stmts) || (block.tail && !falls_through(*block.tail));
        if (block.tail && block.tail->type != type) {
            // IrWithExpr forwards the tail as-is. Coerce while the context is active.
            block.tail = save_value(block.stmts, std::move(block.tail), type);
        }
        with.body_stmts = std::move(block.stmts);
        with.body_tail = std::move(block.tail);
        auto result = expr(type, std::move(with));
        if (type == tp_.void_type() || !exits) return result;

        // A non-void with that always exits has no LLVM value. Give its enclosing
        // expression a typed continuation, which has no reachable path.
        Body taken;
        append(taken, ir::IrExprStmt{std::move(result)});
        return expr(type, ir::IrIfExpr{expr(tp_.bool_type(), ir::IrBoolLit{true}), std::move(taken), {}, {}, {}});
    }

    void emit_cleanups(const Scope& scope, size_t base, Body& out) {
        for (size_t i = scope.cleanups.size(); i > base; --i) {
            const auto& cleanup = scope.cleanups[i - 1];
            if (const auto* deferred = std::get_if<DeferredBlock>(&cleanup)) {
                Scope saved{deferred->vars, {}, std::nullopt, true};
                if (const auto* index = std::get_if<size_t>(&deferred->start)) {
                    auto start = *index;
                    append(out, ir::IrBlock{parse_block(start, std::move(saved), {"ENDDEFER"})});
                } else {
                    auto start = std::get<KirLine>(deferred->start);
                    append(out, ir::IrBlock{statement_block(start, saved)});
                }
            } else if (const auto* pop = std::get_if<ir::IrContextPop>(&cleanup)) {
                append(out, *pop);
            } else {
                append(out, ir::IrMemPop{});
            }
        }
    }

    bool falls_through(const ir::IrExpr& value) const {
        if (const auto* with = std::get_if<ir::IrWithExpr>(&value.kind)) {
            return falls_through(with->body_stmts) && (!with->body_tail || falls_through(*with->body_tail));
        }
        if (const auto* branch = std::get_if<ir::IrIfExpr>(&value.kind)) {
            const bool yes = falls_through(branch->then_stmts) && (!branch->then_tail || falls_through(*branch->then_tail));
            const bool no = falls_through(branch->else_stmts) && (!branch->else_tail || falls_through(*branch->else_tail));
            if (const auto* cond = std::get_if<ir::IrBoolLit>(&branch->cond->kind)) return cond->value ? yes : no;
            return yes || no;
        }
        if (const auto* match = std::get_if<ir::IrMatch>(&value.kind)) {
            return !exhaustive(*match) || std::ranges::any_of(match->arms, [&](const auto& arm) {
                return falls_through(arm.body_stmts) && (!arm.body_tail || falls_through(*arm.body_tail));
            });
        }
        return true;
    }

    bool falls_through(const Body& body) const {
        for (const auto& stmt : body) {
            if (std::holds_alternative<ir::IrReturn>(stmt->kind) ||
                std::holds_alternative<ir::IrBreak>(stmt->kind) ||
                std::holds_alternative<ir::IrContinue>(stmt->kind)) {
                return false;
            }
            if (const auto* block = std::get_if<ir::IrBlock>(&stmt->kind)) {
                if (!falls_through(block->stmts)) return false;
            }
            if (const auto* branch = std::get_if<ir::IrIf>(&stmt->kind)) {
                if (const auto* cond = std::get_if<ir::IrBoolLit>(&branch->cond->kind)) {
                    if (!falls_through(cond->value ? branch->then_stmts : branch->else_stmts)) return false;
                } else if (!falls_through(branch->then_stmts) && !falls_through(branch->else_stmts)) {
                    return false;
                }
            }
            if (const auto* statement = std::get_if<ir::IrExprStmt>(&stmt->kind)) {
                if (!falls_through(*statement->expr)) return false;
            }
            if (const auto* binding = std::get_if<ir::IrLet>(&stmt->kind)) {
                if (!falls_through(*binding->init)) return false;
            }
        }
        return true;
    }

    static bool take_form(KirLine& line, std::string_view head) {
        auto cursor = line;
        if (!cursor.take('(') || cursor.word() != head) return false;
        line = cursor;
        return true;
    }

    Branch expression_branch(KirLine& line, const Scope& scope, Type type, const MatchFacts* facts = nullptr) {
        if (take_form(line, "block")) {
            auto block = inline_block_body(line, scope, type);
            line.expect(')');
            return block;
        }
        // Branch facts apply to a direct expression, before any block statements can run.
        auto value = parse_expr(line, scope, facts);
        check_assignment(type, value->type, line);
        return {{}, std::move(value)};
    }

    Branch inline_block(KirLine& line, const Scope& scope, Type type) {
        if (!take_form(line, "block")) line.fail("expected a (block ...) body");
        auto block = inline_block_body(line, scope, type);
        line.expect(')');
        return block;
    }

    Body statement_block(KirLine& line, const Scope& scope) {
        return inline_block(line, scope, tp_.void_type()).stmts;
    }

    ir::IrExprPtr save_value(Body& body, ir::IrExprPtr value, Type type) {
        auto name = "$kir.value." + std::to_string(next_binding_++);
        append(body, ir::IrLet{name, type, false, std::move(value)});
        return expr(type, ir::IrVar{std::move(name)});
    }

    Branch inline_block_body(KirLine& line, Scope scope, Type type) {
        const auto base = scope.cleanups.size();
        Branch branch;
        while (line.peek() != ')') {
            line.expect('(');
            const auto key = line.word();
            if (key == "tail") {
                branch.tail = parse_expr(line, scope);
                check_assignment(type, branch.tail->type, line);
                line.expect(')');
                break;
            }
            inline_statement(key, line, scope, branch.stmts);
            line.expect(')');
        }
        if (!branch.tail && type != tp_.void_type() && falls_through(branch.stmts)) {
            line.fail("a value-producing block requires a tail or a control-flow exit");
        }
        if (branch.tail && type == tp_.void_type()) {
            append(branch.stmts, ir::IrExprStmt{std::move(branch.tail)});
        } else if (branch.tail && scope.cleanups.size() > base) {
            // Evaluate the tail with its scope still active and preserve its value across defers.
            const auto tail_type = branch.tail->type;
            branch.tail = save_value(branch.stmts, std::move(branch.tail), tail_type);
        }
        emit_cleanups(scope, base, branch.stmts);
        return branch;
    }

    void inline_statement(const std::string& key, KirLine& line, Scope& scope, Body& body) {
        if (simple_statement(key, line, scope, body)) return;
        if (key == "if") {
            auto cond = condition(line, scope);
            auto yes = statement_block(line, scope);
            Body no;
            if (line.peek() == '(') no = statement_block(line, scope);
            append(body, ir::IrIf{std::move(cond), std::move(yes), std::move(no)});
        } else if (key == "while") {
            auto cond = condition(line, scope);
            auto loop = scope;
            loop.loop_base = loop.cleanups.size();
            append(body, ir::IrWhile{std::move(cond), statement_block(line, loop)});
        } else if (key == "for") {
            auto loop = scope;
            auto range = for_header(line, loop);
            range.body = statement_block(line, loop);
            append(body, std::move(range));
        } else if (key == "block") {
            append(body, ir::IrBlock{inline_block_body(line, scope, tp_.void_type()).stmts});
        } else if (key == "match") {
            append(body, ir::IrExprStmt{inline_match(line, scope)});
        } else if (key == "defer") {
            const auto start = line;
            Scope deferred{scope.vars, {}, std::nullopt, true};
            (void)statement_block(line, deferred);
            scope.cleanups.push_back(DeferredBlock{start, scope.vars});
        } else {
            line.fail("unexpected inline statement " + key);
        }
    }

    ir::IrForRange for_header(KirLine& line, Scope& loop) {
        const auto name = line.word();
        auto start = parse_expr(line, loop);
        auto end = parse_expr(line, loop);
        check_type(tp_.i64_type(), start->type, line);
        check_type(tp_.i64_type(), end->type, line);
        const auto inclusive = flag(line, line.word());
        loop.loop_base = loop.cleanups.size();
        auto binding = bind(loop, name, tp_.i64_type());
        return {std::move(binding), std::move(start), std::move(end), inclusive, {}};
    }

    Body parse_block(size_t& i, Scope scope, std::initializer_list<std::string_view> endings) {
        const auto base = scope.cleanups.size();
        Body body;
        while (i < lines_.size()) {
            auto line = line_at(i);
            const auto key = line.word();
            if (std::ranges::find(endings, key) != endings.end()) break;
            ++i;
            statement(key, i, line, scope, body);
            line.end();
        }
        emit_cleanups(scope, base, body);
        return body;
    }

    bool simple_statement(const std::string& key, KirLine& line, Scope& scope, Body& body) {
        if (key == "LET" || key == "let") {
            const auto name = line.word();
            const auto type = parse_ty(line);
            auto value = parse_expr(line, scope);
            check_assignment(type, value->type, line);
            if (!legacy_ && name != "_") require_value(type, line);
            append(body, ir::IrLet{bind(scope, name, type), type, true, std::move(value)});
        } else if (!legacy_ && key == "ARRAY_SET") {
            auto place = parse_expr(line, scope);
            const auto array = native_array(place->type, line);
            if (!is_place(*place)) line.fail("ARRAY_SET requires an addressable fixed array place");
            auto index = parse_expr(line, scope);
            check_type(tp_.i64_type(), index->type, line);
            auto value = parse_expr(line, scope);
            check_type(array.element, value->type, line);
            std::vector<ir::IrExprPtr> args;
            args.push_back(std::move(place));
            args.push_back(std::move(index));
            args.push_back(std::move(value));
            append(body, ir::IrExprStmt{expr(tp_.void_type(), ir::IrCall{"$kir.array.set", std::move(args)})});
        } else if (key == "SET" || key == "set" || (!legacy_ && (key == "UPDATE" || key == "update"))) {
            auto op = TokenKind::Eq;
            if (key == "UPDATE" || key == "update") {
                static const std::unordered_map<std::string, TokenKind> ops = {
                    {"+=", TokenKind::PlusEq}, {"-=", TokenKind::MinusEq}, {"*=", TokenKind::StarEq},
                    {"/=", TokenKind::SlashEq}, {"%=", TokenKind::PercentEq}, {"&=", TokenKind::AmpEq},
                    {"|=", TokenKind::PipeEq}, {"^=", TokenKind::CaretEq}, {"<<=", TokenKind::ShlEq},
                    {">>=", TokenKind::ShrEq},
                };
                const auto it = ops.find(line.word());
                if (it == ops.end()) line.fail("unknown compound assignment operator");
                op = it->second;
            }
            auto place = !legacy_ && line.peek() == '(' ? parse_expr(line, scope) : variable(line, scope);
            if (!is_place(*place)) line.fail("SET requires an assignable place");
            auto value = parse_expr(line, scope);
            check_assignment(place->type, value->type, line);
            if (op != TokenKind::Eq && !tp_.is_int_type(place->type)) {
                const bool arithmetic = op == TokenKind::PlusEq || op == TokenKind::MinusEq ||
                                        op == TokenKind::StarEq || op == TokenKind::SlashEq;
                if (!arithmetic || !tp_.is_float_type(place->type))
                    line.fail("invalid type for compound assignment");
            }
            if (const auto* variable = std::get_if<ir::IrVar>(&place->kind)) assignments_.push_back(variable->name);
            append(body, ir::IrAssign{op, std::move(place), std::move(value)});
        } else if (key == "EXPR" || key == "expr") {
            append(body, ir::IrExprStmt{parse_expr(line, scope)});
        } else if (!legacy_ && (key == "MUST_TAIL_CALL" || key == "must_tail_call")) {
            if (scope.in_defer || !scope.cleanups.empty()) line.fail("musttail cannot bypass pending cleanup");
            auto value = parse_expr(line, scope);
            auto* call = std::get_if<ir::IrCall>(&value->kind);
            if (!call) line.fail("expected a direct musttail call");
            const auto& signature = lookup(functions_, call->callee, line, "function");
            if (signature.ret != return_type_ || signature.params != parameter_types_)
                line.fail("incompatible musttail ABI");
            call->must_tail = true;
            append(body, ir::IrReturn{std::move(value)});
        } else if (key == "RET" || key == "ret") {
            if (scope.in_defer) line.fail("RET cannot exit a DEFER block");
            ir::IrExprPtr value;
            if (line.peek() && line.peek() != ')') value = parse_expr(line, scope);
            check_assignment(return_type_, value ? value->type : tp_.void_type(), line);
            if (value && !scope.cleanups.empty()) {
                const auto type = value->type;
                if (type == tp_.void_type()) {
                    append(body, ir::IrExprStmt{std::move(value)});
                } else {
                    value = save_value(body, std::move(value), type);
                }
            }
            emit_cleanups(scope, 0, body);
            append(body, ir::IrReturn{std::move(value)});
        } else if (key == "BREAK" || key == "CONTINUE" || key == "break" || key == "continue") {
            if (!scope.loop_base) line.fail(key + " requires an enclosing loop");
            emit_cleanups(scope, *scope.loop_base, body);
            if (key == "BREAK" || key == "break") append(body, ir::IrBreak{});
            else append(body, ir::IrContinue{});
        } else {
            return false;
        }
        return true;
    }

    void statement(const std::string& key, size_t& i, KirLine& line, Scope& scope, Body& body) {
        if (simple_statement(key, line, scope, body)) return;
        if (key == "IF") {
            auto cond = condition(line, scope);
            line.end();
            auto yes = parse_block(i, scope, {"ELSE", "ENDIF"});
            Body no;
            auto next = line_at(i);
            if (next.peek() && next.word() == "ELSE") {
                expect_directive(i, "ELSE");
                no = parse_block(i, scope, {"ENDIF"});
            }
            expect_directive(i, "ENDIF");
            append(body, ir::IrIf{std::move(cond), std::move(yes), std::move(no)});
        } else if (key == "WHILE") {
            auto cond = condition(line, scope);
            line.end();
            auto loop = scope;
            loop.loop_base = loop.cleanups.size();
            auto statements = parse_block(i, std::move(loop), {"ENDWHILE"});
            expect_directive(i, "ENDWHILE");
            append(body, ir::IrWhile{std::move(cond), std::move(statements)});
        } else if (legacy_) {
            line.fail("unexpected KIR 1 statement " + key);
        } else if (key == "FOR") {
            auto loop = scope;
            auto range = for_header(line, loop);
            line.end();
            range.body = parse_block(i, std::move(loop), {"ENDFOR"});
            expect_directive(i, "ENDFOR");
            append(body, std::move(range));
        } else if (key == "DEFER") {
            line.end();
            const auto start = i;
            Scope deferred{scope.vars, {}, std::nullopt, true};
            // Validate the entire deferred body even if declaration is unreachable.
            (void)parse_block(i, std::move(deferred), {"ENDDEFER"});
            expect_directive(i, "ENDDEFER");
            scope.cleanups.push_back(DeferredBlock{start, scope.vars});
        } else if (key == "WITH_MEM" || key == "WITH_CTX") {
            auto inner = scope;
            ir::IrWithExpr with;
            const bool mem = key == "WITH_MEM";
            if (mem) with_mem(line, inner, with);
            else with_context(line, inner, with);
            line.end();
            // IrWithExpr emits the pop on fallthrough. The cleanup stack handles early exits.
            const auto* ending = mem ? "ENDWITH_MEM" : "ENDWITH_CTX";
            with.body_stmts = parse_block(i, std::move(inner), {ending});
            expect_directive(i, ending);
            append(body, ir::IrExprStmt{expr(tp_.void_type(), std::move(with))});
        } else if (key == "MATCH") {
            append(body, ir::IrExprStmt{match_statement(i, line, scope)});
        } else {
            line.fail("unexpected statement " + key + " in this block");
        }
    }
};

bool deserialize_kir_module_impl(std::string_view text, kir::TypePool& tp, ir::IrModule& mod,
                                 std::string& err, kir::TypePool* c_types,
                                 KirModuleSource* source) {
    try {
        KirDeserializer parser(text, tp, mod, source);
        parser.parse();
        if (c_types) *c_types = parser.c_layout_types();
        return true;
    } catch (const KirError& error) {
        err = error.message;
        return false;
    }
}

struct KirLayoutQuery {
    kir::TypePool types;
    ir::IrModule module;
    llvm::LLVMContext context;
    KirDeserializer parser;
    LlvmLowerer lowerer;

    KirLayoutQuery(std::string_view declarations, const llvm::TargetMachine& target)
        : parser(declarations, types, module, nullptr),
          lowerer(parse(), context, target, true, false, false, false, nullptr) {}

    const ir::IrModule& parse() {
        parser.parse();
        return module;
    }
};

const llvm::TargetMachine* layout_target(std::string_view triple) {
    thread_local std::string active_triple;
    thread_local std::unique_ptr<llvm::TargetMachine> target;
    if (!target || active_triple != triple) {
        std::string error;
        target = create_target_machine(triple, llvm::OptimizationLevel::O0, error);
        active_triple = triple;
    }
    return target.get();
}

ir::IrExprPtr clone_ir_expr(const ir::IrExpr& source);
ir::IrStmtPtr clone_ir_stmt(const ir::IrStmt& source);

ir::IrExprPtr clone_ir_expr_optional(const ir::IrExprPtr& source) {
    return source ? clone_ir_expr(*source) : nullptr;
}

std::vector<ir::IrExprPtr> clone_exprs(const std::vector<ir::IrExprPtr>& source) {
    std::vector<ir::IrExprPtr> result;
    result.reserve(source.size());
    for (const auto& value : source) result.push_back(clone_ir_expr_optional(value));
    return result;
}

std::vector<ir::IrStmtPtr> clone_stmts(const std::vector<ir::IrStmtPtr>& source) {
    std::vector<ir::IrStmtPtr> result;
    result.reserve(source.size());
    for (const auto& value : source) result.push_back(value ? clone_ir_stmt(*value) : nullptr);
    return result;
}

ir::IrMatchArm clone_match_arm(const ir::IrMatchArm& source) {
    ir::IrMatchArm result;
    result.pat_kind = source.pat_kind;
    result.int_val = source.int_val;
    result.union_member_idx = source.union_member_idx;
    result.enum_type = source.enum_type;
    result.bindings = source.bindings;
    result.binding_types = source.binding_types;
    result.body_stmts = clone_stmts(source.body_stmts);
    result.body_tail = clone_ir_expr_optional(source.body_tail);
    result.plan = source.plan;
    result.guard = clone_ir_expr_optional(source.guard);
    return result;
}

ir::IrSelectArm clone_select_arm(const ir::IrSelectArm& source) {
    ir::IrSelectArm result;
    result.kind = source.kind;
    result.operand = clone_ir_expr_optional(source.operand);
    result.payload = clone_ir_expr_optional(source.payload);
    result.binder = source.binder;
    result.body = clone_ir_expr_optional(source.body);
    result.element = source.element;
    result.recv_type = source.recv_type;
    return result;
}

ir::IrExprPtr clone_ir_expr(const ir::IrExpr& source) {
    auto result = std::make_unique<ir::IrExpr>();
    result->type = source.type;
    std::visit(
        [&](const auto& value) {
            using T = std::decay_t<decltype(value)>;
            if constexpr (std::is_same_v<T, ir::IrEnumLit>) {
                ir::IrEnumLit copy;
                copy.enum_name = value.enum_name;
                copy.variant = value.variant;
                copy.tag = value.tag;
                copy.payload = clone_exprs(value.payload);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrWidenError>) {
                ir::IrWidenError copy{value.member_index, nullptr};
                copy.inner = clone_ir_expr_optional(value.inner);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrDisarm>) {
                result->kind = ir::IrDisarm{clone_ir_expr(*value.value), value.cleanup};
            } else if constexpr (std::is_same_v<T, ir::IrUnary>) {
                ir::IrUnary copy{value.op, nullptr};
                copy.operand = clone_ir_expr_optional(value.operand);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrBinary>) {
                ir::IrBinary copy{value.op, nullptr, nullptr};
                copy.lhs = clone_ir_expr_optional(value.lhs);
                copy.rhs = clone_ir_expr_optional(value.rhs);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrIntOp>) {
                ir::IrIntOp copy{value.op_name, nullptr, nullptr};
                copy.lhs = clone_ir_expr_optional(value.lhs);
                copy.rhs = clone_ir_expr_optional(value.rhs);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrCast>) {
                ir::IrCast copy{nullptr, value.target};
                copy.expr = clone_ir_expr_optional(value.expr);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrCall>) {
                ir::IrCall copy{value.callee, {}, value.must_tail, value.borrow_args, value.lazy_import};
                copy.args = clone_exprs(value.args);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrIndirectCall>) {
                ir::IrIndirectCall copy{nullptr, {}};
                copy.callee = clone_ir_expr_optional(value.callee);
                copy.args = clone_exprs(value.args);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrIsolate>) {
                result->kind = ir::IrIsolate{value.target, clone_exprs(value.captures)};
            } else if constexpr (std::is_same_v<T, ir::IrSpawnClosure>) {
                ir::IrSpawnClosure copy{value.scoped, nullptr, value.target, {}, nullptr};
                copy.handle = clone_ir_expr_optional(value.handle);
                copy.captures = clone_exprs(value.captures);
                copy.environment = clone_ir_expr_optional(value.environment);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrHeapBox>) {
                ir::IrHeapBox copy{value.operation, nullptr};
                copy.operand = clone_ir_expr_optional(value.operand);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrChannelSlot>) {
                ir::IrChannelSlot copy{value.operation, value.element, nullptr};
                copy.operand = clone_ir_expr_optional(value.operand);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrField>) {
                ir::IrField copy{nullptr, value.field, value.field_index};
                copy.base = clone_ir_expr_optional(value.base);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrStructLit>) {
                ir::IrStructLit copy;
                copy.struct_name = value.struct_name;
                copy.fields.reserve(value.fields.size());
                for (const auto& [name, init] : value.fields)
                    copy.fields.emplace_back(name, clone_ir_expr(*init));
                copy.spread_base = clone_ir_expr_optional(value.spread_base);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrSliceLit>) {
                ir::IrSliceLit copy{{}};
                copy.elements = clone_exprs(value.elements);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrSliceLen>) {
                ir::IrSliceLen copy{nullptr};
                copy.base = clone_ir_expr_optional(value.base);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrSliceByte>) {
                ir::IrSliceByte copy{nullptr, nullptr};
                copy.base = clone_ir_expr_optional(value.base);
                copy.index = clone_ir_expr_optional(value.index);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrSliceSub>) {
                ir::IrSliceSub copy{nullptr, nullptr, nullptr};
                copy.base = clone_ir_expr_optional(value.base);
                copy.start = clone_ir_expr_optional(value.start);
                copy.end = clone_ir_expr_optional(value.end);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrTemplate>) {
                ir::IrTemplate copy{value.parts, {}, value.specs, value.log};
                copy.values = clone_exprs(value.values);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrNew>) {
                ir::IrNew copy{nullptr, nullptr};
                copy.init = clone_ir_expr_optional(value.init);
                copy.manager = clone_ir_expr_optional(value.manager);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrEvacuate>) {
                result->kind = ir::IrEvacuate{clone_ir_expr_optional(value.value), value.use_outer_manager};
            } else if constexpr (std::is_same_v<T, ir::IrWrap>) {
                ir::IrWrap copy{value.kind, nullptr};
                copy.value = clone_ir_expr_optional(value.value);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrTry>) {
                ir::IrTry copy{nullptr, {}};
                copy.expr = clone_ir_expr_optional(value.expr);
                copy.cleanup_on_err = clone_stmts(value.cleanup_on_err);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrOrelse>) {
                ir::IrOrelse copy{nullptr, {}, nullptr};
                copy.lhs = clone_ir_expr_optional(value.lhs);
                copy.fallback_stmts = clone_stmts(value.fallback_stmts);
                copy.fallback = clone_ir_expr_optional(value.fallback);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrCatch>) {
                ir::IrCatch copy{nullptr, value.err_binding, {}, nullptr};
                copy.lhs = clone_ir_expr_optional(value.lhs);
                copy.handler_stmts = clone_stmts(value.handler_stmts);
                copy.handler_tail = clone_ir_expr_optional(value.handler_tail);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrIfExpr>) {
                ir::IrIfExpr copy{nullptr, {}, nullptr, {}, nullptr};
                copy.cond = clone_ir_expr_optional(value.cond);
                copy.then_stmts = clone_stmts(value.then_stmts);
                copy.then_tail = clone_ir_expr_optional(value.then_tail);
                copy.else_stmts = clone_stmts(value.else_stmts);
                copy.else_tail = clone_ir_expr_optional(value.else_tail);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrMatch>) {
                ir::IrMatch copy{nullptr, {}, value.snapshot_enum};
                copy.scrutinee = clone_ir_expr_optional(value.scrutinee);
                copy.arms.reserve(value.arms.size());
                for (const auto& arm : value.arms) copy.arms.push_back(clone_match_arm(arm));
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrSelect>) {
                ir::IrSelect copy{{}};
                copy.arms.reserve(value.arms.size());
                for (const auto& arm : value.arms) copy.arms.push_back(clone_select_arm(arm));
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrContextGet>) {
                ir::IrContextGet copy{value.context_type_id, value.value_type, nullptr};
                copy.key = clone_ir_expr_optional(value.key);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrMakeDyn>) {
                ir::IrMakeDyn copy{value.trait_name, value.concrete_struct, nullptr};
                copy.value = clone_ir_expr_optional(value.value);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrDynCall>) {
                ir::IrDynCall copy{value.trait_name, value.method_index, nullptr, {}};
                copy.receiver = clone_ir_expr_optional(value.receiver);
                copy.args = clone_exprs(value.args);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrWithExpr>) {
                ir::IrWithExpr copy{nullptr, value.mem_position, {}, {}, nullptr};
                copy.mem_push = clone_ir_expr_optional(value.mem_push);
                copy.pushes.reserve(value.pushes.size());
                for (const auto& item : value.pushes)
                    copy.pushes.push_back({item.context_type_id, clone_ir_expr(*item.value),
                                           item.slot, item.decision, item.decision_type, item.trap_info,
                                           item.trap_observer});
                copy.body_stmts = clone_stmts(value.body_stmts);
                copy.body_tail = clone_ir_expr_optional(value.body_tail);
                copy.island = value.island;
                copy.island_handle = clone_ir_expr_optional(value.island_handle);
                copy.save_evacuation_destination = value.save_evacuation_destination;
                result->kind = std::move(copy);
            } else {
                result->kind = value;
            }
        },
        source.kind);
    return result;
}

ir::IrStmtPtr clone_ir_stmt(const ir::IrStmt& source) {
    auto result = std::make_unique<ir::IrStmt>();
    std::visit(
        [&](const auto& value) {
            using T = std::decay_t<decltype(value)>;
            if constexpr (std::is_same_v<T, ir::IrLet>) {
                ir::IrLet copy{value.name, value.type, value.is_mut, nullptr};
                copy.init = clone_ir_expr_optional(value.init);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrLetPattern>) {
                ir::IrLetPattern copy{value.plan, nullptr};
                copy.init = clone_ir_expr_optional(value.init);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrAssign>) {
                ir::IrAssign copy{value.op, nullptr, nullptr, value.span};
                copy.target = clone_ir_expr_optional(value.target);
                copy.value = clone_ir_expr_optional(value.value);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrReturn>) {
                ir::IrReturn copy{nullptr};
                copy.value = clone_ir_expr_optional(value.value);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrExprStmt>) {
                ir::IrExprStmt copy{nullptr};
                copy.expr = clone_ir_expr_optional(value.expr);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrCleanupPush>) {
                result->kind = ir::IrCleanupPush{value.name, value.kind, clone_ir_expr(*value.body)};
            } else if constexpr (std::is_same_v<T, ir::IrBlock>) {
                ir::IrBlock copy;
                copy.stmts = clone_stmts(value.stmts);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrIf>) {
                ir::IrIf copy{nullptr, {}, {}};
                copy.cond = clone_ir_expr_optional(value.cond);
                copy.then_stmts = clone_stmts(value.then_stmts);
                copy.else_stmts = clone_stmts(value.else_stmts);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrWhile>) {
                ir::IrWhile copy{nullptr, {}};
                copy.cond = clone_ir_expr_optional(value.cond);
                copy.body = clone_stmts(value.body);
                result->kind = std::move(copy);
            } else if constexpr (std::is_same_v<T, ir::IrForRange>) {
                ir::IrForRange copy{value.binding, nullptr, nullptr, value.inclusive, {}};
                copy.start = clone_ir_expr_optional(value.start);
                copy.end = clone_ir_expr_optional(value.end);
                copy.body = clone_stmts(value.body);
                result->kind = std::move(copy);
            } else {
                result->kind = value;
            }
        },
        source.kind);
    return result;
}

struct CguShard {
    ir::IrModule module;
    std::string key_source;
    int index = 0;
};

uint64_t stable_shard_hash(std::string_view text) {
    uint64_t hash = 14695981039346656037ULL;
    for (const unsigned char value : text) {
        hash ^= value;
        hash *= 1099511628211ULL;
    }
    return hash;
}

ir::IrFunction clone_function_without_body(const ir::IrFunction& source, bool declaration) {
    ir::IrFunction copy;
    copy.name = source.name;
    copy.params = source.params;
    copy.ret_type = source.ret_type;
    copy.is_extern = declaration;
    copy.from_metadata = source.from_metadata;
    copy.wasm_math_intrinsic = source.wasm_math_intrinsic;
    copy.export_symbol = declaration ? std::string{} : source.export_symbol;
    copy.inline_mode = source.inline_mode;
    copy.cold = source.cold;
    copy.hot = source.hot;
    copy.borrow_mut_self = source.borrow_mut_self;
    copy.package_name = source.package_name;
    return copy;
}

std::string function_abi_signature(const ir::IrFunction& fn, const kir::TypePool& types) {
    std::string text = fn.name;
    text.push_back(' ');
    text += types.to_string(fn.ret_type);
    text.push_back('(');
    for (size_t index = 0; index < fn.params.size(); ++index) {
        if (index) text.push_back(',');
        if (fn.params[index].borrowed) text += "mut ";
        text += types.to_string(fn.params[index].type);
    }
    text.push_back(')');
    if (fn.borrow_mut_self) text += " borrow_mut_self";
    return text;
}

std::string stable_source_file_key(std::string_view file) {
    const std::filesystem::path path{std::string(file)};
    const auto name = path.filename().generic_string();
    const auto parent = path.parent_path().filename().generic_string();
    return parent.empty() ? name : parent + "/" + name;
}

std::string normalize_kir_key_text(std::string_view text) {
    std::string normalized;
    size_t start = 0;
    while (start < text.size()) {
        const auto end = text.find('\n', start);
        std::string_view line = text.substr(start, end == std::string_view::npos ? text.size() - start
                                                                                : end - start);
        const auto first = line.find_first_not_of(" \t\r");
        if (first != std::string_view::npos) {
            line.remove_prefix(first);
            while (!line.empty() && (line.back() == ' ' || line.back() == '\t' || line.back() == '\r'))
                line.remove_suffix(1);
            if (!line.empty() && line.front() != ';') {
                normalized.append(line);
                normalized.push_back('\n');
            }
        }
        if (end == std::string_view::npos) break;
        start = end + 1;
    }
    return normalized;
}

std::vector<int> assign_cgu_functions(const ir::IrModule& module, const KirModuleSource& source,
                                     int shard_count) {
    std::unordered_set<std::string> source_files;
    for (const auto& fn : module.functions) {
        if (fn.is_extern || fn.name == "main") continue;
        if (const auto found = source.locations.functions.find(fn.name);
            found != source.locations.functions.end() && !found->second.file.empty()) {
            source_files.insert(stable_source_file_key(found->second.file));
        }
    }
    const bool use_file_affinity = source_files.size() >= 2;
    std::vector<int> assignment;
    assignment.reserve(module.functions.size());
    for (const auto& fn : module.functions) {
        if (fn.name == "main") {
            assignment.push_back(0);
            continue;
        }
        if (fn.is_extern) {
            assignment.push_back(-1);
            continue;
        }
        std::string seed = fn.name;
        if (const auto found = source.locations.functions.find(fn.name);
            found != source.locations.functions.end() && !found->second.file.empty()) {
            const auto file = stable_source_file_key(found->second.file);
            seed = use_file_affinity ? "file:" + file : file + "::" + fn.name;
        }
        assignment.push_back(static_cast<int>(stable_shard_hash(seed) % static_cast<uint64_t>(shard_count)));
    }
    return assignment;
}

void key_cgu_shards(const ir::IrModule& module, const KirModuleSource& source,
                    std::span<const int> assignment, std::vector<CguShard>& shards) {
    std::vector<std::string> signatures;
    signatures.reserve(module.functions.size());
    for (const auto& fn : module.functions) {
        if (fn.name == "main") continue;
        signatures.push_back(function_abi_signature(fn, *module.types));
    }
    std::ranges::sort(signatures);

    const auto aggregates = normalize_kir_key_text(source.global_text);
    for (auto& shard : shards) {
        std::string text = "shard=" + std::to_string(shard.index) + "/" + std::to_string(shards.size()) + "\n";
        text += "package=" + module.package_name + "\n";
        text += "aggregates\n";
        text += aggregates;
        text += "\nexterns\n";
        for (const auto& signature : signatures) {
            text += signature;
            text.push_back('\n');
        }
        for (size_t i = 0; i < module.functions.size(); ++i) {
            if (assignment[i] != shard.index) continue;
            const auto& fn = module.functions[i];
            if (const auto body = source.function_text.find(fn.name); body != source.function_text.end()) {
                text += "function ";
                text += fn.name;
                text.push_back('\n');
                text += normalize_kir_key_text(body->second);
                text.push_back('\n');
            }
            const auto found = source.locations.functions.find(fn.name);
            if (found == source.locations.functions.end()) continue;
            const auto& locations = found->second;
            if (locations.first.line == 0 && locations.instructions.empty()) continue;
            const auto file_key = [&](uint32_t file_id) {
                const auto* path = source.locations.file(file_id);
                return path && !path->empty() ? stable_source_file_key(*path)
                                              : std::to_string(file_id);
            };
            text += "decl-loc ";
            text += locations.file.empty() ? file_key(locations.first.file_id)
                                           : stable_source_file_key(locations.file);
            text.push_back(' ');
            text += std::to_string(locations.first.line);
            text.push_back(' ');
            text += std::to_string(locations.first.column);
            text.push_back('\n');
            for (const auto& location : locations.instructions) {
                text += "stmt-loc ";
                text += file_key(location.file_id);
                text.push_back(' ');
                text += std::to_string(location.line);
                text.push_back(' ');
                text += std::to_string(location.column);
                text.push_back('\n');
            }
        }
        shard.key_source = std::move(text);
    }
}

void materialize_cgu_shard(const ir::IrModule& module, std::span<const int> assignment,
                           CguShard& shard) {
    shard.module.package_name = module.package_name;
    shard.module.types = module.types;
    shard.module.struct_types = module.struct_types;
    shard.module.enum_types = module.enum_types;
    shard.module.vtables = module.vtables;
    shard.module.manager_policies = module.manager_policies;
    shard.module.functions.reserve(module.functions.size());
    for (size_t i = 0; i < module.functions.size(); ++i) {
        const auto& fn = module.functions[i];
        const bool defined_here = assignment[i] == shard.index;
        if (fn.name == "main" && !defined_here) continue;
        auto copy = clone_function_without_body(fn, !defined_here);
        if (defined_here) copy.body = clone_stmts(fn.body);
        else if (!fn.is_extern) copy.from_metadata = true;
        shard.module.functions.push_back(std::move(copy));
    }
}

std::string kir_cache_digest(std::string_view bytes) {
    llvm::BLAKE3 hash;
    hash.update(llvm::StringRef(bytes));
    return llvm::toHex(hash.final(), /*LowerCase=*/true);
}

std::string cache_file_digest(const std::filesystem::path& path, bool allow_empty = false) {
    std::error_code ec;
    if (!std::filesystem::is_regular_file(path, ec)) return {};
    const auto buffer = llvm::MemoryBuffer::getFile(path.string(), /*IsText=*/false,
                                                    /*RequiresNullTerminator=*/false);
    if (!buffer || (!allow_empty && (*buffer)->getBufferSize() == 0)) return {};
    return kir_cache_digest((*buffer)->getBuffer());
}

const std::string& kir_compiler_digest() {
    static const auto digest = cache_file_digest(llvm::sys::fs::getMainExecutable(
        "keelc", reinterpret_cast<void*>(&kir_compiler_digest)));
    return digest;
}

// This entry point builds ordinary KIR. Contracts are covered by the KIR
// bytes (and per-shard attributes). Trace, probes, path maps and evidence
// use separate codegen paths that materialize the IR.
std::string kir_codegen_fingerprint(const CodegenOptions& opts) {
    std::string material = "keel-cgu-v11\n";
    material += "compiler=" + kir_compiler_digest() + "\n";
    material += std::string("llvm=") + LLVM_VERSION_STRING + "\n";
    material += "target=" + normalized_target(opts.target_triple).str() + "\n";
    material += "opt=" + std::to_string(opts.opt_level) + "\n";
    material += "release=" + std::to_string(opts.release_opt) + "\n";
    material += "verify=" + std::to_string(opts.verify_llvm) + "\n";
    material += "coro=" + std::string(coro_mode_name(effective_coro_mode(opts.coro_mode))) + "\n";
    material += "shared=" + std::to_string(opts.shared_library) + "\n";
    if (opts.native_dylib_symbols) {
        std::vector<std::string_view> symbols(opts.native_dylib_symbols->begin(), opts.native_dylib_symbols->end());
        std::ranges::sort(symbols);
        for (const auto symbol : symbols) material += "native-symbol=" + std::string(symbol) + "\n";
    }
    material += "symbols=" + std::to_string(static_cast<int>(opts.release_symbols)) + "\n";
    material += "wasm-debug=" + std::to_string(opts.wasm_debug) + "\n";
    if (build::current_cache_zones().low_io()) material += "low-io=1\n";
    for (const char* name : {"KEEL_SANITIZE_MEM", "KEEL_SANITIZE_QUARANTINE"}) {
        const char* value = std::getenv(name);
        if (value) material += std::string(name) + "=" + kir_cache_digest(value) + "\n";
    }
    return kir_cache_digest(material);
}

struct NativePackageGroup {
    std::string name;
    std::vector<size_t> definitions;
    std::unordered_set<std::string> vtables;
    std::string archive_key;
};

struct NativeDependencyPartition {
    std::map<std::string, NativePackageGroup> packages;
    std::unordered_set<std::string> exports;
    std::unordered_set<std::string> workspace_vtables;
    std::vector<std::string> owners;
};

llvm::Expected<std::unordered_set<std::string>> native_runtime_exports(llvm::StringRef path) {
    auto binary = llvm::object::ObjectFile::createObjectFile(path);
    if (!binary) return binary.takeError();

    // The native link also supplies the separate crypto archive.
    std::unordered_set<std::string> symbols{
        "keel_ed25519_public_key_from_seed", "keel_ed25519_sign",
        "keel_ed25519_verify", "keel_ed25519_verify_parts"};
    const auto* image = binary->getBinary();
    if (const auto* macho = llvm::dyn_cast<llvm::object::MachOObjectFile>(image)) {
        llvm::Error error = llvm::Error::success();
        for (const auto& symbol : macho->exports(error)) {
            auto name = symbol.name();
            if (name.consume_front("_")) symbols.insert(name.str());
        }
        if (error) return error;
    } else if (const auto* elf = llvm::dyn_cast<llvm::object::ELFObjectFileBase>(image)) {
        using llvm::object::SymbolRef;
        for (const auto& symbol : elf->getDynamicSymbolIterators()) {
            auto flags = symbol.getFlags();
            if (!flags) return flags.takeError();
            if (!(*flags & SymbolRef::SF_Exported) || (*flags & SymbolRef::SF_Undefined)) continue;
            auto name = symbol.getName();
            if (!name) return name.takeError();
            symbols.insert(name->str());
        }
    } else if (const auto* coff = llvm::dyn_cast<llvm::object::COFFObjectFile>(image)) {
        for (const auto& symbol : coff->export_directories()) {
            llvm::StringRef name;
            if (auto error = symbol.getSymbolName(name)) return error;
            if (!name.empty()) symbols.insert(name.str());
        }
    }
    return symbols;
}

NativeDependencyPartition partition_native_dependencies(const ir::IrModule& module, const KirModuleSource& source,
                                                         const NativeDependencyLink& inputs,
                                                         bool has_native_inputs, llvm::StringRef shared_runtime) {
    NativeDependencyPartition partition;
    const auto count = module.functions.size();
    partition.owners.resize(count);
    std::unordered_map<std::string, size_t> definitions;
    std::unordered_set<std::string> foreign_symbols;
    std::unordered_set<std::string> runtime_symbols;
    if (has_native_inputs) {
        auto exports = native_runtime_exports(shared_runtime);
        if (exports) runtime_symbols = std::move(*exports);
        // Keep foreign calls in the executable when the ABI cannot be read.
        else llvm::consumeError(exports.takeError());
    }
    std::unordered_map<std::string, const ir::IrVtable*> vtables;
    for (const auto& vt : module.vtables) vtables.emplace(vt.trait_name + "::" + vt.concrete_struct, &vt);

    std::vector<size_t> work;
    for (size_t i = 0; i < count; ++i) {
        const auto& fn = module.functions[i];
        if (fn.is_extern) {
            if (has_native_inputs && !fn.from_metadata && !runtime_symbols.contains(fn.name))
                foreign_symbols.insert(fn.name);
            continue;
        }
        definitions.emplace(fn.name, i);
        if (!fn.export_symbol.empty()) definitions.emplace(fn.export_symbol, i);
        const auto loc = source.locations.functions.find(fn.name);
        if (loc == source.locations.functions.end() || fn.name == "main" || fn.name == "keel_vthread_entry") continue;
        const auto file = inputs.sources.find(loc->second.file);
        if (file == inputs.sources.end()) continue;
        const auto& owner = file->second.lock_digest;
        partition.owners[i] = owner;
        partition.packages[owner].name = file->second.package;
        work.push_back(i);
    }
    if (work.empty()) return partition;

    std::vector<ir::FunctionReferences> references(count);
    std::vector<bool> requires_native_input(count);
    std::vector<std::vector<size_t>> callees(count), callers(count);
    for (size_t i = 0; i < count; ++i) {
        const auto& fn = module.functions[i];
        if (fn.is_extern) continue;
        auto& refs = references[i];
        refs = ir::function_references(fn);
        for (const auto& name : refs.vtables) {
            const auto vt = vtables.find(name);
            if (vt != vtables.end()) refs.symbols.insert(vt->second->method_fns.begin(), vt->second->method_fns.end());
        }
        // Numeric submissions implicitly reference the executable's dispatcher.
        if (std::ranges::any_of(refs.symbols, is_numeric_task_submission))
            refs.symbols.insert("keel_vthread_entry");
        for (const auto& name : refs.symbols) {
            const auto target = definitions.find(name);
            if (target == definitions.end()) {
                // These declarations may resolve to workspace-owned C/C++
                // objects or libraries. Keep that binding in the executable.
                if (foreign_symbols.contains(name)) requires_native_input[i] = true;
                continue;
            }
            callees[i].push_back(target->second);
            callers[target->second].push_back(i);
        }
    }

    // Standard libraries and compiler-generated helpers used by a package
    // travel with the merged image. Application code remains in the CGUs.
    const std::string support = "@support";
    for (size_t next = 0; next < work.size(); ++next) {
        for (const auto callee : callees[work[next]]) {
            if (!partition.owners[callee].empty() || requires_native_input[callee]) continue;
            const auto& fn = module.functions[callee];
            const auto loc = source.locations.functions.find(fn.name);
            const bool bundled = loc == source.locations.functions.end() || loc->second.file.empty() ||
                (loc->second.file.starts_with("../") && !inputs.workspace_sources.contains(loc->second.file)) ||
                loc->second.file.starts_with("<");
            if (fn.name == "main" || fn.name == "keel_vthread_entry" || !bundled) continue;
            partition.owners[callee] = support;
            work.push_back(callee);
        }
    }

    // A specialization that directly calls application code belongs in L2,
    // along with any package functions that need it. L1 has no upward imports.
    std::vector<size_t> workspace;
    for (size_t i = 0; i < count; ++i) {
        if (requires_native_input[i]) partition.owners[i].clear();
        if (partition.owners[i].empty()) workspace.push_back(i);
    }
    for (size_t next = 0; next < workspace.size(); ++next) {
        for (const auto caller : callers[workspace[next]]) {
            if (partition.owners[caller].empty()) continue;
            partition.owners[caller].clear();
            workspace.push_back(caller);
        }
    }
    for (size_t i = 0; i < count; ++i) {
        const auto& owner = partition.owners[i];
        const auto& refs = references[i];
        if (owner.empty()) {
            partition.workspace_vtables.insert(refs.vtables.begin(), refs.vtables.end());
            for (const auto callee : callees[i])
                if (!partition.owners[callee].empty()) partition.exports.insert(module.functions[callee].name);
            continue;
        }
        auto& package = partition.packages[owner];
        package.definitions.push_back(i);
        package.vtables.insert(refs.vtables.begin(), refs.vtables.end());
        const auto& name = module.functions[i].name;
        const auto loc = source.locations.functions.find(name);
        if (owner != support && loc != source.locations.functions.end() && loc->second.is_pub)
            partition.exports.insert(name);
    }
    if (const auto found = partition.packages.find(support); found != partition.packages.end())
        found->second.name = "keel.native_support";
    std::erase_if(partition.packages, [](const auto& entry) { return entry.second.definitions.empty(); });
    return partition;
}

void keep_native_vtables(ir::IrModule& module, const std::unordered_set<std::string>& tables) {
    std::erase_if(module.vtables, [&](const auto& vt) {
        return !tables.contains(vt.trait_name + "::" + vt.concrete_struct);
    });
}

bool prepare_native_dependencies(ir::IrModule& module, const KirModuleSource& source,
                                 CodegenOptions& opts, NativeDependencyPartition& partition,
                                 std::vector<std::string>& libraries, std::string& error) {
    namespace fs = std::filesystem;
    const auto& inputs = *opts.native_dependencies;
    const auto shared_runtime = LlvmBackend::shared_runtime_library();
    partition = partition_native_dependencies(module, source, inputs, !libraries.empty(), shared_runtime);
    if (partition.packages.empty()) return true;

    auto package_opts = opts;
    package_opts.shared_library = true;
    package_opts.native_dylib_symbols = &partition.exports;
    // Archive keys include the exported ABI and declarations used to lower
    // cross-package calls. Full aggregate layouts are conservative inputs.
    const auto abi = kir_codegen_fingerprint(package_opts) + "\n" + normalize_kir_key_text(source.global_text);
    auto merge_key = "keel-native-deps-v1\n" + cache_file_digest(shared_runtime) + "\n";
    std::vector<std::string> signatures;
    for (const auto& fn : module.functions) {
        if (fn.name != "main") signatures.push_back(function_abi_signature(fn, *module.types));
    }
    std::ranges::sort(signatures);
    for (auto& [pin, package] : partition.packages) {
        std::string material = abi + "\n" + pin + "\n";
        for (const auto index : package.definitions) {
            const auto& fn = module.functions[index];
            material += function_abi_signature(fn, *module.types) + "\n" + source.function_text.at(fn.name) + "\n";
            if (const auto loc = source.locations.functions.find(fn.name); loc != source.locations.functions.end())
                material += loc->second.file + ":" + std::to_string(loc->second.first.line) + "\n";
        }
        // Call and declaration ABI can change independently of the body text.
        for (const auto& signature : signatures) material += signature + "\n";
        package.archive_key = kir_cache_digest(material);
        merge_key += pin + " " + package.archive_key + "\n";
    }

    const build::GlobalCacheLayout layout(inputs.cache_root);
    build::ActionCache cache(inputs.cache_root);
    const auto link = [&](const fs::path& library, std::string& failure) {
        std::vector<std::string> archives;
        const auto scratch = library.parent_path();
        for (const auto& [pin, package] : partition.packages) {
            const auto compile = [&](build::ActionOutputs& outputs, std::string& message) {
                CguShard shard;
                std::vector<int> assignment(module.functions.size(), -1);
                for (auto index : package.definitions) assignment[index] = 0;
                materialize_cgu_shard(module, assignment, shard);
                keep_native_vtables(shard.module, package.vtables);
                const auto object = (scratch / "package.o").string();
                const auto archive = (scratch / "package.a").string();
                LlvmBackend backend;
                if (!backend.compile_object(shard.module, object, message, package_opts, &source.locations) ||
                    !LlvmBackend::archive_objects({object}, archive, message)) return false;
                const auto bytes = llvm::MemoryBuffer::getFile(archive, false, false);
                if (!bytes) {
                    message = "cannot read PIC archive: " + bytes.getError().message();
                    return false;
                }
                build::HostBmeta bmeta{.pkg_name = package.name, .semantic_fingerprint = {},
                    .link_fingerprint = {}, .symbols = {}, .json_payload = {}};
                for (auto index : package.definitions) {
                    const auto& fn = module.functions[index];
                    if (partition.exports.contains(fn.name))
                        bmeta.symbols.push_back(build::make_exported_symbol(build::ExportKind::Function, fn.name,
                            function_abi_signature(fn, *module.types), false, false));
                }
                outputs.artifacts.emplace("package.a", (*bytes)->getBuffer().str());
                outputs.public_bmeta = build::encode_bmeta_bin(
                    build::finalize_bmeta(std::move(bmeta), kir_cache_digest((*bytes)->getBuffer())));
                std::error_code ignored;
                fs::remove(object, ignored);
                fs::remove(archive, ignored);
                return true;
            };
            build::CachedActionResult artifact;
            if (!cache.run_native_package(package.archive_key, compile, artifact, failure)) return false;
            archives.push_back(layout.cas_path(artifact.artifacts.at("package.a")).string());
        }
        package_opts.merge_package_archives = true;
        return LlvmBackend::link_shared_library(archives, library.string(), failure, {}, package_opts);
    };

    fs::path library;
    if (!build::cache_native_dylib(layout, kir_cache_digest(merge_key), LlvmBackend::shared_library_suffix(),
                                  link, library, error)) return false;
#if defined(_WIN32)
    library.replace_extension(".lib");
#endif
    libraries.push_back(library.string());
    opts.native_dylib_symbols = &partition.exports;
    for (size_t i = 0; i < module.functions.size(); ++i) {
        if (partition.owners[i].empty()) continue;
        // Keep the original Keel calling convention and symbol spelling.
        auto& fn = module.functions[i];
        fn.body.clear();
        fn.is_extern = true;
        fn.from_metadata = true;
    }
    keep_native_vtables(module, partition.workspace_vtables);
    return true;
}

bool cgu_split_dwarf(const CodegenOptions& opts) {
#if defined(__linux__)
    return opts.opt_level == 0 && !normalized_target(opts.target_triple).isWasm();
#else
    (void)opts;
    return false;
#endif
}

// The checksummed index records the version of each artifact observed by the
// publisher. Legacy digest-only sidecars remain usable with full verification.
std::string cgu_stat_digest(const std::filesystem::path& path) {
    llvm::sys::fs::file_status status;
    if (llvm::sys::fs::status(path.string(), status) || !llvm::sys::fs::is_regular_file(status)) return {};
    return kir_cache_digest(std::to_string(status.getSize()) + ":" +
        std::to_string(status.getLastModificationTime().time_since_epoch().count()));
}

class CguObjectCache {
public:
    CguObjectCache(const CodegenOptions& opts, bool shardable)
        : zones_(build::current_cache_zones()),
          layout_(shardable && opts.enable_cgu_cache && !kir_compiler_digest().empty()
                      ? zones_.hot_exec : std::filesystem::path{}),
          split_dwarf_(enabled() && !zones_.low_io() && cgu_split_dwarf(opts)),
          full_verify_(std::getenv("KEEL_CACHE_FULL_VERIFY") &&
                       std::string_view(std::getenv("KEEL_CACHE_FULL_VERIFY")) == "1") {}

    [[nodiscard]] std::filesystem::path lock_path(std::string_view key) const {
        return build::cache_lock_path(layout_.lock_path(key), zones_.scratch);
    }

    [[nodiscard]] bool enabled() const noexcept { return !layout_.root().empty(); }
    [[nodiscard]] bool split_dwarf() const noexcept { return split_dwarf_; }
    [[nodiscard]] const build::GlobalCacheLayout& layout() const noexcept { return layout_; }

    [[nodiscard]] std::filesystem::path dwo_path_for(std::string_view key) const {
        auto path = layout_.cgu_object_path(key);
        path += ".dwo";
        return path;
    }

    [[nodiscard]] std::optional<std::filesystem::path> lookup(const std::string& key) const {
        if (!enabled()) return std::nullopt;
        const auto path = layout_.cgu_object_path(key);
        const auto index = digest_path_for(key);
        const auto digests = build::read_cgu_cache_index(index);
        const size_t count = split_dwarf_ ? 2 : 1;
        if (digests.size() != count && digests.size() != 2 * count) return lookup_base(key);
        const bool indexed = digests.size() == 2 * count;
        bool refresh = !indexed;
        const auto dwo = dwo_path_for(key);
        std::string metadata[2];
        const auto valid = [&](const auto& artifact, size_t i, bool allow_empty) {
            metadata[i] = cgu_stat_digest(artifact);
            if (metadata[i].empty()) return false;
            const bool matches = indexed && metadata[i] == digests[count + i];
            if (!full_verify_ && matches) return true;
            if (cache_file_digest(artifact, allow_empty) != digests[i] ||
                cgu_stat_digest(artifact) != metadata[i]) return false;
            refresh |= !matches;
            return true;
        };
        if (!valid(path, 0, false) || (split_dwarf_ && !valid(dwo, 1, true)))
            return lookup_base(key);
        if (refresh) {
            // Pulling a bundle or copying an older cache changes file metadata.
            // Recheck content once, then reuse the normalized local metadata.
            std::vector<std::string> updated(digests.begin(), digests.begin() + count);
            updated.insert(updated.end(), metadata, metadata + count);
            build::write_cgu_cache_index(index, updated);
        }
        return path;
    }

    [[nodiscard]] std::filesystem::path make_temp_path(const std::filesystem::path& final_path,
                                                        std::string& error) const {
        namespace fs = std::filesystem;
        try {
            const auto parent = enabled() ? final_path.parent_path() : zones_.scratch;
            build::ensure_cache_directory(parent);
            const auto name = enabled() ? final_path.filename().string() : "keel-cgu.o";
            const auto path = parent / (name + "." + build::cache_random_suffix() +
                                        (enabled() ? ".tmp" : ".tmp.o"));
            int fd = -1;
            if (const auto result = llvm::sys::fs::openFileForWrite(
                    path.string(), fd, llvm::sys::fs::CD_CreateNew)) {
                error = "cannot create CGU temp file: " + result.message();
                return {};
            }
            llvm::sys::fs::closeFile(fd);
            return path;
        } catch (const std::exception& failure) {
            error = failure.what();
            return {};
        }
    }

    [[nodiscard]] bool publish(const std::filesystem::path& object, const std::filesystem::path& dwo,
                               const std::string& key, std::filesystem::path& final_path,
                               std::string& error) const {
        if (!enabled()) {
            final_path = object;
            return true;
        }
        final_path = layout_.cgu_object_path(key);
        std::vector<std::string> digests{cache_file_digest(object)};
        if (split_dwarf_) digests.push_back(cache_file_digest(dwo, /*allow_empty=*/true));
        if (std::ranges::find(digests, "") != digests.end()) {
            error = "cannot verify newly compiled CGU artifacts";
            return false;
        }
        std::string object_stat, dwo_stat;
        if (!publish_file(object, final_path, object_stat, error) ||
            (split_dwarf_ && !publish_file(dwo, dwo_path_for(key), dwo_stat, error))) {
            return false;
        }
        digests.push_back(std::move(object_stat));
        if (split_dwarf_) digests.push_back(std::move(dwo_stat));
        build::write_cgu_cache_index(digest_path_for(key), digests);
        return true;
    }

private:
    [[nodiscard]] std::optional<std::filesystem::path> lookup_base(const std::string& key) const {
        const auto object = layout_.cgu_object_path(key);
        try {
            auto base = build::find_base_cgu(object.lexically_relative(layout_.root()), split_dwarf_,
                                             zones_.read_only_base_dirs);
            if (!base) return std::nullopt;
            const auto hydrate = [&](const auto& path, std::string_view bytes) {
                build::CacheTempFile temp(path);
                temp.write(bytes);
                base->digests.push_back(cgu_stat_digest(temp.path()));
                temp.commit(path, false);
                build::cache_io_stats().sequential_bytes += bytes.size();
            };
            hydrate(object, base->object);
            if (base->dwo) hydrate(dwo_path_for(key), *base->dwo);
            build::write_cgu_cache_index(digest_path_for(key), base->digests);
            return object;
        } catch (const std::exception&) {
            return std::nullopt;
        }
    }

    [[nodiscard]] std::filesystem::path digest_path_for(std::string_view key) const {
        auto path = layout_.cgu_object_path(key);
        path += ".digests";
        return path;
    }

    static bool publish_file(const std::filesystem::path& temp, const std::filesystem::path& path,
                             std::string& stat, std::string& error) {
        try {
            build::sync_cache_file(temp);
            stat = cgu_stat_digest(temp);
            // CGUs are keyed by compilation inputs. Atomic replacement
            // supports repair without invalidating readers of the old inode.
            build::install_cache_file(temp, path, false);
            return true;
        } catch (const std::exception& failure) {
            error = failure.what();
            return false;
        }
    }

    build::CacheZones zones_;
    build::GlobalCacheLayout layout_;
    bool split_dwarf_;
    bool full_verify_;
};

struct CguBuildResult {
    std::vector<std::filesystem::path> objects;
    std::vector<std::filesystem::path> scratch;
    std::vector<std::string> keys;
    int total = 0;
    int hits = 0;
    int misses = 0;
    double body_deserialize_us = 0;
    double lower_us = 0;
    double codegen_us = 0;
    std::string error;
};

void build_sharded_objects(const ir::IrModule& module, const KirModuleSource& source,
                           const CodegenOptions& opts, int shard_count, const CguObjectCache& cache,
                           std::string_view fingerprint, KirDeserializer* pending,
                           CguBuildResult& result) {
    const auto assignment = assign_cgu_functions(module, source, shard_count);
    std::vector<CguShard> shards(static_cast<size_t>(shard_count));
    for (size_t index = 0; index < shards.size(); ++index)
        shards[index].index = static_cast<int>(index);
    if (cache.enabled()) key_cgu_shards(module, source, assignment, shards);
    result.objects.resize(shards.size());
    result.keys.resize(shards.size());
    result.total = shard_count;
    std::vector<bool> misses(shards.size(), false);
    for (size_t index = 0; index < shards.size(); ++index) {
        auto& key = result.keys[index];
        if (cache.enabled()) {
            key = kir_cache_digest(std::string(fingerprint) +
                                   (source.locations.functions.empty() ? "\nlocs=0\n" : "\nlocs=1\n") +
                                   shards[index].key_source);
        }
        if (const auto hit = cache.lookup(key)) {
            result.objects[index] = *hit;
            ++result.hits;
        } else {
            misses[index] = true;
            ++result.misses;
        }
    }

    if (pending) {
        const auto started = monotonic_now_ns();
        pending->parse_bodies([&](size_t function) {
            if (misses[static_cast<size_t>(assignment[function])]) return true;
            // These forms can infer slot types from their operands. Include
            // them in the module-wide check even when their objects are cached.
            // Substring matches may conservatively include bodies with literals.
            const auto& body = source.function_text.at(module.functions[function].name);
            return body.contains("ctx_get") || body.contains("WITH_CTX") || body.contains("with_expr");
        });
        result.body_deserialize_us = elapsed_us(started);
    }
    if (result.misses == 0) return;

    for (size_t i = 0; i < shards.size(); ++i) {
        if (misses[i]) materialize_cgu_shard(module, assignment, shards[i]);
    }

    ensure_targets_initialized();
    std::atomic<size_t> next{0};
    std::atomic<double> lower_sum{0.0};
    std::mutex error_mutex;
    const int worker_count = std::max(1, std::min<int>(
        result.misses, static_cast<int>(std::max(1u, std::thread::hardware_concurrency()))));
    std::vector<std::thread> workers;
    workers.reserve(static_cast<size_t>(worker_count));
    const int64_t codegen_start = monotonic_now_ns();
    for (int worker = 0; worker < worker_count; ++worker) {
        workers.emplace_back([&] {
            for (;;) {
                const auto index = next.fetch_add(1);
                if (index >= shards.size()) return;
                if (!misses[index]) continue;
                const auto& key = result.keys[index];
                std::optional<build::SingleflightLock> lock;
                if (cache.enabled()) {
                    try {
                        lock.emplace(cache.lock_path(key));
                    } catch (const std::exception& failure) {
                        std::lock_guard guard(error_mutex);
                        if (result.error.empty()) result.error = failure.what();
                        continue;
                    }
                    if (const auto hit = cache.lookup(key)) {
                        result.objects[index] = *hit;
                        continue;
                    }
                }
                std::string error;
                const auto temp = cache.make_temp_path(cache.layout().cgu_object_path(key), error);
                std::filesystem::path dwo_temp;
                std::filesystem::path dwo_path;
                if (!temp.empty() && cache.split_dwarf()) {
                    dwo_path = cache.dwo_path_for(key);
                    dwo_temp = cache.make_temp_path(dwo_path, error);
                }
                LlvmBackend backend;
                std::filesystem::path published;
                if (temp.empty() || (cache.split_dwarf() && dwo_temp.empty()) ||
                    !backend.compile_object_shard(shards[index].module, temp.string(), error, opts,
                                                  shards[index].index, shard_count, &source.locations,
                                                  dwo_path.string(), dwo_temp.string()) ||
                    !cache.publish(temp, dwo_temp, key, published, error)) {
                    std::error_code ec;
                    if (!temp.empty()) std::filesystem::remove(temp, ec);
                    if (!dwo_temp.empty()) std::filesystem::remove(dwo_temp, ec);
                    std::lock_guard guard(error_mutex);
                    if (result.error.empty())
                        result.error = "CGU shard " + std::to_string(index) + ": " + error;
                    continue;
                }
                lower_sum.fetch_add(backend.last_timings().llvm_lower_us);
                result.objects[index] = published;
                if (!cache.enabled()) {
                    std::lock_guard guard(error_mutex);
                    result.scratch.push_back(temp);
                }
            }
        });
    }
    for (auto& worker : workers) worker.join();
    result.codegen_us = elapsed_us(codegen_start);
    result.lower_us = lower_sum.load();
}

}  // namespace

bool deserialize_kir_module(std::string_view text, kir::TypePool& types, ir::IrModule& module,
                            std::string& error, KirSourceLocationTable* locations, KirModuleContracts* contracts) {
    KirModuleSource source;
    if (!deserialize_kir_module_impl(text, types, module, error, nullptr, &source)) return false;
    if (locations) *locations = std::move(source.locations);
    if (contracts) *contracts = std::move(source.contracts);
    return true;
}

extern "C" const char* keel_backend_installed_root(void) {
    static const auto root = [] {
        namespace fs = std::filesystem;
        const auto directory = codegen::LlvmBackend::executable_directory();
        if (!directory.empty()) {
            const auto installed = fs::path(directory).parent_path();
            std::error_code error;
            if (fs::is_directory(installed / "std", error)) return installed.generic_string();
        }
        return std::string{};
    }();
    return root.c_str();
}

extern "C" const char* keel_backend_source_root(void) {
    const auto* installed = keel_backend_installed_root();
    if (*installed) return installed;
    static const auto source = std::filesystem::path(__FILE__).parent_path().parent_path().parent_path().generic_string();
    return source.c_str();
}

extern "C" const char* keel_backend_layout_target(const char* triple) {
    thread_local std::string result;
    const auto* target = layout_target(triple);
    if (!target) return "";
    const auto layout = target->createDataLayout();
    result = target->getTargetTriple().str() + " " + std::to_string(layout.getPointerSize()) +
        (layout.isLittleEndian() ? " little" : " big");
    return result.c_str();
}

extern "C" int64_t keel_backend_is_host_target(const char* triple) {
    const auto requested = normalized_target(triple);
    const auto host = normalized_target({});
    const auto requested_os = requested.getOS();
    const auto host_os = host.getOS();
    const auto same_os = requested_os == host_os ||
        (host.isOSDarwin() &&
         (requested_os == llvm::Triple::Darwin || requested_os == llvm::Triple::MacOSX) &&
         (host_os == llvm::Triple::Darwin || host_os == llvm::Triple::MacOSX));
    const auto requested_environment = requested.getEnvironment();
    const auto environment_matches = requested_environment == llvm::Triple::UnknownEnvironment ||
        requested_environment == host.getEnvironment();
    const auto requested_object_format = requested.getObjectFormat();
    const auto object_format_matches = requested_object_format == llvm::Triple::UnknownObjectFormat ||
        requested_object_format == host.getObjectFormat();
    return requested.getArch() == host.getArch() && same_os && environment_matches &&
        object_format_matches;
}

extern "C" const char* keel_backend_bridge_runtime_dir() {
    static const auto directory = std::filesystem::path(
        native_runtime_archive(KEEL_RT_LIB_PATH, "libkeel_rt.a")).parent_path().string();
    return directory.c_str();
}

extern "C" const char* keel_backend_bridge_data_layout() {
    const auto* target = layout_target("");
    static const auto layout = target ? target->createDataLayout().getStringRepresentation() : std::string{};
    return layout.c_str();
}

extern "C" const char* keel_backend_bridge_sdk() {
#ifdef KEEL_MACOS_SDK_PATH
    return KEEL_MACOS_SDK_PATH;
#else
    return "";
#endif
}

extern "C" int64_t keel_backend_bridge_debug_crt() {
#if defined(KEEL_WIN_CRT_DEBUG) && KEEL_WIN_CRT_DEBUG
    return 1;
#else
    return 0;
#endif
}

int64_t compile_bridge_object(const char* kir_text, const char* object, int64_t opt_level,
                              bool verify_llvm, bool release, bool line_tables) {
    kir::TypePool types;
    ir::IrModule module;
    KirModuleSource source;
    std::string error;
    if (!kir_text || !object || !build::valid_opt_level(opt_level)) return 1;
    if (!deserialize_kir_module_impl(kir_text, types, module, error, nullptr, &source)) {
        std::cerr << "kir deserialize error: " << error << '\n';
        return 1;
    }
    const CodegenOptions options{
        .release_opt = release,
        .opt_level = static_cast<int>(opt_level),
        .verify_llvm = verify_llvm,
        .contracts = &source.contracts,
        .release_symbols = line_tables ? CodegenOptions::ReleaseSymbols::LineTables
                                      : CodegenOptions::ReleaseSymbols::None,
        .linkage = LinkageMode::Static,
        .bridge_entry = true,
    };
    if (LlvmBackend().compile_object(module, object, error, options, &source.locations)) return 0;
    std::cerr << "error[E0300]: " << error << '\n';
    return 1;
}

extern "C" int64_t keel_backend_layout_open(const char* declarations, const char* triple) {
    const auto* target = layout_target(triple);
    if (!target) return 0;
    try {
        return reinterpret_cast<intptr_t>(new KirLayoutQuery(declarations, *target));
    } catch (const KirError&) {
        return 0;
    }
}

extern "C" const char* keel_backend_layout_get(int64_t handle, const char* type) {
    if (!handle) return "";
    thread_local std::string result;
    try {
        auto& query = *reinterpret_cast<KirLayoutQuery*>(static_cast<intptr_t>(handle));
        result = query.lowerer.type_layout(query.parser.layout_type(type));
        return result.c_str();
    } catch (const KirError&) {
        return "";
    }
}

extern "C" void keel_backend_layout_close(int64_t handle) {
    delete reinterpret_cast<KirLayoutQuery*>(static_cast<intptr_t>(handle));
}

extern "C" int64_t keel_backend_compile_kir(const char* kir_text,
                                            const char* out_exe_path,
                                            const char* keep_obj_path,
                                            int64_t release_opt,
                                            int64_t link_self_backend) {
    return keel_backend_link_kir(kir_text, out_exe_path, keep_obj_path,
                                release_opt ? 3 : 0, link_self_backend, "");
}

namespace {

int64_t round_us(double value) {
    return static_cast<int64_t>(value + 0.5);
}

}  // namespace

extern "C" const char* keel_backend_last_timings_json(void) {
    const auto& timings = *keel_host_last_link_timings();
    thread_local std::string json;
    json = "{\"kir_deserialize_us\":" + std::to_string(timings.kir_deserialize_us) +
           ",\"kir_deserialize_ms\":" + std::to_string(timings.kir_deserialize_us / 1000.0) +
           ",\"kir_materialization_skipped\":" + (timings.kir_materialization_skipped ? "true" : "false") +
           ",\"llvm_lower_us\":" + std::to_string(timings.llvm_lower_us) +
           ",\"llvm_codegen_us\":" + std::to_string(timings.llvm_codegen_us) +
           ",\"lld_link_us\":" + std::to_string(timings.lld_link_us) +
           ",\"cgu_total\":" + std::to_string(timings.cgu_total) +
           ",\"cgu_hits\":" + std::to_string(timings.cgu_hits) +
           ",\"cgu_misses\":" + std::to_string(timings.cgu_misses) + "}";
    return json.c_str();
}

struct WasmLinkVisitor {
    int64_t fields;
    int64_t context;
    int64_t (*link)(int64_t, int64_t);

    bool run(const std::vector<std::string>& objects, const std::string& output, std::string& error) const {
        const auto first = keel_svec_push(fields, output.c_str());
        if (first < 0) {
            error = "cannot transfer Wasm linker inputs";
            return false;
        }
        for (const auto& object : objects) {
            if (keel_svec_push(fields, object.c_str()) >= 0) continue;
            error = "cannot transfer Wasm linker inputs";
            return false;
        }
        if (link(context, first) == 0) return true;
        error = keel_svec_get(fields, first + 1 + static_cast<int64_t>(objects.size()));
        if (error.empty()) error = "Wasm linker failed";
        return false;
    }
};

static int64_t link_kir_impl(const char* kir_text, const char* out_exe_path,
                             const char* keep_obj_path, int64_t opt_level,
                             int64_t link_self_backend, const char* link_libraries,
                             int64_t verify_llvm, int64_t retain_debug_obj,
                             bool shared_library, std::string_view target_triple = {},
                             bool wasm_debug = false,
                             CodegenOptions::ReleaseSymbols release_symbols = CodegenOptions::ReleaseSymbols::None,
                             bool archive = false, const CodegenOptions* native_options = nullptr,
                             const WasmLinkVisitor* wasm_link = nullptr) {
    auto& timings = *keel_host_last_link_timings();
    timings = {};
    struct ReportCacheIo {
        keel_link_timings_t& timings;
        ~ReportCacheIo() {
            const auto& stats = build::cache_io_stats();
            timings.cache_stat_count = static_cast<int64_t>(stats.stat_count);
            timings.cache_sequential_bytes = static_cast<int64_t>(stats.sequential_bytes);
        }
    } report_cache_io{timings};
    const bool require_materialization = keel_host_take_kir_materialization_request() != 0;
    if (!kir_text || !out_exe_path || !build::valid_opt_level(opt_level)) return 1;
    const std::string_view kir(kir_text);
    std::string err;

    auto extra_libs = link_self_backend ? LlvmBackend::bootstrap_link_libraries()
                                        : std::vector<std::string>{};
    if (link_self_backend && extra_libs.empty()) {
        fprintf(stderr, "error: --self-link requires keel_backend_libs.rsp from a source build\n");
        return 4;
    }
    if (link_libraries) {
        std::istringstream input(link_libraries);
        for (std::string library; std::getline(input, library);) {
            if (!library.empty()) extra_libs.push_back(std::move(library));
        }
    }

    const bool keep_object = keep_obj_path && *keep_obj_path;
    CodegenOptions opts = native_options ? *native_options : CodegenOptions{};
    opts.opt_level = static_cast<int>(opt_level);
    if (link_self_backend) opts.linkage = LinkageMode::Static;
    opts.verify_llvm = verify_llvm != 0;
    opts.shared_library = shared_library;
    opts.target_triple = target_triple;
    opts.wasm_debug = wasm_debug;
    opts.release_symbols = release_symbols;
    const bool wasm = normalized_target(target_triple).isWasm();
    if (wasm && !shared_library && !wasm_link) append_wasm_runtime_libraries(target_triple, extra_libs);
    const auto zones = build::current_cache_zones();
#if defined(__APPLE__) || defined(__linux__)
    const auto libraries = zones.hot_exec / "lib";
    std::error_code lib_error;
    if (!wasm && !archive && std::filesystem::is_directory(libraries, lib_error)) {
#ifdef __APPLE__
        extra_libs.push_back("-Wl,-rpath," + libraries.string());
#else
        extra_libs.push_back("--rpath=" + libraries.string());
#endif
    }
#endif
    const auto link = [&](const std::vector<std::string>& objects) {
        namespace fs = std::filesystem;
        const int64_t start = monotonic_now_ns();
        struct Scratch {
            fs::path path;
            ~Scratch() {
                std::error_code ignored;
                if (!path.empty()) fs::remove_all(path, ignored);
            }
        } scratch;
        try {
            const auto output = fs::absolute(out_exe_path).lexically_normal();
            const auto relative = output.lexically_relative(zones.scratch);
            const bool transient = !relative.empty() && *relative.begin() != "..";
            if (!transient) scratch.path = build::create_cache_scratch_directory(zones.scratch, "link-");
            const auto staged = transient ? output : scratch.path / output.filename();
            const auto name = staged.string();
            auto members = archive ? objects : std::vector<std::string>{};
            if (archive) members.insert(members.end(), extra_libs.begin(), extra_libs.end());
            const bool ok = archive ? LlvmBackend::archive_objects(members, name, err)
                : wasm_link ? wasm_link->run(objects, name, err)
                : wasm ? LlvmBackend::link_wasm(objects, name, err, opts, extra_libs)
                : shared_library ? LlvmBackend::link_shared_library(objects, name, err, extra_libs, opts)
                : LlvmBackend::link_executable(objects, name, err, extra_libs, opts);
            timings.lld_link_us = round_us(elapsed_us(start));
            if (!ok) return false;
            if (!transient) {
                auto& bytes = build::cache_io_stats().sequential_bytes;
                bytes += build::deliver_cache_file(staged, output);
                // Keep link-generated sidecars beside the delivered artifact.
                for (const auto& item : fs::directory_iterator(scratch.path)) {
                    if (item.path() == staged) continue;
                    const auto destination = output.parent_path() / item.path().filename();
                    if (item.is_regular_file()) bytes += build::deliver_cache_file(item.path(), destination);
                    else if (item.is_directory())
                        fs::copy(item.path(), destination, fs::copy_options::recursive |
                                 fs::copy_options::overwrite_existing);
                }
            }
            return true;
        } catch (const std::exception& failure) {
            err = failure.what();
            return false;
        }
    };
    int requested_cgu = 0;
    bool cgu_explicitly_disabled = false;
    if (const char* value = std::getenv("KEEL_CGU_COUNT")) {
        int parsed = 0;
        const std::string_view text(value);
        const auto result = std::from_chars(text.data(), text.data() + text.size(), parsed);
        if (result.ec == std::errc{} && result.ptr == text.data() + text.size()) {
            requested_cgu = parsed;
            cgu_explicitly_disabled = parsed <= 1;
        }
    }
    opts.cgu_count = requested_cgu;
    if (const char* value = std::getenv("KEEL_CGU_CACHE")) {
        const std::string_view mode(value);
        opts.enable_cgu_cache = mode != "0" && mode != "false" && mode != "off";
    }
    // Legacy spawn discovery still needs its unannotated call graph. KIR
    // suspension contracts can lower across shards at O0.
    const bool stackless_enabled =
        coro_mode_enables_stackless(opts.coro_mode, opts.opt_level, opts.release_opt);
    const bool shardable = opt_level == 0 && !keep_object && !stackless_enabled &&
        (!shared_library || requested_cgu >= 2) && !cgu_explicitly_disabled;
    const CguObjectCache cache(opts, shardable);
    std::string fingerprint = cache.enabled() ? kir_codegen_fingerprint(opts) : std::string{};
    const bool partition_dependencies = opts.native_dependencies && !LlvmBackend::shared_runtime_library().empty();

    std::filesystem::path manifest;
    if (cache.enabled() && !require_materialization && !partition_dependencies) {
        // The raw KIR includes source locations and the entry point. Libraries
        // and other linker inputs are resolved afresh by the caller above.
        const auto key = kir_cache_digest("keel-kir-module-v1\n" + fingerprint + "\n" +
            std::to_string(opts.cgu_count) + "\n" + std::to_string(retain_debug_obj != 0) + "\n" +
            kir_cache_digest(kir));
        manifest = cache.layout().kir_manifest_path(key);
        const auto keys = build::read_cgu_cache_index(manifest);
        const auto max_count = static_cast<size_t>(requested_cgu >= 2 ? requested_cgu : 16);
        if (keys.size() >= 2 && keys.size() <= max_count) {
            std::vector<std::string> objects;
            objects.reserve(keys.size());
            for (const auto& cgu_key : keys) {
                const auto object = cache.lookup(cgu_key);
                if (!object) break;
                objects.push_back(object->string());
            }
            if (objects.size() == keys.size() && link(objects)) {
                timings.cgu_total = static_cast<int64_t>(objects.size());
                timings.cgu_hits = timings.cgu_total;
                timings.kir_materialization_skipped = true;
                return 0;
            }
        }
    }

    const int64_t deserialize_start = monotonic_now_ns();
    kir::TypePool tp;
    ir::IrModule mod;
    KirModuleSource source;
    std::optional<KirDeserializer> pending;
    try {
        pending.emplace(kir, tp, mod, &source);
        pending->parse_declarations();
        if (!cache.enabled() || require_materialization || partition_dependencies || !pending->can_defer_bodies()) {
            pending->parse_bodies();
            pending.reset();
        }
    } catch (const KirError& error) {
        fprintf(stderr, "kir deserialize error: %s\n", error.message.c_str());
        return 2;
    }
    timings.kir_deserialize_us = round_us(elapsed_us(deserialize_start));
    opts.contracts = &source.contracts;

    NativeDependencyPartition partition;
    if (partition_dependencies) {
        if (!prepare_native_dependencies(mod, source, opts, partition, extra_libs, err)) {
            fprintf(stderr, "kir native dependency link error: %s\n", err.c_str());
            return 4;
        }
        if (cache.enabled()) fingerprint = kir_codegen_fingerprint(opts);
    }

    int shard_count = 0;
    if (shardable) {
        const auto defined_functions = static_cast<int>(std::ranges::count_if(
            mod.functions, [](const auto& fn) { return !fn.is_extern; }));
        if (requested_cgu >= 2) shard_count = requested_cgu;
        else if (defined_functions >= 16) shard_count = std::clamp(defined_functions / 8, 2, 16);
        shard_count = std::min(shard_count, defined_functions);
        if (shard_count < 2) shard_count = 0;
    }

    if (shard_count >= 2) {
        CguBuildResult cgu;
        try {
            build_sharded_objects(mod, source, opts, shard_count, cache, fingerprint,
                                  pending ? &*pending : nullptr, cgu);
        } catch (const KirError& error) {
            fprintf(stderr, "kir deserialize error: %s\n", error.message.c_str());
            return 2;
        }
        pending.reset();
        if (!cgu.error.empty()) {
            for (const auto& path : cgu.scratch) {
                std::error_code ec;
                std::filesystem::remove(path, ec);
            }
            fprintf(stderr, "kir CGU codegen error: %s\n", cgu.error.c_str());
            return 3;
        }
        timings.kir_deserialize_us += round_us(cgu.body_deserialize_us);
        timings.llvm_lower_us = round_us(cgu.lower_us);
        timings.llvm_codegen_us = round_us(cgu.codegen_us);
        timings.cgu_total = cgu.total;
        timings.cgu_hits = cgu.hits;
        timings.cgu_misses = cgu.misses;

        std::vector<std::string> objects;
        objects.reserve(cgu.objects.size());
        for (const auto& path : cgu.objects) objects.push_back(path.string());
        const bool ok = link(objects);
        for (const auto& path : cgu.scratch) {
            // Mach-O debug maps (and ELF split-DWARF sidecars) reference these
            // objects after the link; a Debug build must keep them resolvable.
            if (opt_level == 0) continue;
            std::error_code ec;
            std::filesystem::remove(path, ec);
        }
        if (!ok) {
            fprintf(stderr, "kir %s error: %s\n", shared_library ? "link_shared_library" : "link_executable",
                    err.c_str());
            return 4;
        }
        if (!manifest.empty()) build::write_cgu_cache_index(manifest, cgu.keys);
        return 0;
    }

    if (pending) {
        const auto started = monotonic_now_ns();
        try {
            pending->parse_bodies();
        } catch (const KirError& error) {
            fprintf(stderr, "kir deserialize error: %s\n", error.message.c_str());
            return 2;
        }
        pending.reset();
        timings.kir_deserialize_us += round_us(elapsed_us(started));
    }

    std::string obj_path;
    bool retain_object = keep_object;
    if (keep_object) {
        obj_path = keep_obj_path;
    } else if (retain_debug_obj != 0 && opt_level == 0) {
        // Debug symbols in Mach-O objects record the absolute N_OSO path.
        // Persisting the object keeps LLDB source mapping valid after link.
        const auto artifact = build::blake3_hex(
            std::filesystem::absolute(out_exe_path).generic_string());
        const auto directory = zones.local_cache / "obj" / artifact.substr(0, 16);
        std::error_code error;
        std::filesystem::create_directories(directory, error);
        if (error) return 3;
        obj_path = (directory / (std::filesystem::path(out_exe_path).filename().string() + ".o")).string();
        retain_object = true;
    } else {
        const auto temp = cache.make_temp_path(zones.scratch / "keel-kir.o", err);
        if (temp.empty()) {
            fprintf(stderr, "error creating scratch object: %s\n", err.c_str());
            return 3;
        }
        obj_path = temp.string();
    }
    const auto remove_scratch = [&] {
        if (!retain_object) {
            std::error_code ec;
            std::filesystem::remove(obj_path, ec);
        }
    };
    LlvmBackend backend;
    if (!backend.compile_object(mod, obj_path, err, opts, &source.locations)) {
        fprintf(stderr, "kir compile_object error: %s\n", err.c_str());
        remove_scratch();
        return 3;
    }
    timings.llvm_lower_us = round_us(backend.last_timings().llvm_lower_us);
    timings.llvm_codegen_us = round_us(backend.last_timings().llvm_codegen_us);

    const bool ok = link({obj_path});
    remove_scratch();
    if (!ok) {
        fprintf(stderr, "kir %s error: %s\n", shared_library ? "link_shared_library" : "link_executable",
                err.c_str());
        return 4;
    }
    return 0;
}

int64_t link_native_kir(const char* kir, const char* output, const char* object, bool self_link,
                        const char* libraries, bool retain_debug_object, const CodegenOptions& options) {
    return link_kir_impl(kir, output, object, options.opt_level, self_link, libraries, options.verify_llvm,
                         retain_debug_object, options.shared_library, {}, false, options.release_symbols,
                         false, &options);
}

int64_t link_wasm_kir(const char* kir, const char* output, const char* object, int64_t opt,
                      const char* target, bool debug, int64_t fields, int64_t context,
                      int64_t (*link)(int64_t, int64_t)) {
    if (!target || !normalized_target(target).isWasm() || !link) return 1;
    const WasmLinkVisitor visitor{fields, context, link};
    return link_kir_impl(kir, output, object, opt, 0, nullptr, 1, 0, false, target, debug,
                         CodegenOptions::ReleaseSymbols::None, false, nullptr, &visitor);
}

extern "C" int64_t keel_backend_visit_wasm_link(const char* kir, const char* output, const char* object,
    int64_t opt, const char* target, int64_t debug, int64_t fields, int64_t context,
    int64_t (*visit)(int64_t, int64_t)) {
    return link_wasm_kir(kir, output, object, opt, target, debug != 0, fields, context, visit);
}

extern "C" int64_t keel_backend_compile_bridge_object(const char* kir, const char* output, int64_t opt,
    int64_t verify, int64_t release, int64_t line_tables) {
    return compile_bridge_object(kir, output, opt, verify != 0, release != 0, line_tables != 0);
}

extern "C" int64_t keel_backend_link_native(const char* kir, const char* output, const char* object, int64_t opt,
    int64_t self_link, const char* libraries, int64_t verify, int64_t retain, int64_t shared, int64_t line_tables,
    int64_t release, const char* linkage, const char* linker, const char* cache, const char* root, const char* entry,
    int64_t sources, int64_t paths) {
    const auto mode = build::parse_linkage_mode(linkage);
    const auto selected = build::parse_native_linker(linker);
    if (!mode || !selected || !build::valid_opt_level(opt)) return 2;
    CodegenOptions options{
        .release_opt = release != 0, .opt_level = static_cast<int>(opt), .verify_llvm = verify != 0,
        .shared_library = shared != 0,
        .release_symbols = line_tables && (opt == 2 || opt == 3)
            ? CodegenOptions::ReleaseSymbols::LineTables : CodegenOptions::ReleaseSymbols::None,
        .linkage = *mode, .use_mold = *selected == build::NativeLinker::Mold};
    NativeDependencyLink dependencies;
    try {
        if (sources && !shared && !self_link && LlvmBackend::wants_dynamic_runtime(options)) {
            const auto directory = std::filesystem::weakly_canonical(entry).parent_path();
            dependencies.cache_root = std::filesystem::absolute(*cache ? std::filesystem::path(cache)
                                                                        : build::current_cache_zones().hot_exec);
            for (int64_t i = 0; i + 2 < keel_svec_len(sources); i += 3) {
                const auto display = std::filesystem::path(keel_svec_get(sources, i)).lexically_relative(directory);
                dependencies.sources.emplace(display.generic_string(),
                    NativeDependencySource{keel_svec_get(sources, i + 1), keel_svec_get(sources, i + 2)});
            }
            if (!dependencies.sources.empty()) {
                for (int64_t i = 0; i < keel_svec_len(paths); ++i) {
                    const auto path = std::filesystem::path(keel_svec_get(paths, i));
                    const auto relative = path.lexically_relative(root);
                    if (relative.empty() || *relative.begin() == "..") continue;
                    auto display = path.lexically_relative(directory).generic_string();
                    if (!dependencies.sources.contains(display)) dependencies.workspace_sources.insert(std::move(display));
                }
                options.native_dependencies = &dependencies;
            }
        }
        return link_native_kir(kir, output, object, self_link != 0, libraries, retain != 0, options);
    } catch (const std::exception& error) {
        fprintf(stderr, "error: %s\n", error.what());
        return 1;
    }
}

extern "C" int64_t keel_backend_archive_kir(const char* kir_text, const char* output, const char* keep_object,
                                            int64_t opt_level, const char* native_objects, int64_t verify_llvm) {
    return link_kir_impl(kir_text, output, keep_object, opt_level, 0, native_objects, verify_llvm, 0, false, {},
                         false, CodegenOptions::ReleaseSymbols::None, true);
}

extern "C" int64_t keel_backend_link_kir_ex(const char* kir_text, const char* out_exe_path,
                                           const char* keep_obj_path, int64_t opt_level,
                                           int64_t link_self_backend, const char* link_libraries,
                                           int64_t verify_llvm, int64_t retain_debug_obj) {
    return link_kir_impl(kir_text, out_exe_path, keep_obj_path, opt_level, link_self_backend,
                         link_libraries, verify_llvm, retain_debug_obj, false);
}

extern "C" int64_t keel_backend_link_kir_with_symbols(
    const char* kir_text, const char* out_exe_path, const char* keep_obj_path, int64_t opt_level,
    int64_t link_self_backend, const char* link_libraries, int64_t verify_llvm,
    int64_t retain_debug_obj, int64_t release_symbols) {
    using ReleaseSymbols = CodegenOptions::ReleaseSymbols;
    if (release_symbols == KEEL_RELEASE_SYMBOLS_NONE)
        return keel_backend_link_kir_ex(kir_text, out_exe_path, keep_obj_path, opt_level,
                                       link_self_backend, link_libraries, verify_llvm, retain_debug_obj);
    if (release_symbols != KEEL_RELEASE_SYMBOLS_LINE_TABLES || (opt_level != 2 && opt_level != 3)) {
        fprintf(stderr, "error: release line tables require optimization level 2 or 3\n");
        return 1;
    }
    return link_kir_impl(kir_text, out_exe_path, keep_obj_path, opt_level, link_self_backend,
                         link_libraries, verify_llvm, retain_debug_obj, false, {}, false,
                         ReleaseSymbols::LineTables);
}

extern "C" int64_t keel_backend_link_wasm_kir(const char* kir_text, const char* out_wasm_path,
                                              const char* keep_obj_path, int64_t opt_level,
                                              const char* target_triple, int64_t wasm_chunk_mode,
                                              const char* link_libraries) {
    return keel_backend_link_wasm_kir_ex(kir_text, out_wasm_path, keep_obj_path, opt_level,
                                         target_triple, wasm_chunk_mode, link_libraries, 0);
}

extern "C" int64_t keel_backend_link_wasm_kir_ex(const char* kir_text, const char* out_wasm_path,
                                                 const char* keep_obj_path, int64_t opt_level,
                                                 const char* target_triple, int64_t wasm_chunk_mode,
                                                 const char* link_libraries, int64_t wasm_debug) {
    if (!target_triple || !normalized_target(target_triple).isWasm() ||
        (wasm_chunk_mode != 0 && wasm_chunk_mode != 1)) return 1;
    return link_kir_impl(kir_text, out_wasm_path, keep_obj_path, opt_level, 0,
                         link_libraries, 1, 0, wasm_chunk_mode == 1, target_triple, wasm_debug != 0);
}

extern "C" int64_t keel_backend_link_shared_kir_ex(const char* kir_text, const char* out_lib_path,
                                                  const char* keep_obj_path, int64_t opt_level,
                                                  int64_t link_self_backend, const char* link_libraries,
                                                  int64_t verify_llvm, int64_t retain_debug_obj) {
    return link_kir_impl(kir_text, out_lib_path, keep_obj_path, opt_level, link_self_backend,
                         link_libraries, verify_llvm, retain_debug_obj, true);
}

extern "C" int64_t keel_backend_link_kir(const char* kir_text, const char* out_exe_path,
                                        const char* keep_obj_path, int64_t opt_level,
                                        int64_t link_self_backend, const char* link_libraries) {
    return keel_backend_link_kir_ex(kir_text, out_exe_path, keep_obj_path, opt_level,
                                    link_self_backend, link_libraries, 0, 0);
}

extern "C" int64_t keel_backend_inspect_kir(const char* kir_text, int64_t opt_level, int64_t emit_llvm,
                                            const char* graph_format, const char* header_path, int64_t dump_ir) {
    return keel_backend_inspect_kir_ex(kir_text, opt_level, emit_llvm, graph_format, header_path, dump_ir, nullptr);
}

extern "C" int64_t keel_backend_inspect_kir_ex(const char* kir_text, int64_t opt_level, int64_t emit_llvm,
                                               const char* graph_format, const char* header_path, int64_t dump_ir,
                                               const char* target_triple) {
    return keel_backend_inspect_kir_target(kir_text, opt_level, emit_llvm, graph_format, header_path, dump_ir,
                                           target_triple, 0);
}

extern "C" int64_t keel_backend_inspect_kir_target(const char* kir_text, int64_t opt_level, int64_t emit_llvm,
                                                   const char* graph_format, const char* header_path, int64_t dump_ir,
                                                   const char* target_triple, int64_t wasm_debug) {
    kir::TypePool types;
    std::optional<kir::TypePool> c_types;
    if (header_path && *header_path) c_types.emplace();
    ir::IrModule module;
    KirModuleSource source;
    std::string error;
    if (!kir_text || !deserialize_kir_module_impl(kir_text, types, module, error,
                                                   c_types ? &*c_types : nullptr, &source)) {
        std::cerr << "kir deserialize error: " << error << '\n';
        return 2;
    }
    if (dump_ir) ir::dump_ir(module, std::cout);
    if (graph_format && *graph_format) {
        DiagEngine diagnostics;
        auto result = ir::TirAnalyzer(diagnostics).analyze(module);
        const std::string_view format(graph_format);
        if (format == "json") std::cout << result.mgr_graph.to_json();
        else if (format == "dot") std::cout << result.mgr_graph.to_dot();
        else std::cout << result.mgr_graph.to_mermaid();
        if (diagnostics.has_errors()) {
            diagnostics.emit_human(SourceFile("<kir>", ""), std::cerr);
            return 1;
        }
    }
    if (emit_llvm) {
        std::string llvm_ir;
        const CodegenOptions options{.opt_level = static_cast<int>(opt_level),
                                     .target_triple = target_triple ? target_triple : "",
                                     .wasm_debug = wasm_debug != 0,
                                     .contracts = &source.contracts};
        if (!LlvmBackend().emit_llvm_ir(module, llvm_ir, error, options, &source.locations)) {
            std::cerr << "error[E0300]: " << error << '\n';
            return 1;
        }
        std::cout << llvm_ir;
    }
    if (c_types) {
        try {
            driver::write_interop_output(header_path, driver::CHeader(*c_types).emit(module));
        } catch (const std::exception& exception) {
            std::cerr << "error: " << exception.what() << '\n';
            return 1;
        }
    }
    return 0;
}

extern "C" int64_t keel_backend_run(const char* executable, const char* const* args, int64_t argc) {
    std::vector<llvm::StringRef> arguments{executable};
    for (int64_t i = 0; i < argc; ++i) arguments.emplace_back(args[i]);
    std::string error;
    const auto code = execute_native_program(executable, arguments, error);
    if (code < 0 && !error.empty()) std::cerr << "error: " << error << '\n';
    return code < 0 ? 1 : code;
}

}  // namespace keel::codegen
