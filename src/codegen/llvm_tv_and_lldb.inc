#ifndef KEEL_LLVM_TV_AND_LLDB_INC_INCLUDED
#define KEEL_LLVM_TV_AND_LLDB_INC_INCLUDED

#include "keel/codegen/llvm_tv_and_lldb.hpp"

#include <cstdint>
#include <cstring>
#include <fstream>
#include <sstream>

#include <llvm/ADT/SmallVector.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/Support/LEB128.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/TargetParser/Triple.h>
#include <llvm/Transforms/Utils/ModuleUtils.h>

namespace keel::codegen::tv_lldb {

inline std::string capture_single_function_ir(const llvm::Function& fn) {
    std::string text;
    llvm::raw_string_ostream os(text);
    if (const llvm::Module* mod = fn.getParent()) {
        if (!mod->getDataLayoutStr().empty()) {
            os << "target datalayout = \"" << mod->getDataLayoutStr() << "\"\n";
        }
    }
    fn.print(os, nullptr);
    os.flush();
    return text;
}

inline std::optional<Alive2SnapshotPair> dump_alive2_pass_snapshot(
    const std::filesystem::path& dump_dir,
    std::string_view pass_name,
    const llvm::Function& fn_state,
    std::string_view pre_pass_ir_text) {
    if (dump_dir.empty()) {
        return std::nullopt;
    }
    std::error_code ec;
    std::filesystem::create_directories(dump_dir, ec);
    if (ec) {
        return std::nullopt;
    }

    auto sanitize = [](std::string_view raw) {
        std::string out;
        out.reserve(raw.size());
        for (const char c : raw) {
            if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                (c >= '0' && c <= '9') || c == '_' || c == '-') {
                out.push_back(c);
            } else {
                out.push_back('_');
            }
        }
        return out;
    };

    const std::string stem = sanitize(pass_name) + "__" + sanitize(fn_state.getName().str());
    Alive2SnapshotPair pair{};
    pair.before_ll_path = dump_dir / (stem + ".before.ll");
    pair.after_ll_path = dump_dir / (stem + ".after.ll");

    {
        std::ofstream before_ofs(pair.before_ll_path, std::ios::binary | std::ios::trunc);
        if (!before_ofs) return std::nullopt;
        before_ofs << pre_pass_ir_text;
    }
    {
        std::ofstream after_ofs(pair.after_ll_path, std::ios::binary | std::ios::trunc);
        if (!after_ofs) return std::nullopt;
        after_ofs << capture_single_function_ir(fn_state);
    }

    pair.alive_tv_command = {
        "alive-tv",
        "--smt-to=10000",
        "--tv-unroll=3",
        "--disable-undef-input",
        pair.before_ll_path.generic_string(),
        pair.after_ll_path.generic_string()
    };
    return pair;
}

inline void append_uleb(std::vector<uint8_t>& out, uint64_t val) {
    uint8_t tmp[16];
    const unsigned len = llvm::encodeULEB128(val, tmp);
    out.insert(out.end(), tmp, tmp + len);
}

inline void append_lldb_v2_record(
    std::vector<uint8_t>& section_bytes,
    std::string_view selector,
    bool is_regex,
    const std::vector<uint8_t>& summary_prog) {
    // Upstream LLDB Formatter Bytecode v2 wire framing (`FormatterBytecode.cpp`):
    //   [u8 version = 0x02]
    //   [uleb128 remaining_record_size]
    //     [uleb128 selector_len][selector UTF-8 bytes]
    //     [u8 flags (0x00 exact, 0x01 regex)]
    //     [u8 sig_summary = 0x00][uleb128 prog_len][prog_bytes]
    std::vector<uint8_t> body;
    append_uleb(body, selector.size());
    body.insert(body.end(), selector.begin(), selector.end());
    body.push_back(is_regex ? 0x01 : 0x00);
    body.push_back(0x00); // sig_summary
    append_uleb(body, summary_prog.size());
    body.insert(body.end(), summary_prog.begin(), summary_prog.end());

    section_bytes.push_back(0x02); // Bytecode format version 2
    append_uleb(section_bytes, body.size());
    section_bytes.insert(section_bytes.end(), body.begin(), body.end());
}

