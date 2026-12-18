#include "pir_lower_internal.h"

#include <llvm/IR/Attributes.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/InlineAsm.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/MDBuilder.h>
#include <llvm/IR/Metadata.h>

#include <algorithm>
#include <bit>
#include <cmath>
#include <cstring>
#include <limits>
#include <optional>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

namespace keel::pir {

using namespace keel::cbpir;

bool PirLowerer::validate_tables(std::string& err) {
    if (view_.header->entry_fn_id != CBPIR_NONE && view_.header->entry_fn_id >= view_.func_count) {
        err = "cbpir: entry_fn_id out of bounds";
        return false;
    }
    for (size_t i = 0; i < view_.sym_count; ++i) {
        const auto& s = view_.syms[i];
        if (static_cast<size_t>(s.str_off) + static_cast<size_t>(s.str_len) > view_.strtab_len) {
            err = "cbpir: symbol string slice out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.func_count; ++i) {
        const auto& f = view_.funcs[i];
        if (static_cast<size_t>(f.params_start) + static_cast<size_t>(f.params_len) > view_.field_count) {
            err = "cbpir: function params out of bounds";
            return false;
        }
        if (f.pod_index != CBPIR_NONE && f.pod_index >= view_.pod_count) {
            err = "cbpir: function pod_index out of bounds";
            return false;
        }
        if (f.tls_dtor_fn != CBPIR_NONE && f.tls_dtor_fn >= view_.func_count) {
            err = "cbpir: function tls_dtor_fn out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.global_count; ++i) {
        const auto& g = view_.globals[i];
        if (static_cast<size_t>(g.extra_start) + static_cast<size_t>(g.extra_len) > view_.extra_u32_count) {
            err = "cbpir: global extra_u32 range out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.pod_count; ++i) {
        const auto& p = view_.pods[i];
        if (p.fn_id >= view_.func_count) {
            err = "cbpir: pod fn_id out of bounds";
            return false;
        }
        if (static_cast<size_t>(p.blocks_start) + static_cast<size_t>(p.blocks_len) > view_.block_count) {
            err = "cbpir: pod blocks out of bounds";
            return false;
        }
        if (static_cast<size_t>(p.insts_start) + static_cast<size_t>(p.insts_len) > view_.inst_count) {
            err = "cbpir: pod insts out of bounds";
            return false;
        }
        if (p.blocks_len > 0u && p.entry_block >= p.blocks_len) {
            err = "cbpir: pod entry_block out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.block_count; ++i) {
        const auto& b = view_.blocks[i];
        if (static_cast<size_t>(b.insts_start) + static_cast<size_t>(b.insts_len) > view_.extra_u32_count) {
            err = "cbpir: block inst list out of bounds";
            return false;
        }
        if (static_cast<size_t>(b.cleanups_start) + static_cast<size_t>(b.cleanups_len) > view_.extra_u32_count) {
            err = "cbpir: block cleanups list out of bounds";
            return false;
        }
    }
    for (size_t i = 0; i < view_.inst_count; ++i) {
        if (view_.insts[i].opcode >= CBPIR_OP_COUNT) {
            err = "cbpir: instruction opcode out of range";
            return false;
        }
    }
    for (uint32_t fid : config_.shard_fns) {
        if (fid == CBPIR_NONE) continue;
        if (fid >= view_.func_count) {
            err = "cbpir: shard_fn_id out of bounds";
            return false;
        }
    }
    return true;
}

void PirLowerer::init_memory_metadata() {
    md_empty_ = llvm::MDNode::get(ctx_, {});
    if (!config_.optimized) return;
    llvm::MDBuilder mdb(ctx_);
    auto* domain = mdb.createAnonymousAliasScopeDomain("Keel storage");
    auto* stack_s = mdb.createAnonymousAliasScope(domain, "entry allocas");
    auto* vtable_s = mdb.createAnonymousAliasScope(domain, "immutable vtables");
    md_stack_scope_ = llvm::MDNode::get(ctx_, {stack_s});
    md_vtable_scope_ = llvm::MDNode::get(ctx_, {vtable_s});
    auto* tbaa_root = mdb.createTBAARoot("Keel memory");
    auto* tbaa_bytes = mdb.createTBAAScalarTypeNode("byte access", tbaa_root);
    md_tbaa_tag_ = mdb.createTBAAStructTagNode(tbaa_bytes, tbaa_bytes, 0);
}

void PirLowerer::attach_stack_md(llvm::Instruction* inst, llvm::Value* ptr) {
    (void)ptr;
    if (!config_.optimized || !md_tbaa_tag_) return;
    inst->setMetadata(llvm::LLVMContext::MD_tbaa, md_tbaa_tag_);
    inst->setMetadata(llvm::LLVMContext::MD_alias_scope, md_stack_scope_);
    inst->setMetadata(llvm::LLVMContext::MD_noalias, md_vtable_scope_);
}

void PirLowerer::attach_vtable_load_md(llvm::LoadInst* load) {
    load->setMetadata(llvm::LLVMContext::MD_invariant_load, md_empty_);
    if (!config_.optimized || !md_tbaa_tag_) return;
    load->setMetadata(llvm::LLVMContext::MD_tbaa, md_tbaa_tag_);
    load->setMetadata(llvm::LLVMContext::MD_alias_scope, md_vtable_scope_);
    load->setMetadata(llvm::LLVMContext::MD_noalias, md_stack_scope_);
}

void PirLowerer::attach_nonnull_if_ref(llvm::LoadInst* load, uint32_t type_id) {
    const auto* t = types_.raw_type(type_id);
    if (t && t->kind == CBPIR_TY_REF) {
        load->setMetadata(llvm::LLVMContext::MD_nonnull, md_empty_);
    }
}

void PirLowerer::attach_branch_weights(llvm::Instruction* br, int8_t likelihood) {
    if (likelihood == 0 || !br || !llvm::isa<llvm::CondBrInst>(br)) return;
    llvm::MDBuilder mdb(ctx_);
    auto* weights = (likelihood > 0) ? mdb.createBranchWeights(2000, 1)
                                     : mdb.createBranchWeights(1, 2000);
    br->setMetadata(llvm::LLVMContext::MD_prof, weights);
}

llvm::Value* PirLowerer::make_zero_value(uint32_t type_id, std::string& err) {
    llvm::Type* ty = types_.get_type(type_id, err);
    if (!ty) return nullptr;
    if (ty->isVoidTy()) return nullptr;
    return llvm::Constant::getNullValue(ty);
}

llvm::Type* PirLowerer::width_sym_to_type(uint32_t sym_id, uint32_t fallback_type_id, std::string& err) {
    std::string_view w = view_.sym_str(sym_id);
    if (w == "i8" || w == "u8") return llvm::Type::getInt8Ty(ctx_);
    if (w == "i16" || w == "u16") return llvm::Type::getInt16Ty(ctx_);
    if (w == "i32" || w == "u32") return llvm::Type::getInt32Ty(ctx_);
    if (w == "i64" || w == "u64") return llvm::Type::getInt64Ty(ctx_);
    if (w == "isize" || w == "usize") return types_.word_type();
    if (w == "bool") return llvm::Type::getInt1Ty(ctx_);
    if (fallback_type_id != CBPIR_NONE) return types_.get_type(fallback_type_id, err);
    return llvm::Type::getInt64Ty(ctx_);
}

bool PirLowerer::parse_tagged_args(uint32_t start, uint32_t word_len,
                                   std::vector<TaggedArg>& out, std::string& err) {
    out.clear();
    if (static_cast<size_t>(start) + static_cast<size_t>(word_len) > view_.extra_u32_count) {
        err = "cbpir: tagged extra args out of bounds";
        return false;
    }
    uint32_t i = 0;
    while (i < word_len) {
        uint32_t tag = view_.extra_u32[start + i];
        if (tag == CBPIR_XTAG_BINDING) {
            if (i + 3u > word_len) {
                err = "cbpir: truncated XTAG_BINDING";
                return false;
            }
            out.push_back({tag, view_.extra_u32[start + i + 1u], view_.extra_u32[start + i + 2u]});
            i += 3u;
        } else {
            if (i + 2u > word_len) {
                err = "cbpir: truncated tagged arg";
                return false;
            }
            out.push_back({tag, view_.extra_u32[start + i + 1u], CBPIR_NONE});
            i += 2u;
        }
    }
    return true;
}

bool PirLowerer::is_non_poison_scalar_type(uint32_t type_id) const noexcept {
    if (types_.is_integer(type_id) || types_.is_float(type_id)) return true;
    const auto* t = types_.raw_type(type_id);
    return t && t->kind == CBPIR_TY_BOOL;
}

bool PirLowerer::predeclare_functions(std::string& err) {
    funcs_.assign(view_.func_count, nullptr);
    fn_is_defined_.assign(view_.func_count, false);
    fn_is_dps_sret_.assign(view_.func_count, false);
    fn_is_compact_res_.assign(view_.func_count, false);

    if ((view_.header->module_flags & CBPIR_MOD_HAS_CORO) != 0u) {
        has_coro_ = true;
    }

    // Track address-taken and vtable-referenced functions across the entire CBPIR blob so
    // indirect/closure calls never mismatch a hidden dps_sret or compact_result ABI.
    std::unordered_map<std::string_view, uint32_t> sym_to_fn;
    sym_to_fn.reserve(view_.func_count * 2u + 1u);
    for (uint32_t i = 0; i < view_.func_count; ++i) {
        std::string_view ln = view_.sym_str(view_.funcs[i].name_sym);
        if (!ln.empty()) sym_to_fn.emplace(ln, i);
        std::string_view lk = view_.sym_str(view_.funcs[i].link_sym);
        if (!lk.empty()) sym_to_fn.emplace(lk, i);
    }
    std::vector<bool> fn_addr_taken(view_.func_count, false);
    auto mark_addr_taken_sym = [&](uint32_t sym_id) {
        std::string_view s = view_.sym_str(sym_id);
        auto it = sym_to_fn.find(s);
        if (it != sym_to_fn.end()) fn_addr_taken[it->second] = true;
    };
    for (uint32_t ii = 0; ii < view_.inst_count; ++ii) {
        const auto& ins = view_.insts[ii];
        if (ins.opcode == CBPIR_OP_CLOSURE) {
            if (ins.op0 != CBPIR_NONE && ins.op0 < view_.func_count) fn_addr_taken[ins.op0] = true;
            else mark_addr_taken_sym(ins.op2);
        } else if (ins.opcode == CBPIR_OP_FN_ADDR || ins.opcode == CBPIR_OP_ADDRESS_OF) {
            if (ins.op0 != CBPIR_NONE && ins.op0 < view_.func_count) fn_addr_taken[ins.op0] = true;
            else mark_addr_taken_sym(ins.opcode == CBPIR_OP_FN_ADDR ? ins.op1 : ins.op0);
        } else if (ins.opcode == CBPIR_OP_SPAWN_CLOSURE) {
            uint32_t pos = 0u;
            while (pos + 1u < ins.op1 && static_cast<size_t>(ins.op0) + pos + 1u < view_.extra_u32_count) {
                uint32_t tag = view_.extra_u32[ins.op0 + pos];
                if (tag == CBPIR_XTAG_BINDING) { pos += 3u; continue; }
                if (tag == CBPIR_XTAG_SYM) mark_addr_taken_sym(view_.extra_u32[ins.op0 + pos + 1u]);
                pos += 2u;
            }
        }
    }
    for (uint32_t gi = 0; gi < view_.global_count; ++gi) {
        const auto& g = view_.globals[gi];
        if (g.kind == CBPIR_GLOBAL_VTABLE &&
            static_cast<size_t>(g.extra_start) + static_cast<size_t>(g.extra_len) <= view_.extra_u32_count) {
            for (uint32_t mi = 0; mi < g.extra_len; ++mi) {
                uint32_t mfn = view_.extra_u32[g.extra_start + mi];
                if (mfn < view_.func_count) fn_addr_taken[mfn] = true;
            }
        }
    }

    // When sharding was computed on pre-split FuncIds, include every synthesized
    // `$sl_*` entry (`CBPIR_FN_SL_ENTRY`) in the shard that owns its parent function.
    std::unordered_set<uint32_t> expanded_shard_fns;
    if (config_.has_shard) {
        expanded_shard_fns = config_.shard_fns;
        auto strip_sl_suffix = [](std::string_view s) -> std::string_view {
            static constexpr std::string_view kSuffixes[] = {
                "$sl_raw_init", "$sl_sync_thunk", "$sl_destroy",
                "$sl_resume", "$sl_vinit", "$sl_init",
            };
            for (std::string_view suf : kSuffixes) {
                if (s.size() > suf.size() &&
                    s.substr(s.size() - suf.size()) == suf) {
                    return s.substr(0, s.size() - suf.size());
                }
            }
            return {};
        };
        for (uint32_t i = 0; i < view_.func_count; ++i) {
            if ((view_.funcs[i].flags & CBPIR_FN_SL_ENTRY) == 0u) continue;
            if (expanded_shard_fns.count(i) > 0u) continue;
            std::string_view lname = view_.sym_str(view_.funcs[i].name_sym);
            std::string_view base = strip_sl_suffix(lname);
            if (!base.empty()) {
                auto it = sym_to_fn.find(base);
                if (it != sym_to_fn.end()) {
                    const auto& pf = view_.funcs[it->second];
                    const bool parent_defined =
                        (pf.flags & (CBPIR_FN_EXTERN | CBPIR_FN_IMPORTED)) == 0u &&
                        pf.pod_index != CBPIR_NONE;
                    if (parent_defined) {
                        if (config_.shard_fns.count(it->second) > 0u) {
                            expanded_shard_fns.insert(i);
                        }
                        continue;
                    }
                }
            }
            if (config_.defines_vtables()) {
                expanded_shard_fns.insert(i);
            }
        }
    }

    for (uint32_t i = 0; i < view_.func_count; ++i) {
        const auto& f = view_.funcs[i];
        std::string_view logical_name = view_.sym_str(f.name_sym);
        std::string_view link_name = view_.sym_str(f.link_sym);
        if (link_name.empty()) link_name = logical_name;

        if ((f.flags & CBPIR_FN_MAY_SUSPEND) != 0u) has_coro_ = true;

        // TLS cell accessors are lowered to thread_local globals, not LLVM functions.
        if ((f.flags & CBPIR_FN_TLS_CELL) != 0u || starts_with(logical_name, "$tls.")) {
            continue;
        }
        // Compiler-synthesized place/slice intrinsics are lowered inline at call sites.
        if ((f.flags & CBPIR_FN_EXTERN) != 0u &&
            (starts_with(logical_name, "$scoped_mut.address.") ||
             starts_with(logical_name, "$ffi.slice_ptr."))) {
            continue;
        }

        const bool is_extern = (f.flags & CBPIR_FN_EXTERN) != 0u;
        const bool is_imported = (f.flags & CBPIR_FN_IMPORTED) != 0u;
        const bool in_shard = !config_.has_shard || expanded_shard_fns.count(i) > 0u;
        const bool defined = !is_extern && !is_imported && f.pod_index != CBPIR_NONE && in_shard;
        fn_is_defined_[i] = defined;

        const bool is_sl_entry = (f.flags & CBPIR_FN_SL_ENTRY) != 0u;
        const bool compact_res = !fn_addr_taken[i] && !is_sl_entry && types_.is_compact_result_eligible(i, err);
        if (!err.empty()) return false;
        const bool dps_sret = !fn_addr_taken[i] && !is_sl_entry && !compact_res && types_.is_dps_sret_eligible(i, err);
        if (!err.empty()) return false;
        fn_is_compact_res_[i] = compact_res;
        fn_is_dps_sret_[i] = dps_sret;

        llvm::FunctionType* ft = nullptr;
        CAbiArg ext_ret_abi{};
        std::vector<CAbiArg> ext_param_abis;
        if (is_extern) {
            if (!build_c_abi_fn_type(f, true, ft, ext_ret_abi, ext_param_abis, err)) return false;
        } else {
            llvm::Type* ret_ty = nullptr;
            if (dps_sret) {
                ret_ty = llvm::Type::getVoidTy(ctx_);
            } else if (compact_res) {
                ret_ty = types_.get_compact_result_type(f.ret_type, err);
            } else {
                ret_ty = types_.get_type(f.ret_type, err);
            }
            if (!ret_ty) return false;

            llvm::SmallVector<llvm::Type*, 8> param_tys;
            if (dps_sret) {
                param_tys.push_back(types_.ptr_type());
            }
            for (uint32_t pi = 0; pi < f.params_len; ++pi) {
                const auto& p = view_.fields[f.params_start + pi];
                const bool is_mut_param =
                    (pi == 0u && (f.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u) ||
                    (p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u;
                if (is_mut_param) {
                    param_tys.push_back(types_.ptr_type());
                } else {
                    llvm::Type* pty = types_.get_type(p.type_id, err);
                    if (!pty) return false;
                    if (pty->isVoidTy()) pty = llvm::Type::getInt8Ty(ctx_);
                    param_tys.push_back(pty);
                }
            }
            ft = llvm::FunctionType::get(ret_ty, param_tys, /*isVarArg=*/false);
        }
        llvm::GlobalValue::LinkageTypes linkage = llvm::GlobalValue::ExternalLinkage;
        llvm::GlobalValue::VisibilityTypes vis = llvm::GlobalValue::DefaultVisibility;
        if (defined) {
            if (config_.export_only()) {
                if (config_.package_object()) {
                    linkage = llvm::GlobalValue::WeakODRLinkage;
                    vis = llvm::GlobalValue::HiddenVisibility;
                } else {
                    linkage = llvm::GlobalValue::InternalLinkage;
                }
            } else if ((f.flags & CBPIR_FN_WEAK_ODR) != 0u) {
                linkage = llvm::GlobalValue::WeakODRLinkage;
                vis = llvm::GlobalValue::HiddenVisibility;
            } else if (config_.coff_exe() && logical_name != "main" &&
                       logical_name != "keel_vthread_entry" &&
                       logical_name != "keel_vthread_entry$sl_init" &&
                       f.export_sym == CBPIR_NONE) {
                linkage = llvm::GlobalValue::InternalLinkage;
            } else if ((config_.shared() || config_.has_shard) && logical_name != "main" &&
                       logical_name != "keel_vthread_entry" &&
                       logical_name != "keel_vthread_entry$sl_init" &&
                       f.export_sym == CBPIR_NONE) {
                vis = llvm::GlobalValue::HiddenVisibility;
            }
        }

        llvm::Function* fn = mod_.getFunction(llvm::StringRef(link_name.data(), link_name.size()));
        const bool stub_win32_extern = is_extern && !config_.is_windows &&
            view_.sym_str(view_.header->pkg_name_sym) == "rt.sys.windows";
        if (!fn) {
            fn = llvm::Function::Create(ft, stub_win32_extern ? llvm::GlobalValue::InternalLinkage : linkage,
                                        llvm::StringRef(link_name.data(), link_name.size()), mod_);
            if (is_extern) {
                apply_c_abi_fn_attrs(fn, ext_ret_abi, ext_param_abis);
                apply_runtime_fn_attrs(fn, llvm::StringRef(link_name.data(), link_name.size()));
            }
            if (stub_win32_extern) {
                auto* sbb = llvm::BasicBlock::Create(ctx_, "entry", fn);
                llvm::IRBuilder<> sb(sbb);
                if (ft->getReturnType()->isVoidTy()) sb.CreateRetVoid();
                else sb.CreateRet(llvm::Constant::getNullValue(ft->getReturnType()));
            }
        } else if (defined) {
            fn->setLinkage(linkage);
        }
        if (defined && config_.export_only() && !config_.is_wasm) {
            fn->setUWTableKind(llvm::UWTableKind::Default);
        }
        if (vis != llvm::GlobalValue::DefaultVisibility) {
            fn->setVisibility(vis);
        }
        if (linkage == llvm::GlobalValue::InternalLinkage ||
            vis == llvm::GlobalValue::HiddenVisibility) {
            fn->setDSOLocal(true);
        }

        // Parameter & return attributes (non-extern only; extern attrs applied via apply_c_abi_fn_attrs)
        if (!is_extern) {
            fn->addFnAttr(llvm::Attribute::NoUnwind);
            const bool may_suspend = (f.flags & CBPIR_FN_MAY_SUSPEND) != 0u;
            unsigned arg_idx = 0u;
            if (dps_sret) {
                llvm::Type* sret_ty = types_.get_type(f.ret_type, err);
                if (!sret_ty) return false;
                PirTypeLayout sl{};
                if (!types_.get_layout(f.ret_type, sl, err)) return false;
                fn->addParamAttr(0, llvm::Attribute::NoAlias);
                fn->addParamAttr(0, llvm::Attribute::WriteOnly);
                fn->addParamAttr(0, llvm::Attribute::NonNull);
                fn->addParamAttr(0, llvm::Attribute::NoUndef);
                fn->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, sret_ty));
                if (sl.align > 1u) {
                    fn->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(sl.align)));
                }
                arg_idx = 1u;
            }
            const bool is_mut_fn = (link_name.find(".$mut") != std::string_view::npos);
            bool all_scalar = true;
            if (is_mut_fn) {
                for (uint32_t pi = 0; pi < f.params_len; ++pi) {
                    const auto& p = view_.fields[f.params_start + pi];
                    uint32_t ptid = p.type_id;
                    if ((p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u) {
                        const auto* rt = types_.raw_type(ptid);
                        if (rt && rt->first != CBPIR_NONE) ptid = rt->first;
                    }
                    if (!types_.is_integer(ptid) && !types_.is_float(ptid)) {
                        all_scalar = false;
                        break;
                    }
                }
            }
            const bool exclusive = !is_mut_fn || all_scalar;
            for (uint32_t pi = 0; pi < f.params_len; ++pi) {
                const auto& p = view_.fields[f.params_start + pi];
                unsigned llvm_arg = arg_idx + pi;
                if (llvm_arg >= fn->arg_size()) break;
                const bool is_borrow_mut =
                    (pi == 0u && (f.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u) ||
                    (p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u;
                if (is_borrow_mut && !may_suspend && (f.flags & CBPIR_FN_SL_ENTRY) == 0u) {
                    if (exclusive) {
                        fn->addParamAttr(llvm_arg, llvm::Attribute::NoAlias);
                    }
                    fn->addParamAttr(llvm_arg, llvm::Attribute::getWithCaptureInfo(
                                                   ctx_, llvm::CaptureInfo::none()));
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NonNull);
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NoUndef);
                } else if (is_borrow_mut) {
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NonNull);
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NoUndef);
                } else if (!may_suspend && is_non_poison_scalar_type(p.type_id)) {
                    llvm::Type* pty = fn->getArg(llvm_arg)->getType();
                    if (pty->isIntegerTy() || pty->isFloatingPointTy()) {
                        fn->addParamAttr(llvm_arg, llvm::Attribute::NoUndef);
                    }
                }
            }
            if (!may_suspend && !dps_sret && !compact_res && is_non_poison_scalar_type(f.ret_type)) {
                llvm::Type* rty = fn->getReturnType();
                if (rty->isIntegerTy() || rty->isFloatingPointTy()) {
                    fn->addRetAttr(llvm::Attribute::NoUndef);
                }
            }
        }

        // Function attributes
        if ((f.flags & CBPIR_FN_HOT) != 0u) fn->addFnAttr(llvm::Attribute::Hot);
        if ((f.flags & CBPIR_FN_COLD) != 0u) fn->addFnAttr(llvm::Attribute::Cold);
        if ((f.flags & CBPIR_FN_ALWAYSINLINE) != 0u) fn->addFnAttr(llvm::Attribute::AlwaysInline);
        if ((f.flags & CBPIR_FN_NOINLINE) != 0u) fn->addFnAttr(llvm::Attribute::NoInline);
        if ((f.flags & CBPIR_FN_INLINEHINT) != 0u) fn->addFnAttr(llvm::Attribute::InlineHint);
        if ((f.flags & CBPIR_FN_NO_SANITIZE) != 0u) {
            fn->addFnAttr(llvm::Attribute::DisableSanitizerInstrumentation);
            fn->addFnAttr(llvm::Attribute::NoInline);
        }
        if ((f.flags & CBPIR_FN_NO_SUSPEND) != 0u) {
            fn->addFnAttr("keel.no_suspend");
        }
        if ((f.flags & CBPIR_FN_MAY_SUSPEND) != 0u) {
            fn->addFnAttr("keel.may_suspend",
                          llvm::StringRef(logical_name.data(), logical_name.size()));
        }
        if ((f.flags & CBPIR_FN_HAS_DEFER) != 0u) {
            fn->addFnAttr("keel.has_defer");
        }
        if (defined) {
            fn->addFnAttr(llvm::Attribute::NoUnwind);
            if (config_.opt_level == 4u) {
                fn->addFnAttr(llvm::Attribute::OptimizeForSize);
            } else if (config_.opt_level == 5u) {
                fn->addFnAttr(llvm::Attribute::OptimizeForSize);
                fn->addFnAttr(llvm::Attribute::MinSize);
            }
        }

        funcs_[i] = fn;
    }
    return true;
}

bool PirLowerer::emit_globals(std::string& err) {
    // Track private-trait vtable counts for devirtualization.
    std::unordered_map<std::string, uint32_t> trait_vtable_count;
    for (uint32_t i = 0; i < view_.global_count; ++i) {
        const auto& g = view_.globals[i];
        if (g.kind == CBPIR_GLOBAL_VTABLE) {
            std::string trait_name(view_.sym_str(g.target_sym));
            trait_vtable_count[trait_name]++;
            if ((g.flags & CBPIR_GLOBALF_PRIVATE_TRAIT) != 0u) {
                private_trait_vtable_[trait_name] = i;
            }
        }
    }
    for (auto it = private_trait_vtable_.begin(); it != private_trait_vtable_.end();) {
        if (trait_vtable_count[it->first] != 1u) {
            it = private_trait_vtable_.erase(it);
        } else {
            ++it;
        }
    }

    for (uint32_t i = 0; i < view_.global_count; ++i) {
        const auto& g = view_.globals[i];
        std::string_view gname = view_.sym_str(g.name_sym);
        if (g.kind == CBPIR_GLOBAL_CTX_SLOT || g.kind == CBPIR_GLOBAL_CTX_KEY) {
            if (!gname.empty()) {
                ctx_slot_ids_[std::string(gname)] = g.context_id;
            }
            continue;
        }
        if (g.kind == CBPIR_GLOBAL_TLS) {
            // Find matching $tls.* FuncDecl for canonical link_sym.
            std::string cell_name;
            uint32_t matched_fn = CBPIR_NONE;
            for (uint32_t fi = 0; fi < view_.func_count; ++fi) {
                if (view_.funcs[fi].name_sym == g.name_sym) {
                    matched_fn = fi;
                    std::string_view ls = view_.sym_str(view_.funcs[fi].link_sym);
                    cell_name = std::string(ls.empty() ? gname : ls) + ".cell";
                    break;
                }
            }
            if (cell_name.empty()) {
                cell_name = "keel_fn_" + std::string(gname) + ".cell";
            }
            llvm::Type* slot_ty = types_.get_type(g.type_id, err);
            if (!slot_ty) return false;
            if (slot_ty->isVoidTy()) slot_ty = llvm::Type::getInt8Ty(ctx_);
            PirTypeLayout sl{};
            if (!types_.get_layout(g.type_id, sl, err)) return false;

            auto* gv = new llvm::GlobalVariable(
                mod_, slot_ty, /*isConstant=*/false,
                llvm::GlobalValue::InternalLinkage,
                llvm::Constant::getNullValue(slot_ty),
                cell_name);
            gv->setAlignment(llvm::Align(std::max<uint64_t>(1u, sl.align)));
            if (!config_.is_wasm) {
                if (config_.is_linux) {
                    gv->setThreadLocalMode((config_.shared() || config_.tls_pic())
                                               ? llvm::GlobalValue::LocalDynamicTLSModel
                                               : llvm::GlobalValue::InitialExecTLSModel);
                } else {
                    gv->setThreadLocalMode(llvm::GlobalValue::GeneralDynamicTLSModel);
                }
            }
            if (matched_fn != CBPIR_NONE) {
                tls_globals_[matched_fn] = gv;
            }
            tls_by_sym_[g.name_sym] = PirPlace{gv, g.type_id, std::max<uint32_t>(1u, sl.align)};
            continue;
        }
        if (g.kind == CBPIR_GLOBAL_VTABLE) {
            auto* arr_ty = llvm::ArrayType::get(types_.ptr_type(), g.extra_len);
            if (config_.defines_vtables()) {
                llvm::SmallVector<llvm::Constant*, 8> entries;
                std::vector<llvm::Function*> thunks;
                entries.reserve(g.extra_len);
                thunks.reserve(g.extra_len);
                for (uint32_t mi = 0; mi < g.extra_len; ++mi) {
                    uint32_t mfid = view_.extra_u32[g.extra_start + mi];
                    if (mfid == CBPIR_NONE) {
                        entries.push_back(llvm::ConstantPointerNull::get(types_.ptr_type()));
                        thunks.push_back(nullptr);
                        continue;
                    }
                    auto* thunk = emit_vtable_thunk(gname, mfid, err);
                    if (!thunk) return false;
                    entries.push_back(thunk);
                    thunks.push_back(thunk);
                }
                vtable_thunks_[i] = std::move(thunks);
                auto* init = llvm::ConstantArray::get(arr_ty, entries);
                llvm::GlobalValue::LinkageTypes linkage = llvm::GlobalValue::InternalLinkage;
                llvm::GlobalValue::VisibilityTypes vis = llvm::GlobalValue::DefaultVisibility;
                if (config_.has_shard) {
                    linkage = starts_with(gname, "$vtable.import.")
                                  ? llvm::GlobalValue::WeakODRLinkage
                                  : llvm::GlobalValue::ExternalLinkage;
                    vis = llvm::GlobalValue::HiddenVisibility;
                }
                auto* gv = new llvm::GlobalVariable(
                    mod_, arr_ty, /*isConstant=*/true, linkage, init,
                    llvm::StringRef(gname.data(), gname.size()));
                if (!config_.has_shard) {
                    gv->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
                } else {
                    gv->setVisibility(vis);
                }
                vtable_globals_[i] = gv;
            } else {
                auto* gv = new llvm::GlobalVariable(
                    mod_, arr_ty, /*isConstant=*/true,
                    llvm::GlobalValue::ExternalLinkage, nullptr,
                    llvm::StringRef(gname.data(), gname.size()));
                gv->setVisibility(llvm::GlobalValue::HiddenVisibility);
                vtable_globals_[i] = gv;
            }
        }
    }

    // Also synthesize TLS globals for any CBPIR_FN_TLS_CELL func without an explicit GlobalTab row.
    for (uint32_t fi = 0; fi < view_.func_count; ++fi) {
        const auto& f = view_.funcs[fi];
        if ((f.flags & CBPIR_FN_TLS_CELL) == 0u || tls_globals_.count(fi) > 0u) continue;
        std::string_view ls = view_.sym_str(f.link_sym);
        std::string cell_name = std::string(ls.empty() ? view_.sym_str(f.name_sym) : ls) + ".cell";
        uint32_t slot_tid = f.ret_type;
        if (const auto* rt = types_.raw_type(f.ret_type);
            rt && (rt->kind == CBPIR_TY_PTR || rt->kind == CBPIR_TY_PTR_MUT) &&
            rt->first != CBPIR_NONE) {
            slot_tid = rt->first;
        }
        llvm::Type* slot_ty = types_.get_type(slot_tid, err);
        if (!slot_ty) return false;
        if (slot_ty->isVoidTy()) slot_ty = llvm::Type::getInt8Ty(ctx_);
        PirTypeLayout sl{};
        if (!types_.get_layout(slot_tid, sl, err)) return false;
        auto* gv = new llvm::GlobalVariable(
            mod_, slot_ty, false, llvm::GlobalValue::InternalLinkage,
            llvm::Constant::getNullValue(slot_ty), cell_name);
        gv->setAlignment(llvm::Align(std::max<uint64_t>(1u, sl.align)));
        if (!config_.is_wasm) {
            if (config_.is_linux) {
                gv->setThreadLocalMode((config_.shared() || config_.tls_pic())
                                           ? llvm::GlobalValue::LocalDynamicTLSModel
                                           : llvm::GlobalValue::InitialExecTLSModel);
            } else {
                gv->setThreadLocalMode(llvm::GlobalValue::GeneralDynamicTLSModel);
            }
        }
        tls_globals_[fi] = gv;
    }
    return true;
}

llvm::Value* PirLowerer::create_entry_alloca(FnCtx& fctx, llvm::Type* ty, uint64_t align,
                                             const llvm::Twine& name) {
    llvm::IRBuilder<> eb(ctx_);
    auto it = fctx.entry_bb->getFirstInsertionPt();
    if (it != fctx.entry_bb->end()) {
        eb.SetInsertPoint(&*it);
    } else {
        eb.SetInsertPoint(fctx.entry_bb);
    }
    auto* alloca = eb.CreateAlloca(ty, nullptr, name);
    alloca->setAlignment(llvm::Align(std::max<uint64_t>(1u, align)));
    if (config_.optimized) {
        fctx.stack_slots.insert(alloca);
    }
    return alloca;
}

PirPlace PirLowerer::alloc_local(FnCtx& fctx, uint32_t type_id, std::string& err,
                                 const llvm::Twine& name) {
    llvm::Type* ty = types_.get_type(type_id, err);
    if (!ty || ty->isVoidTy()) return {};
    PirTypeLayout layout{};
    if (!types_.get_layout(type_id, layout, err)) return {};
    uint64_t a = std::max<uint64_t>(1u, layout.align);
    llvm::Value* slot = create_entry_alloca(fctx, ty, a, name);
    return {slot, type_id, a};
}

bool PirLowerer::bind_local(FnCtx& fctx, uint32_t name_sym, uint32_t type_id,
                            const PirVal& val, std::string& err) {
    std::string_view n = view_.sym_str(name_sym);
    if (n == "_") return true;
    uint32_t eff_tid = (type_id != CBPIR_NONE) ? type_id : val.type_id;
    if (types_.is_void(eff_tid)) return true;
    PirPlace slot = alloc_local(fctx, eff_tid, err, llvm::StringRef(n.data(), n.size()));
    if (!slot.ptr) return false;
    PirVal coerced{};
    if (!coerce_val(fctx, val, eff_tid, coerced, err)) return false;
    auto* st = builder_.CreateAlignedStore(coerced.v, slot.ptr, llvm::Align(slot.align));
    if (fctx.stack_slots.count(slot.ptr)) attach_stack_md(st, slot.ptr);
    fctx.locals.push_back({name_sym, eff_tid, slot.ptr, slot.align});
    return true;
}

bool PirLowerer::find_local(FnCtx& fctx, uint32_t name_sym, PirPlace& out) {
    for (size_t i = fctx.locals.size(); i > 0; --i) {
        const auto& l = fctx.locals[i - 1];
        if (l.name_sym == name_sym) {
            out = {l.ptr, l.type_id, l.align};
            return true;
        }
    }
    return false;
}

bool PirLowerer::is_block_terminated() const noexcept {
    auto* bb = builder_.GetInsertBlock();
    return !bb || bb->hasTerminator();
}

void PirLowerer::emit_trap_if(FnCtx& fctx, llvm::Value* cond, int32_t kind, std::string_view msg) {
    if (is_block_terminated()) return;
    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
    auto* trap_fn = get_runtime_fn("keel_trap_with_kind", llvm::Type::getVoidTy(ctx_),
                                   {i32_ty, types_.ptr_type()});
    auto* trap_bb = llvm::BasicBlock::Create(ctx_, "trap." + std::to_string(fctx.tmp_counter++), fctx.fn);
    auto* cont_bb = llvm::BasicBlock::Create(ctx_, "ok." + std::to_string(fctx.tmp_counter++), fctx.fn);
    auto* br = builder_.CreateCondBr(cond, trap_bb, cont_bb);
    attach_branch_weights(br, -1); // trap unlikely
    builder_.SetInsertPoint(trap_bb);
    auto* msg_gv = get_c_string_global(msg);
    builder_.CreateCall(trap_fn, {llvm::ConstantInt::get(i32_ty, kind), msg_gv});
    builder_.CreateUnreachable();
    builder_.SetInsertPoint(cont_bb);
}

bool PirLowerer::emit_export_wrapper(uint32_t fn_id, std::string& err) {
    const auto& fd = view_.funcs[fn_id];
    if (fd.export_sym == CBPIR_NONE) return true;
    std::string_view exp_name = view_.sym_str(fd.export_sym);
    if (exp_name.empty()) return true;
    llvm::Function* target = funcs_[fn_id];
    if (!target) return true;

    llvm::FunctionType* wrapper_ft = nullptr;
    CAbiArg ret_abi{};
    std::vector<CAbiArg> param_abis;
    if (!build_c_abi_fn_type(fd, true, wrapper_ft, ret_abi, param_abis, err)) return false;

    llvm::StringRef ename(exp_name.data(), exp_name.size());
    llvm::Function* wrapper = mod_.getFunction(ename);
    if (wrapper) {
        if (!wrapper->isDeclaration()) return true;
        if (wrapper->getFunctionType() != wrapper_ft) {
            // Forward-declared with a different prototype; rename old decl and replace.
            wrapper->setName(ename + ".decl_old");
            wrapper = nullptr;
        }
    }
    const auto exp_linkage = (config_.export_only() && config_.package_object())
        ? llvm::GlobalValue::WeakODRLinkage
        : llvm::GlobalValue::ExternalLinkage;
    if (!wrapper) {
        wrapper = llvm::Function::Create(wrapper_ft, exp_linkage, ename, mod_);
    } else {
        wrapper->setLinkage(exp_linkage);
        wrapper->setVisibility(llvm::GlobalValue::DefaultVisibility);
    }
    apply_c_abi_fn_attrs(wrapper, ret_abi, param_abis);
    if (config_.export_only() && !config_.is_wasm) {
        wrapper->setUWTableKind(llvm::UWTableKind::Default);
    } else {
        wrapper->addFnAttr(llvm::Attribute::NoUnwind);
    }
    if (config_.is_wasm) {
        wrapper->addFnAttr("wasm-export-name", ename);
    }

    auto saved_ip = builder_.saveIP();
    auto* entry_bb = llvm::BasicBlock::Create(ctx_, "entry", wrapper);
    builder_.SetInsertPoint(entry_bb);

    FnCtx wctx;
    wctx.fn_id = fn_id;
    wctx.fn = wrapper;
    wctx.entry_bb = entry_bb;

    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);

    unsigned arg_idx = 0u;
    llvm::Value* sret_ptr = nullptr;
    if (ret_abi.mode == CAbiPass::Sret) {
        sret_ptr = wrapper->getArg(0);
        sret_ptr->setName("result");
        arg_idx = 1u;
    }

    llvm::SmallVector<llvm::Value*, 8> call_args;
    for (uint32_t pi = 0; pi < fd.params_len; ++pi) {
        const auto& p = view_.fields[fd.params_start + pi];
        const auto& pa = param_abis[pi];
        llvm::Type* orig_ty = types_.get_type(p.type_id, err);
        if (!orig_ty) return false;

        if (pa.is_text) {
            PirVal tv{};
            if (!emit_from_cstr(wctx, wrapper->getArg(arg_idx++), p.type_id, tv, err)) return false;
            call_args.push_back(tv.v);
        } else if (pa.enum_tag_ty) {
            llvm::Value* z = llvm::Constant::getNullValue(orig_ty);
            llvm::Value* tag = wrapper->getArg(arg_idx++);
            if (tag->getType() != pa.enum_tag_ty) tag = builder_.CreateIntCast(tag, pa.enum_tag_ty, false);
            call_args.push_back(builder_.CreateInsertValue(z, tag, {0u}));
        } else if (pa.mode != CAbiPass::Direct) {
            llvm::Value* ptr = wrapper->getArg(arg_idx++);
            call_args.push_back(builder_.CreateAlignedLoad(orig_ty, ptr, llvm::Align(pa.layout.align)));
        } else if (pa.pieces.empty()) {
            call_args.push_back(llvm::Constant::getNullValue(orig_ty->isVoidTy() ? i8_ty : orig_ty));
        } else if (pa.pieces.size() == 1u && pa.pieces[0].llvm_ty == orig_ty) {
            call_args.push_back(wrapper->getArg(arg_idx++));
        } else {
            uint64_t buf_sz = pa.layout.size;
            for (const auto& pc : pa.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
            uint64_t al = std::max<uint64_t>(8u, pa.layout.align);
            llvm::Value* slot = create_entry_alloca(wctx, llvm::ArrayType::get(i8_ty, buf_sz), al, "cabi.unpack");
            for (const auto& pc : pa.pieces) {
                llvm::Value* paddr = (pc.offset == 0u)
                                         ? slot
                                         : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc.offset));
                builder_.CreateAlignedStore(wrapper->getArg(arg_idx++), paddr, llvm::Align(1));
            }
            call_args.push_back(builder_.CreateAlignedLoad(orig_ty, slot, llvm::Align(pa.layout.align)));
        }
    }

