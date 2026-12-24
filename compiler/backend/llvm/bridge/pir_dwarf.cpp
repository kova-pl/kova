#include "pir_lower_internal.h"

#include <llvm/BinaryFormat/Dwarf.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/Metadata.h>

#include <iomanip>
#include <sstream>

namespace kova::pir {

namespace {

uint64_t fnv1a_hash(std::string_view s, uint64_t seed = 0xcbf29ce484222325ull) noexcept {
    uint64_t h = seed;
    for (unsigned char c : s) {
        h ^= static_cast<uint64_t>(c);
        h *= 0x00000100000001b3ull;
    }
    return h;
}

std::string abi_fingerprint(const PirLowerConfig& config) {
    uint64_t h1 = fnv1a_hash("stage1-llvm-v1\n");
    h1 = fnv1a_hash(config.triple, h1);
    h1 = fnv1a_hash("\n", h1);
    h1 = fnv1a_hash(config.data_layout, h1);
    uint64_t h2 = fnv1a_hash(config.data_layout, 0x84222325cbf29ce4ull);
    h2 = fnv1a_hash(config.triple, h2);
    std::ostringstream oss;
    oss << std::hex << std::setfill('0') << std::setw(16) << h1 << std::setw(16) << h2;
    return oss.str();
}

llvm::StringRef strip_project_prefix(std::string_view path) noexcept {
    constexpr std::string_view prefix = "@project/";
    if (path.size() >= prefix.size() && path.substr(0, prefix.size()) == prefix) {
        path.remove_prefix(prefix.size());
    }
    if (path.empty()) return "module.kova";
    return llvm::StringRef(path.data(), path.size());
}

} // namespace

PirDwarfBuilder::PirDwarfBuilder(const cbpir::CbpirView& view, const PirLowerConfig& config,
                                 llvm::Module& mod)
    : view_(view), config_(config), mod_(mod) {
    // Emit keel.abi.fingerprint module flag (matches llvm_lower_emit.kova:328-336).
    const std::string fp = abi_fingerprint(config_);
    mod_.addModuleFlag(llvm::Module::Error, "keel.abi.fingerprint",
                       llvm::MDString::get(mod_.getContext(), fp));

    const bool want_debug = config_.line_tables() || !config_.split_dwarf_name.empty();
    if (!want_debug) return;

    mod_.addModuleFlag(llvm::Module::Warning, "Dwarf Version", 5);
    mod_.addModuleFlag(llvm::Module::Warning, "Debug Info Version", llvm::DEBUG_METADATA_VERSION);
    if (!config_.split_dwarf_name.empty()) {
        mod_.addModuleFlag(llvm::Module::Error, "Split DWARF", 1);
    }

    di_builder_ = std::make_unique<llvm::DIBuilder>(mod_);
    files_.assign(view_.file_count, nullptr);

    llvm::DIFile* primary_file = nullptr;
    if (view_.file_count > 0u) {
        primary_file = get_file(0u);
    } else {
        primary_file = di_builder_->createFile("module.kova", ".");
    }

    const bool is_split = !config_.split_dwarf_name.empty();
    const auto emission = is_split ? llvm::DICompileUnit::FullDebug
                                   : llvm::DICompileUnit::LineTablesOnly;
    cu_ = di_builder_->createCompileUnit(
        llvm::DISourceLanguageName(llvm::dwarf::DW_LANG_C11),
        primary_file,
        "kova (LLVM 23)",
        config_.optimized,
        /*Flags=*/"",
        /*RV=*/0,
        config_.split_dwarf_name,
        emission);
    empty_fn_ty_ = di_builder_->createSubroutineType(di_builder_->getOrCreateTypeArray({}));
}

llvm::DIFile* PirDwarfBuilder::get_file(uint32_t file_id) {
    if (!di_builder_) return nullptr;
    if (file_id < files_.size()) {
        if (files_[file_id]) return files_[file_id];
        std::string_view raw = view_.sym_str(view_.files[file_id].path_sym);
        files_[file_id] = di_builder_->createFile(strip_project_prefix(raw), ".");
        return files_[file_id];
    }
    if (!files_.empty() && files_[0]) return files_[0];
    return cu_ ? cu_->getFile() : di_builder_->createFile("module.kova", ".");
}

llvm::DISubprogram* PirDwarfBuilder::create_subprogram(llvm::Function* fn, std::string_view name,
                                                       std::string_view linkage_name,
                                                       uint32_t file_id, uint32_t line,
                                                       bool artificial) {
    if (!di_builder_ || !fn) return nullptr;
    llvm::DIFile* file = get_file(file_id);
    if (!file) return nullptr;
    const unsigned safe_line = line > 0u ? line : 1u;
    llvm::DINode::DIFlags di_flags = artificial ? llvm::DINode::FlagArtificial
                                                : llvm::DINode::FlagZero;
    llvm::DISubprogram::DISPFlags sp_flags = llvm::DISubprogram::SPFlagDefinition;
    if (config_.optimized) {
        sp_flags |= llvm::DISubprogram::SPFlagOptimized;
    }
    auto* sp = di_builder_->createFunction(
        file,
        llvm::StringRef(name.data(), name.size()),
        llvm::StringRef(linkage_name.data(), linkage_name.size()),
        file,
        safe_line,
        empty_fn_ty_,
        safe_line,
        di_flags,
        sp_flags);
    fn->setSubprogram(sp);
    return sp;
}

void PirDwarfBuilder::set_location(llvm::IRBuilder<>& builder, llvm::DISubprogram* sp,
                                   uint32_t fn_file_id, uint32_t line, uint32_t col,
                                   uint32_t file_id) {
    if (!di_builder_ || !sp) return;
    const unsigned safe_line = line > 0u ? line : sp->getLine();
    const unsigned safe_col = col > 0u ? col : 1u;
    llvm::DIScope* scope = sp;
    if (file_id != fn_file_id) {
        llvm::DIFile* file = get_file(file_id);
        if (file && file != sp->getFile()) {
            const uint64_t key = (reinterpret_cast<uintptr_t>(sp) ^ (uint64_t{file_id} << 48));
            auto it = block_files_.find(key);
            if (it != block_files_.end()) {
                scope = it->second;
            } else {
                auto* lbf = di_builder_->createLexicalBlockFile(sp, file);
                block_files_[key] = lbf;
                scope = lbf;
            }
        }
    }
    builder.SetCurrentDebugLocation(llvm::DILocation::get(mod_.getContext(), safe_line, safe_col, scope));
}

void PirDwarfBuilder::set_span_location(llvm::IRBuilder<>& builder, llvm::DISubprogram* sp,
                                        uint32_t fn_file_id, const cbpir::CbpirPod& pod,
                                        uint32_t span_id) {
    if (!di_builder_ || !sp) return;
    // Generated instructions can have no source span. Keep the enclosing
    // instruction's location so LLVM still receives !dbg on emitted calls.
    if (span_id == cbpir::CBPIR_NONE) return;
    uint32_t abs_span = span_id;
    if (span_id < pod.spans_len && static_cast<size_t>(pod.spans_start) + span_id < view_.span_scope_count) {
        abs_span = pod.spans_start + span_id;
    } else if (pod.spans_len > 0u || abs_span >= view_.span_scope_count) {
        builder.SetCurrentDebugLocation(llvm::DebugLoc());
        return;
    }
    const cbpir::CbpirSpan spn = view_.span_at(abs_span);
    set_location(builder, sp, fn_file_id, spn.line, spn.col, spn.file_id);
}

void PirDwarfBuilder::finalize() {
    if (di_builder_) {
        di_builder_->finalize();
    }
}

} // namespace kova::pir