inline std::vector<uint8_t> build_keel_lldb_formatters_v2_blob() {
    // Stack-based bounded LLDB formatter bytecode opcodes (zero Python dependency, bounded steps):
    //   0x01 dup, 0x10 select, 0x20 push_uint, 0x22 push_str, 0x50 get_member_by_offset, 0x60 return_str
    std::vector<uint8_t> blob;

    // 1. `keel_str_t` / `String` (24B German String: byte 15 `< 0x40` -> inline SSO `0..len-1`; else view ptr/len)
    append_lldb_v2_record(
        blob, "keel_str_t", /*is_regex=*/false,
        {0x20, 0x0f, 0x20, 0x40, 0x10, 0x60});
    append_lldb_v2_record(
        blob, "keel::String", /*is_regex=*/false,
        {0x20, 0x0f, 0x20, 0x40, 0x10, 0x60});

    // 2. `Slice[T]` / `mut [T]` (`{ ptr, i64 len }`)
    append_lldb_v2_record(
        blob, "^keel::Slice<.*>$", /*is_regex=*/true,
        {0x20, 0x08, 0x50, 0x60});

    // 3. `Option[T]` & `Result[T, E]` & `SlotMap[V]`
    append_lldb_v2_record(
        blob, "^keel::Option<.*>$", /*is_regex=*/true,
        {0x20, 0x00, 0x50, 0x60});
    append_lldb_v2_record(
        blob, "^keel::Result<.*>$", /*is_regex=*/true,
        {0x20, 0x00, 0x50, 0x60});
    append_lldb_v2_record(
        blob, "^keel::SlotMap<.*>$", /*is_regex=*/true,
        {0x20, 0x00, 0x50, 0x60});
    return blob;
}

inline llvm::GlobalVariable* emit_lldb_formatters_section_global(
    llvm::Module& mod,
    std::string_view target_triple) {
    const std::vector<uint8_t> bytes = build_keel_lldb_formatters_v2_blob();
    llvm::LLVMContext& ctx = mod.getContext();
    llvm::Constant* data_const = llvm::ConstantDataArray::get(ctx, bytes);

    auto* gv = new llvm::GlobalVariable(
        mod,
        data_const->getType(),
        /*isConstant=*/true,
        llvm::GlobalValue::PrivateLinkage,
        data_const,
        "__keel_lldb_formatters_v2");

    const llvm::Triple tt(target_triple);
    if (tt.isOSBinFormatMachO()) {
        gv->setSection("__DATA_CONST,__lldbformatters");
    } else {
        gv->setSection(".lldbformatters");
    }
    gv->setAlignment(llvm::Align(1));
    llvm::appendToCompilerUsed(mod, {gv});
    return gv;
}

inline std::string format_keel_german_string_preview(const keel_str_t& str, size_t max_chars) {
    // Matches `include/keel/runtime/rt_types.h` & `src/runtime/rt_types_core.c`:
    // Byte 15 (`u.sso.tag_len` / metadata[3]) < `KEEL_STR_TAG_STATIC` (0x40) => inline SSO string.
    uint8_t raw[sizeof(keel_str_t)];
    std::memcpy(raw, &str, sizeof(keel_str_t));
    const uint8_t meta_tag = raw[15];
    const bool is_inline = (meta_tag < KEEL_STR_TAG_STATIC);

    const char* data_ptr = nullptr;
    size_t byte_len = 0;
    if (is_inline) {
        byte_len = static_cast<size_t>(meta_tag);
        if (byte_len > sizeof(keel_str_t) - 1) {
            byte_len = sizeof(keel_str_t) - 1;
        }
        data_ptr = reinterpret_cast<const char*>(str.u.sso.buf);
    } else {
        byte_len = static_cast<size_t>(str.u.view.len);
        data_ptr = reinterpret_cast<const char*>(str.u.view.ptr);
    }

    const size_t shown = std::min(byte_len, max_chars);
    std::string snippet = (data_ptr != nullptr && shown > 0)
        ? std::string(data_ptr, shown)
        : std::string{};
    if (byte_len > max_chars) {
        snippet += "...";
    }

    std::ostringstream oss;
    oss << "\"" << snippet << "\" (len=" << byte_len << ", "
        << (is_inline ? "inline" : "heap") << ")";
    return oss.str();
}