    auto* res = builder_.CreateCall(target, call_args);
    if (ret_abi.mode == CAbiPass::Sret) {
        builder_.CreateAlignedStore(res, sret_ptr, llvm::Align(ret_abi.layout.align));
        builder_.CreateRetVoid();
    } else if (types_.is_void(fd.ret_type) || ret_abi.pieces.empty()) {
        builder_.CreateRetVoid();
    } else if (ret_abi.is_text) {
        llvm::Value* p = nullptr;
        if (!emit_string_address(wctx, {res, fd.ret_type, 0}, p, err)) return false;
        builder_.CreateRet(p);
    } else if (ret_abi.enum_tag_ty) {
        llvm::Value* tag = builder_.CreateExtractValue(res, {0u});
        if (tag->getType() != wrapper->getReturnType()) {
            tag = builder_.CreateIntCast(tag, wrapper->getReturnType(), false);
        }
        builder_.CreateRet(tag);
    } else if (wrapper->getReturnType() == res->getType()) {
        builder_.CreateRet(res);
    } else {
        uint64_t buf_sz = ret_abi.layout.size;
        for (const auto& pc : ret_abi.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
        uint64_t al = std::max<uint64_t>(8u, ret_abi.layout.align);
        llvm::Value* slot = create_entry_alloca(wctx, llvm::ArrayType::get(i8_ty, buf_sz), al, "cabi.retpack");
        builder_.CreateAlignedStore(res, slot, llvm::Align(ret_abi.layout.align));
        if (ret_abi.pieces.size() == 1u) {
            const auto& pc = ret_abi.pieces[0];
            llvm::Value* paddr = (pc.offset == 0u)
                                     ? slot
                                     : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc.offset));
            builder_.CreateRet(builder_.CreateAlignedLoad(pc.llvm_ty, paddr, llvm::Align(1)));
        } else {
            llvm::Value* comb = llvm::Constant::getNullValue(wrapper->getReturnType());
            for (size_t pi = 0; pi < ret_abi.pieces.size(); ++pi) {
                const auto& pc = ret_abi.pieces[pi];
                llvm::Value* paddr = (pc.offset == 0u)
                                         ? slot
                                         : builder_.CreateInBoundsGEP(i8_ty, slot, llvm::ConstantInt::get(i64_ty, pc.offset));
                llvm::Value* pv = builder_.CreateAlignedLoad(pc.llvm_ty, paddr, llvm::Align(1));
                comb = builder_.CreateInsertValue(comb, pv, {static_cast<unsigned>(pi)});
            }
            builder_.CreateRet(comb);
        }
    }

    builder_.restoreIP(saved_ip);
    return true;
}

bool PirLowerer::eval_val(FnCtx& fctx, uint32_t val_or_inst_id, PirVal& out, std::string& err) {
    if (val_or_inst_id == CBPIR_NONE) {
        out = {nullptr, CBPIR_NONE, 0};
        return true;
    }
    // Check already-materialized SSA values first.
    if (val_or_inst_id < fctx.ssa_vals.size() && fctx.ssa_vals[val_or_inst_id]) {
        out = {fctx.ssa_vals[val_or_inst_id], fctx.ssa_types[val_or_inst_id], 0};
        return true;
    }
    uint32_t inst_local = val_or_inst_id;
    if (val_or_inst_id < fctx.result_to_inst.size() && fctx.result_to_inst[val_or_inst_id] != CBPIR_NONE) {
        inst_local = fctx.result_to_inst[val_or_inst_id];
        if (inst_local < fctx.ssa_vals.size() && fctx.ssa_vals[inst_local]) {
            out = {fctx.ssa_vals[inst_local], fctx.ssa_types[inst_local], 0};
            return true;
        }
    }
    if (inst_local >= fctx.pod->insts_len) {
        err = "cbpir: operand inst/value id " + std::to_string(val_or_inst_id) +
              " out of bounds (insts_len=" + std::to_string(fctx.pod->insts_len) +
              ", op=" + std::to_string(fctx.cur_opcode) +
              ", at=" + std::to_string(fctx.cur_inst_local) + ") in fn " +
              std::string(fctx.fn ? fctx.fn->getName() : "<null>");
        return false;
    }
    return lower_stmt_or_expr(fctx, inst_local, /*as_stmt=*/false, out, err);
}