inline std::string format_keel_option_ref_preview(uintptr_t raw_ptr_word, std::string_view inner_preview) {
    if (raw_ptr_word == 0) {
        return "None";
    }
    return "Some(" + std::string(inner_preview) + ")";
}

inline std::string format_keel_result_preview(
    uint64_t discriminant_tag,
    std::string_view ok_preview,
    int32_t err_code,
    std::string_view err_msg) {
    if (discriminant_tag == 0) {
        return "Result::Ok(" + std::string(ok_preview) + ")";
    }
    std::ostringstream oss;
    oss << "Result::Err(code=" << err_code << ", msg=\"" << err_msg << "\")";
    return oss.str();
}

inline std::string format_keel_slotmap_entry_preview(
    uint32_t slot_index,
    uint32_t generation,
    bool occupied,
    std::string_view value_preview) {
    if (!occupied) {
        return {};
    }
    std::ostringstream oss;
    oss << "[" << slot_index << " @ gen=" << generation << "]: " << value_preview;
    return oss.str();
}

inline llvm::DICompositeType* create_dil_friendly_result_dwarf_type(
    llvm::DIBuilder& dib,
    llvm::DIScope* scope,
    llvm::DIFile* file,
    unsigned line_no,
    std::string_view type_name,
    llvm::DIType* ok_payload_type,
    llvm::DIType* err_payload_type,
    uint64_t total_size_bits,
    uint32_t align_bits) {
    llvm::LLVMContext& ctx = scope->getContext();
    llvm::DIType* u64_ty = dib.createBasicType("u64", 64, llvm::dwarf::DW_ATE_unsigned);
    llvm::DIDerivedType* discr = dib.createMemberType(
        scope, "$tag", file, line_no, 64, 64, 0, llvm::DINode::FlagZero, u64_ty);

    const uint64_t payload_bits = total_size_bits > 64 ? (total_size_bits - 64) : 64;
    auto* i64_ir = llvm::Type::getInt64Ty(ctx);
    llvm::DIDerivedType* ok_member = dib.createVariantMemberType(
        scope, "Ok", file, line_no, payload_bits, align_bits, 64,
        llvm::ConstantInt::get(i64_ir, 0), llvm::DINode::FlagZero, ok_payload_type);
    llvm::DIDerivedType* err_member = dib.createVariantMemberType(
        scope, "Err", file, line_no, payload_bits, align_bits, 64,
        llvm::ConstantInt::get(i64_ir, 1), llvm::DINode::FlagZero, err_payload_type);

    llvm::DICompositeType* variant_part = dib.createVariantPart(
        scope, "", file, line_no, total_size_bits, align_bits,
        llvm::DINode::FlagZero, discr, dib.getOrCreateArray({ok_member, err_member}));

    return dib.createStructType(
        scope, type_name, file, line_no, total_size_bits, align_bits,
        llvm::DINode::FlagZero, nullptr, dib.getOrCreateArray({variant_part}));
}

inline std::string virtualize_split_dwarf_dwo_path(
    const std::filesystem::path& workspace_root,
    const std::filesystem::path& raw_dwo_path) {
    std::error_code ec;
    const auto rel = std::filesystem::relative(raw_dwo_path, workspace_root, ec);
    if (!ec && !rel.empty() && !rel.generic_string().starts_with("..")) {
        return rel.generic_string();
    }
    return raw_dwo_path.filename().generic_string();
}

} // namespace keel::codegen::tv_lldb

#endif // KEEL_LLVM_TV_AND_LLDB_INC_INCLUDED