bool PirLowerer::lower_stmt_or_expr(FnCtx& fctx, uint32_t inst_local, bool as_stmt,
                                    PirVal& out, std::string& err) {
    if (is_block_terminated()) {
        out = {};
        return true;
    }
    if (inst_local >= fctx.pod->insts_len) {
        err = "cbpir: instruction index " + std::to_string(inst_local) + " out of bounds (insts_len=" +
              std::to_string(fctx.pod->insts_len) + ") in fn " +
              std::string(fctx.fn ? fctx.fn->getName() : "<null>");
        return false;
    }
    const auto& ins = view_.insts[fctx.pod->insts_start + inst_local];
    const uint16_t prev_op = fctx.cur_opcode;
    const uint32_t prev_loc = fctx.cur_inst_local;
    fctx.cur_opcode = ins.opcode;
    fctx.cur_inst_local = inst_local;
    struct OpcodeGuard {
        FnCtx& ctx; uint16_t op; uint32_t loc;
        ~OpcodeGuard() { ctx.cur_opcode = op; ctx.cur_inst_local = loc; }
    } op_guard{fctx, prev_op, prev_loc};
    dwarf_.set_span_location(builder_, fctx.sp, fctx.fn_file_id, *fctx.pod, ins.span_id);

    auto record_ssa = [&](const PirVal& v) {
        out = v;
        if (as_stmt || fctx.is_raw_ssa) {
            if (inst_local < fctx.ssa_vals.size() && v.v) {
                fctx.ssa_vals[inst_local] = v.v;
                fctx.ssa_types[inst_local] = v.type_id;
            }
        }
    };

    switch (ins.opcode) {
    case CBPIR_OP_NOP:
    case CBPIR_OP_BLOCK:
    case CBPIR_OP_VOID_VAL:
        out = {nullptr, CBPIR_NONE, 0};
        return true;


    case CBPIR_OP_VAR: {
        PirPlace pl{};
        if (!find_local(fctx, ins.op0, pl)) {
            auto tit = tls_by_sym_.find(ins.op0);
            if (tit != tls_by_sym_.end()) {
                pl = tit->second;
            } else {
                const auto& fd = view_.funcs[fctx.fn_id];
                for (uint32_t pi = 0; pi < fd.params_len && pi < fctx.param_vals.size(); ++pi) {
                    const auto& p = view_.fields[fd.params_start + pi];
                    if (p.name_sym == ins.op0) {
                        record_ssa({fctx.param_vals[pi], p.type_id, 0});
                        return true;
                    }
                }
                err = "cbpir: unknown local variable '" + std::string(view_.sym_str(ins.op0)) + "'";
                return false;
            }
        }
        llvm::Type* ty = types_.get_type(pl.type_id, err);
        if (!ty || ty->isVoidTy()) { out = {}; return true; }
        auto* ld = builder_.CreateAlignedLoad(ty, pl.ptr, llvm::Align(pl.align));
        attach_nonnull_if_ref(ld, pl.type_id);
        if (fctx.stack_slots.count(pl.ptr)) attach_stack_md(ld, pl.ptr);
        record_ssa({ld, pl.type_id, 0});
        return true;
    }

    case CBPIR_OP_LET: {
        PirVal init{};
        if (!eval_val(fctx, ins.op1, init, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        uint32_t bind_tid = (ins.op2 != CBPIR_NONE) ? ins.op2 : init.type_id;
        if (!bind_local(fctx, ins.op0, bind_tid, init, err)) return false;
        out = {};
        return true;
    }

    case CBPIR_OP_SET: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        if (targs.size() < 2u) { err = "cbpir: SET requires 2 args"; return false; }
        PirPlace pl{};
        if (targs[0].tag == CBPIR_XTAG_SYM || targs[0].tag == CBPIR_XTAG_BINDING) {
            if (!find_local(fctx, targs[0].payload, pl)) {
                auto tit = tls_by_sym_.find(targs[0].payload);
                if (tit != tls_by_sym_.end()) {
                    pl = tit->second;
                } else {
                    err = "cbpir: SET target local not found: " + std::string(view_.sym_str(targs[0].payload));
                    return false;
                }
            }
        } else {
            if (!eval_place(fctx, targs[0].payload, pl, err)) return false;
        }
        PirVal rhs{};
        if (!eval_val(fctx, targs[1].payload, rhs, err)) return false;
        if (is_block_terminated()) { out = {}; return true; }
        PirVal coerced{};
        if (!coerce_val(fctx, rhs, pl.type_id, coerced, err)) return false;
        auto* st = builder_.CreateAlignedStore(coerced.v, pl.ptr, llvm::Align(pl.align));
        if (fctx.stack_slots.count(pl.ptr)) attach_stack_md(st, pl.ptr);
        out = {};
        return true;
    }

    case CBPIR_OP_UPDATE: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        size_t idx = (targs.size() >= 3u && targs[0].tag == CBPIR_XTAG_SYM) ? 1u : 0u;
        if (targs.size() < idx + 2u) { err = "cbpir: UPDATE requires place and rhs"; return false; }
        PirPlace pl{};
        if (targs[idx].tag == CBPIR_XTAG_SYM || targs[idx].tag == CBPIR_XTAG_BINDING) {
            if (!find_local(fctx, targs[idx].payload, pl)) {
                err = "cbpir: UPDATE target not found: " + std::string(view_.sym_str(targs[idx].payload));
                return false;
            }
        } else {
            if (!eval_place(fctx, targs[idx].payload, pl, err)) return false;
        }
        llvm::Type* pty = types_.get_type(pl.type_id, err);
        auto* cur_ld = builder_.CreateAlignedLoad(pty, pl.ptr, llvm::Align(pl.align));
        PirVal lhs{cur_ld, pl.type_id, 0};
        PirVal rhs{};
        if (!eval_val(fctx, targs[idx + 1u].payload, rhs, err)) return false;
        uint16_t bin_op = CBPIR_OP_ADD;
        switch (ins.op2) {
        case CBPIR_UPD_ADD: bin_op = CBPIR_OP_ADD; break;
        case CBPIR_UPD_SUB: bin_op = CBPIR_OP_SUB; break;
        case CBPIR_UPD_MUL: bin_op = CBPIR_OP_MUL; break;
        case CBPIR_UPD_DIV: bin_op = CBPIR_OP_DIV; break;
        case CBPIR_UPD_REM: bin_op = CBPIR_OP_REM; break;
        case CBPIR_UPD_AND: bin_op = CBPIR_OP_BIT_AND; break;
        case CBPIR_UPD_OR:  bin_op = CBPIR_OP_BIT_OR; break;
        case CBPIR_UPD_XOR: bin_op = CBPIR_OP_BIT_XOR; break;
        case CBPIR_UPD_SHL: bin_op = CBPIR_OP_SHL; break;
        case CBPIR_UPD_SHR: bin_op = CBPIR_OP_SHR; break;
        default: break;
        }
        CbpirInst bin = ins;
        bin.opcode = bin_op;
        bin.type_id = pl.type_id;
        PirVal updated{};
        if (!emit_binary(fctx, bin, lhs, rhs, updated, err)) return false;
        auto* st = builder_.CreateAlignedStore(updated.v, pl.ptr, llvm::Align(pl.align));
        if (fctx.stack_slots.count(pl.ptr)) attach_stack_md(st, pl.ptr);
        out = {};
        return true;
    }

    case CBPIR_OP_EXPR_STMT: {
        std::vector<TaggedArg> targs;
        if (!parse_tagged_args(ins.op0, ins.op1, targs, err)) return false;
        for (const auto& a : targs) {
            if (a.tag == CBPIR_XTAG_VALUE) {
                PirVal tmp{};
                if (!eval_val(fctx, a.payload, tmp, err)) return false;
            }
        }
        out = {};
        return true;
    }


    default:
        break;
    }

    bool handled = false;
    if (!lower_expr_op(fctx, ins, inst_local, as_stmt, out, handled, err)) return false;
    if (handled) return true;
    if (!lower_agg_op(fctx, ins, inst_local, as_stmt, out, handled, err)) return false;
    if (handled) return true;
    if (!lower_control_op(fctx, ins, inst_local, as_stmt, out, handled, err)) return false;
    if (handled) return true;
    if (!lower_rt_op(fctx, ins, inst_local, as_stmt, out, handled, err)) return false;
    if (handled) return true;

    err = "cbpir: unsupported instruction opcode " + std::to_string(ins.opcode);
    return false;
}

bool PirLowerer::lower_structured_block(FnCtx& fctx, uint32_t blk_local, PirVal* out_tail,
                                        std::string& err) {
    if (blk_local >= fctx.pod->blocks_len) {
        err = "cbpir: block index " + std::to_string(blk_local) + " out of bounds (blocks_len=" +
              std::to_string(fctx.pod->blocks_len) + ") in fn " +
              std::string(fctx.fn ? fctx.fn->getName() : "<null>");
        return false;
    }
    const auto& blk = view_.blocks[fctx.pod->blocks_start + blk_local];
    const size_t saved_locals = fctx.locals.size();
    const size_t saved_cleanups = fctx.cleanups.size();

    for (uint32_t i = 0; i < blk.insts_len; ++i) {
        if (is_block_terminated()) break;
        uint32_t inst_local = view_.extra_u32[blk.insts_start + i];
        PirVal tmp{};
        if (!lower_stmt_or_expr(fctx, inst_local, /*as_stmt=*/true, tmp, err)) return false;
    }

    if (!is_block_terminated() && blk.tail_inst != CBPIR_NONE) {
        PirVal tail_val{};
        if (!eval_val(fctx, blk.tail_inst, tail_val, err)) return false;
        if (out_tail) *out_tail = tail_val;
    }
    if (!is_block_terminated()) {
        if (!emit_cleanups_to(fctx, saved_cleanups, err)) return false;
    }
    fctx.cleanups.resize(saved_cleanups);
    fctx.locals.resize(saved_locals);
    return true;
}

bool PirLowerer::lower_pod(uint32_t fn_id, const CbpirPod& pod, std::string& err) {
    llvm::Function* fn = funcs_[fn_id];
    if (!fn->empty()) return true;
    const auto& fd = view_.funcs[fn_id];
    std::string_view logical_name = view_.sym_str(fd.name_sym);

    FnCtx fctx;
    fctx.fn_id = fn_id;
    fctx.pod = &pod;
    fctx.fn = fn;
    fctx.is_dps_sret = fn_is_dps_sret_[fn_id];
    fctx.is_compact_result = fn_is_compact_res_[fn_id];
    fctx.shield_cleanup = !config_.is_wasm;
    fctx.ssa_vals.assign(pod.insts_len, nullptr);
    fctx.ssa_types.assign(pod.insts_len, CBPIR_NONE);

    // Map result_id -> inst_local and detect raw SSA CFG vs structured PIR pod.
    uint32_t max_res = pod.insts_len;
    bool has_ssa_ctrl = false;
    for (uint32_t i = 0; i < pod.insts_len; ++i) {
        const auto& ins = view_.insts[pod.insts_start + i];
        if (ins.result_id != CBPIR_NONE && ins.result_id >= max_res) max_res = ins.result_id + 1u;
        if (ins.opcode == CBPIR_OP_PHI || ins.opcode == CBPIR_OP_JUMP ||
            ins.opcode == CBPIR_OP_PARAM || ins.opcode == CBPIR_OP_BLOCK) {
            has_ssa_ctrl = true;
        }
    }
    fctx.is_raw_ssa = has_ssa_ctrl;
    fctx.result_to_inst.assign(max_res, CBPIR_NONE);
    for (uint32_t i = 0; i < pod.insts_len; ++i) {
        const auto& ins = view_.insts[pod.insts_start + i];
        if (ins.result_id != CBPIR_NONE) {
            fctx.result_to_inst[ins.result_id] = i;
        }
    }

    // DWARF subprogram setup
    uint32_t fn_line = 1u;
    if (fd.decl_span != CBPIR_NONE && fd.decl_span < view_.span_scope_count) {
        const auto spn = view_.span_at(fd.decl_span);
        fn_line = spn.line > 0u ? spn.line : 1u;
        fctx.fn_file_id = spn.file_id;
    } else if (pod.decl_span_id != CBPIR_NONE) {
        uint32_t abs_s = pod.spans_start + pod.decl_span_id;
        if (abs_s < view_.span_scope_count) {
            const auto spn = view_.span_at(abs_s);
            fn_line = spn.line > 0u ? spn.line : 1u;
            fctx.fn_file_id = spn.file_id;
        }
    }
    fctx.sp = dwarf_.create_subprogram(fn, logical_name, fn->getName(), fctx.fn_file_id, fn_line, false);

    // Entry block
    fctx.entry_bb = llvm::BasicBlock::Create(ctx_, "entry", fn);
    builder_.SetInsertPoint(fctx.entry_bb);
    dwarf_.set_location(builder_, fctx.sp, fctx.fn_file_id, fn_line, 1u, fctx.fn_file_id);

    // Bind parameters
    unsigned arg_offset = 0u;
    if (fctx.is_dps_sret) {
        fctx.dps_out_ptr = fn->getArg(0);
        fctx.dps_out_ptr->setName("__dps.out");
        arg_offset = 1u;
    }
    const bool borrowed = (fd.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u;
    fctx.param_vals.reserve(fd.params_len);
    fctx.param_types.reserve(fd.params_len);
    for (uint32_t pi = 0; pi < fd.params_len; ++pi) {
        const auto& p = view_.fields[fd.params_start + pi];
        llvm::Argument* arg = fn->getArg(arg_offset + pi);
        std::string_view pname = view_.sym_str(p.name_sym);
        if (!pname.empty()) {
            arg->setName(std::string(pname) + "." + std::to_string(pi));
        }
        fctx.param_vals.push_back(arg);
        fctx.param_types.push_back(p.type_id);
        if (!fctx.is_raw_ssa && p.name_sym != CBPIR_NONE) {
            const bool is_mut_param = (pi == 0u && borrowed) || (p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u;
            if (is_mut_param) {
                PirTypeLayout pl{};
                if (!types_.get_layout(p.type_id, pl, err)) return false;
                fctx.locals.push_back({p.name_sym, p.type_id, arg, std::max<uint64_t>(1u, pl.align)});
            } else {
                if (!bind_local(fctx, p.name_sym, p.type_id, {arg, p.type_id, 0}, err)) return false;
            }
        }
    }

    // Optional bench profile hook
    if (config_.bench_profile() && (fd.flags & CBPIR_FN_MAY_SUSPEND) == 0u) {
        auto* enter = get_runtime_fn("keel_bench_profile_enter", llvm::Type::getInt64Ty(ctx_), {});
        fctx.profile_start = builder_.CreateCall(enter, {});
    }

    if (pod.blocks_len == 0u) {
        PirVal zero{make_zero_value(fd.ret_type, err), fd.ret_type, 0};
        if (!err.empty()) return false;
        return emit_return(fctx, zero, false, err);
    }

    if (fctx.is_raw_ssa) {
        // Create 1:1 LLVM BasicBlocks for every CbpirBlock in this pod.
        fctx.cfg_bbs.resize(pod.blocks_len, nullptr);
        for (uint32_t bi = 0; bi < pod.blocks_len; ++bi) {
            if (bi == pod.entry_block) {
                fctx.cfg_bbs[bi] = llvm::BasicBlock::Create(ctx_, "bb.0", fn);
            } else {
                fctx.cfg_bbs[bi] = llvm::BasicBlock::Create(ctx_, "bb." + std::to_string(bi), fn);
            }
        }
        builder_.CreateBr(fctx.cfg_bbs[pod.entry_block]);

        for (uint32_t bi = 0; bi < pod.blocks_len; ++bi) {
            builder_.SetInsertPoint(fctx.cfg_bbs[bi]);
            const auto& blk = view_.blocks[pod.blocks_start + bi];
            for (uint32_t ii = 0; ii < blk.insts_len; ++ii) {
                if (is_block_terminated()) break;
                uint32_t inst_local = view_.extra_u32[blk.insts_start + ii];
                PirVal tmp{};
                if (!lower_stmt_or_expr(fctx, inst_local, /*as_stmt=*/true, tmp, err)) return false;
            }
            if (!is_block_terminated()) {
                PirVal zero{make_zero_value(fd.ret_type, err), fd.ret_type, 0};
                if (!err.empty()) return false;
                if (!emit_return(fctx, zero, false, err)) return false;
            }
        }

        // Resolve deferred PHI incoming edges.
        for (const auto& pp : fctx.pending_phis) {
            if (static_cast<size_t>(pp.extra_start) + static_cast<size_t>(pp.extra_len) > view_.extra_u32_count) {
                err = "cbpir: PHI incoming list out of bounds";
                return false;
            }
            for (uint32_t i = 0; i + 1u < pp.extra_len; i += 2u) {
                uint32_t pred_blk = view_.extra_u32[pp.extra_start + i];
                uint32_t val_id = view_.extra_u32[pp.extra_start + i + 1u];
                if (pred_blk >= fctx.cfg_bbs.size()) {
                    err = "cbpir: PHI predecessor block out of bounds";
                    return false;
                }
                llvm::Value* iv = nullptr;
                if (val_id < fctx.ssa_vals.size() && fctx.ssa_vals[val_id]) {
                    iv = fctx.ssa_vals[val_id];
                } else if (val_id < fctx.result_to_inst.size() &&
                           fctx.result_to_inst[val_id] < fctx.ssa_vals.size()) {
                    iv = fctx.ssa_vals[fctx.result_to_inst[val_id]];
                }
                if (!iv) iv = llvm::Constant::getNullValue(pp.phi->getType());
                pp.phi->addIncoming(iv, fctx.cfg_bbs[pred_blk]);
            }
        }
    } else {
        // Structured PIR pod: start from entry_block (typically 0).
        if (!lower_structured_block(fctx, pod.entry_block, nullptr, err)) return false;
        if (!is_block_terminated()) {
            PirVal zero{make_zero_value(fd.ret_type, err), fd.ret_type, 0};
            if (!err.empty()) return false;
            if (!emit_return(fctx, zero, /*run_cleanups=*/true, err)) return false;
        }
    }

    builder_.SetCurrentDebugLocation(llvm::DebugLoc());
    return true;
}

bool PirLowerer::lower_all_pods(std::string& err) {
    for (uint32_t pi = 0; pi < view_.pod_count; ++pi) {
        const auto& pod = view_.pods[pi];
        if (!fn_is_defined_[pod.fn_id] || !funcs_[pod.fn_id]) continue;
        if (view_.funcs[pod.fn_id].pod_index != pi) continue;
        if (!lower_pod(pod.fn_id, pod, err)) return false;
        if (view_.funcs[pod.fn_id].export_sym != CBPIR_NONE) {
            if (!emit_export_wrapper(pod.fn_id, err)) return false;
        }
    }
    return true;
}

bool PirLowerer::emit_entry_wrapper(std::string& err) {
    if (!config_.entry() || config_.is_wasm) return true;
    uint32_t entry_id = view_.header->entry_fn_id;
    if (entry_id == CBPIR_NONE) {
        for (uint32_t i = 0; i < view_.func_count; ++i) {
            if (view_.sym_str(view_.funcs[i].name_sym) == "main" &&
                (view_.funcs[i].flags & CBPIR_FN_EXTERN) == 0u) {
                entry_id = i;
                break;
            }
        }
    }
    if (entry_id == CBPIR_NONE || entry_id >= funcs_.size() || !funcs_[entry_id]) return true;
    const auto& ef = view_.funcs[entry_id];
    llvm::Function* entry_fn = funcs_[entry_id];
    if (mod_.getFunction("main")) return true;

    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);
    auto* void_ty = llvm::Type::getVoidTy(ctx_);
    auto* set_args = get_runtime_fn("keel_rt_set_args", void_ty, {i32_ty, types_.ptr_type()});
    auto* boot = get_runtime_fn("keel_rt_domain_boot", void_ty, {});
    auto* shutdown = get_runtime_fn("keel_rt_domain_shutdown", void_ty, {});

    auto* main_ft = llvm::FunctionType::get(i32_ty, {i32_ty, types_.ptr_type()}, false);
    auto* main_fn = llvm::Function::Create(main_ft, llvm::GlobalValue::ExternalLinkage, "main", mod_);
    main_fn->addFnAttr(llvm::Attribute::NoUnwind);
    main_fn->getArg(0)->setName("argc");
    main_fn->getArg(1)->setName("argv");

    llvm::DISubprogram* sp = nullptr;
    if (dwarf_.enabled() && config_.optimized) {
        sp = dwarf_.create_subprogram(main_fn, "main", "main", 0u, 1u, /*artificial=*/true);
    }

    auto* bb = llvm::BasicBlock::Create(ctx_, "entry", main_fn);
    builder_.SetInsertPoint(bb);
    if (sp) dwarf_.set_location(builder_, sp, 0u, 1u, 1u, 0u);

    builder_.CreateCall(set_args, {main_fn->getArg(0), main_fn->getArg(1)});
    builder_.CreateCall(boot, {});
    llvm::CallInst* status = builder_.CreateCall(entry_fn, {});
    builder_.CreateCall(shutdown, {});

    if (entry_fn->getReturnType()->isIntegerTy(64)) {
        auto* exit_code = builder_.CreateTrunc(status, i32_ty, "exit");
        builder_.CreateRet(exit_code);
    } else if (entry_fn->getReturnType()->isIntegerTy(32)) {
        builder_.CreateRet(status);
    } else {
        (void)ef;
        builder_.CreateRet(llvm::ConstantInt::get(i32_ty, 0));
    }
    builder_.SetCurrentDebugLocation(llvm::DebugLoc());
    (void)err;
    return true;
}

bool PirLowerer::run(std::string& err) {
    if (!validate_tables(err)) return false;
    init_memory_metadata();
    if (!types_.define_named_types(err)) return false;
    if (!predeclare_functions(err)) return false;
    if (!emit_globals(err)) return false;
    if (!types_.emit_debug_type_metadata(err)) return false;
    if (!lower_all_pods(err)) return false;
    if (!emit_entry_wrapper(err)) return false;
    dwarf_.finalize();
    return true;
}

bool lower_cbpir_to_module(const cbpir::CbpirView& view, const PirLowerConfig& config,
                           llvm::LLVMContext& ctx, llvm::Module& mod, std::string& err) {
    PirLowerer lowerer(view, config, ctx, mod);
    return lowerer.run(err);
}

} // namespace keel::pir
