// verify_cmd: python3 -B scripts/check_cpp_loc_guard.py && cmake --build build --target kova_llvm_bridge kova_llvm_bridge_abi_tests && ctest --test-dir build -R '^kova_llvm_bridge_abi_tests$' --output-on-failure
#include "pir_lower_internal.h"

#include <llvm/ADT/ArrayRef.h>
#include <llvm/ADT/SCCIterator.h>
#include <llvm/Analysis/CaptureTracking.h>
#include <llvm/IR/Attributes.h>
#include <llvm/IR/BasicBlock.h>
#include <llvm/IR/Constants.h>
#include <llvm/IR/DataLayout.h>
#include <llvm/IR/DerivedTypes.h>
#include <llvm/IR/Dominators.h>
#include <llvm/IR/Function.h>
#include <llvm/IR/GlobalVariable.h>
#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/InlineAsm.h>
#include <llvm/IR/Instructions.h>
#include <llvm/IR/IntrinsicInst.h>
#include <llvm/IR/Intrinsics.h>
#include <llvm/IR/MDBuilder.h>
#include <llvm/IR/Metadata.h>
#include <llvm/Support/Alignment.h>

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

namespace kova::pir {

using namespace kova::cbpir;

// Consume the private annotations from the K1 anchor pass before verification.
void apply_kpgo(llvm::Module& module) {
    llvm::MDBuilder md(module.getContext());
    auto word = [](llvm::MDNode* node, unsigned i) -> uint32_t {
        auto* n = llvm::mdconst::dyn_extract_or_null<llvm::ConstantInt>(node->getOperand(i));
        return n && n->getBitWidth() == 32 ? n->getZExtValue() : 0;
    };
    for (auto& fn : module) {
        if (auto* hint = fn.getMetadata("kova.pgo")) {
            auto flag = hint->getNumOperands() == 1 ? word(hint, 0) : 0;
            fn.setMetadata("kova.pgo", nullptr);
            if (flag == CBPIR_FN_HOT && !fn.hasFnAttribute(llvm::Attribute::Cold))
                fn.addFnAttr(llvm::Attribute::Hot);
            if (flag == CBPIR_FN_COLD && !fn.hasFnAttribute(llvm::Attribute::Hot))
                fn.addFnAttr(llvm::Attribute::Cold);
        }
        for (auto& block : fn) {
            auto* br = llvm::dyn_cast_or_null<llvm::BranchInst>(block.getTerminator());
            if (!br || !br->isConditional()) continue;
            auto* hint = br->getMetadata("kova.pgo");
            if (!hint || hint->getNumOperands() != 2) continue;
            auto yes = word(hint, 0), no = word(hint, 1);
            br->setMetadata("kova.pgo", nullptr);
            if (yes || no) br->setMetadata(llvm::LLVMContext::MD_prof, md.createBranchWeights(yes, no));
        }
    }
    // Stable within each tier, including the single-CGU and IR dump paths.
    auto tier = [](const llvm::Function& fn) {
        if (fn.hasFnAttribute(llvm::Attribute::Hot)) return 0;
        return fn.hasFnAttribute(llvm::Attribute::Cold) ? 2 : 1;
    };
    module.getFunctionList().sort([&](const auto& a, const auto& b) { return tier(a) < tier(b); });
}

namespace {

const llvm::Value* strip_ptr_base(const llvm::Value* p) noexcept {
    while (p) {
        if (auto* gep = llvm::dyn_cast<llvm::GetElementPtrInst>(p)) {
            p = gep->getPointerOperand();
        } else if (auto* bc = llvm::dyn_cast<llvm::BitCastInst>(p)) {
            p = bc->getOperand(0);
        } else if (auto* asc = llvm::dyn_cast<llvm::AddrSpaceCastInst>(p)) {
            p = asc->getOperand(0);
        } else if (auto* ce = llvm::dyn_cast<llvm::ConstantExpr>(p)) {
            if (ce->isCast() || ce->getOpcode() == llvm::Instruction::GetElementPtr) {
                p = ce->getOperand(0);
            } else {
                break;
            }
        } else {
            break;
        }
    }
    return p;
}

bool are_provably_disjoint_ptrs(const llvm::Value* a, const llvm::Value* b) noexcept {
    const llvm::Value* ba = strip_ptr_base(a);
    const llvm::Value* bb = strip_ptr_base(b);
    if (!ba || !bb || ba == bb) return false;
    const bool a_alloca = llvm::isa<llvm::AllocaInst>(ba);
    const bool b_alloca = llvm::isa<llvm::AllocaInst>(bb);
    if (a_alloca && b_alloca) return true;
    if (a_alloca) {
        if (auto* arg = llvm::dyn_cast<llvm::Argument>(bb); arg && arg->hasNoAliasAttr()) return true;
    }
    if (b_alloca) {
        if (auto* arg = llvm::dyn_cast<llvm::Argument>(ba); arg && arg->hasNoAliasAttr()) return true;
    }
    return false;
}

bool is_safe_load_to_point(llvm::LoadInst* ld, llvm::BasicBlock* cur_bb,
                           llvm::BasicBlock::iterator cur_it) noexcept {
    if (!ld || ld->isVolatile() || ld->isAtomic()) return false;
    if (ld->getParent() != cur_bb) return false;
    const llvm::Value* ld_base = strip_ptr_base(ld->getPointerOperand());
    const bool ld_is_alloca = llvm::isa<llvm::AllocaInst>(ld_base);
    auto it = std::next(ld->getIterator());
    for (; it != cur_it; ++it) {
        const llvm::Instruction& inst = *it;
        if (!inst.mayWriteToMemory()) continue;
        if (ld_is_alloca) {
            if (auto* st = llvm::dyn_cast<llvm::StoreInst>(&inst)) {
                const llvm::Value* dst_base = strip_ptr_base(st->getPointerOperand());
                if (llvm::isa<llvm::AllocaInst>(dst_base) && dst_base != ld_base) continue;
            } else if (auto* mi = llvm::dyn_cast<llvm::MemIntrinsic>(&inst)) {
                const llvm::Value* dst_base = strip_ptr_base(mi->getRawDest());
                if (llvm::isa<llvm::AllocaInst>(dst_base) && dst_base != ld_base) continue;
            }
        }
        return false;
    }
    return true;
}

llvm::AllocaInst* create_fn_entry_alloca(llvm::Function* fn, llvm::Type* ty, uint64_t align,
                                         const llvm::Twine& name) {
    llvm::BasicBlock& entry = fn->getEntryBlock();
    llvm::IRBuilder<> eb(&entry, entry.getFirstInsertionPt());
    auto* al = eb.CreateAlloca(ty, nullptr, name);
    al->setAlignment(llvm::Align(std::max<uint64_t>(1u, align)));
    return al;
}

llvm::Align compute_aggregate_field_align(const llvm::DataLayout& dl,
                                          llvm::Type* agg_ty,
                                          llvm::Type* field_ty,
                                          llvm::ArrayRef<llvm::Value*> gep_indices,
                                          llvm::Align base_align) {
    if (!agg_ty || !field_ty || !agg_ty->isSized() || !field_ty->isSized() || gep_indices.empty()) {
        return llvm::Align(1);
    }

    llvm::Type* cur_ty = agg_ty;
    for (size_t i = 0; i < gep_indices.size(); ++i) {
        auto* ci = llvm::dyn_cast_or_null<llvm::ConstantInt>(gep_indices[i]);
        if (!ci || ci->isNegative() || ci->getValue().getActiveBits() > 64u) {
            return llvm::Align(1);
        }
        const uint64_t idx_val = ci->getZExtValue();
        if (i == 0u) {
            if (dl.getTypeAllocSize(cur_ty).isScalable()) {
                return llvm::Align(1);
            }
            continue;
        }
        if (auto* st = llvm::dyn_cast<llvm::StructType>(cur_ty)) {
            if (idx_val >= st->getNumElements()) {
                return llvm::Align(1);
            }
            cur_ty = st->getElementType(static_cast<unsigned>(idx_val));
        } else if (auto* at = llvm::dyn_cast<llvm::ArrayType>(cur_ty)) {
            if (idx_val >= at->getNumElements()) {
                return llvm::Align(1);
            }
            cur_ty = at->getElementType();
        } else {
            return llvm::Align(1);
        }
        if (!cur_ty || !cur_ty->isSized() || dl.getTypeAllocSize(cur_ty).isScalable()) {
            return llvm::Align(1);
        }
    }

    if (cur_ty != field_ty) {
        return llvm::Align(1);
    }

    const int64_t byte_offset = dl.getIndexedOffsetInType(agg_ty, gep_indices);
    if (byte_offset < 0) {
        return llvm::Align(1);
    }

    const llvm::Align offset_guaranteed =
        llvm::commonAlignment(base_align, static_cast<uint64_t>(byte_offset));
    const llvm::Align field_abi_align = dl.getABITypeAlign(field_ty);
    return std::min(offset_guaranteed, field_abi_align);
}

} // namespace

bool PirLowerer::is_large_agg_type(llvm::Type* ty) const noexcept {
    if (!ty || !ty->isAggregateType()) return false;
    return mod_.getDataLayout().getTypeAllocSize(ty).getFixedValue() > kLargeAggThreshold;
}

void PirLowerer::emit_store_val(FnCtx& fctx, llvm::Value* val, llvm::Value* dst_ptr, uint64_t dst_align) {
    if (!val || !dst_ptr) return;
    if (llvm::isa<llvm::UndefValue>(val)) return;
    const uint64_t eff_align = std::max<uint64_t>(1u, dst_align);
    llvm::Type* vty = val->getType();
    if (is_large_agg_type(vty)) {
        const uint64_t sz = mod_.getDataLayout().getTypeAllocSize(vty).getFixedValue();
        if (auto* c = llvm::dyn_cast<llvm::Constant>(val); c && c->isNullValue()) {
            builder_.CreateMemSet(dst_ptr, builder_.getInt8(0), sz, llvm::Align(eff_align));
            return;
        }
        if (auto* ld = llvm::dyn_cast<llvm::LoadInst>(val)) {
            if (is_safe_load_to_point(ld, builder_.GetInsertBlock(), builder_.GetInsertPoint())) {
                llvm::Value* src_ptr = ld->getPointerOperand();
                if (src_ptr != dst_ptr) {
                    if (are_provably_disjoint_ptrs(dst_ptr, src_ptr)) {
                        builder_.CreateMemCpy(dst_ptr, llvm::Align(eff_align), src_ptr, ld->getAlign(), sz);
                    } else {
                        builder_.CreateMemMove(dst_ptr, llvm::Align(eff_align), src_ptr, ld->getAlign(), sz);
                    }
                }
                if (ld->use_empty()) ld->eraseFromParent();
                return;
            }
        }
    }
    auto* st = builder_.CreateAlignedStore(val, dst_ptr, llvm::Align(eff_align));
    if (fctx.stack_slots.count(dst_ptr)) attach_stack_md(st, dst_ptr);
}

bool PirLowerer::validate_tables(std::string& err) {
    auto fail = [&](const char* message) {
        err = message;
        return false;
    };
    if (view_.header->entry_fn_id != CBPIR_NONE && view_.header->entry_fn_id >= view_.func_count)
        return fail("cbpir: entry_fn_id out of bounds");
    for (size_t i = 0; i < view_.sym_count; ++i) {
        const auto& s = view_.syms[i];
        if (static_cast<size_t>(s.str_off) + static_cast<size_t>(s.str_len) > view_.strtab_len)
            return fail("cbpir: symbol string slice out of bounds");
    }
    for (size_t i = 0; i < view_.func_count; ++i) {
        const auto& f = view_.funcs[i];
        if (static_cast<size_t>(f.params_start) + static_cast<size_t>(f.params_len) > view_.field_count)
            return fail("cbpir: function params out of bounds");
        if (f.pod_index != CBPIR_NONE && f.pod_index >= view_.pod_count)
            return fail("cbpir: function pod_index out of bounds");
        if (f.tls_dtor_fn != CBPIR_NONE && f.tls_dtor_fn >= view_.func_count)
            return fail("cbpir: function tls_dtor_fn out of bounds");
    }
    for (size_t i = 0; i < view_.global_count; ++i) {
        const auto& g = view_.globals[i];
        if (static_cast<size_t>(g.extra_start) + static_cast<size_t>(g.extra_len) > view_.extra_u32_count)
            return fail("cbpir: global extra_u32 range out of bounds");
    }
    for (size_t i = 0; i < view_.pod_count; ++i) {
        const auto& p = view_.pods[i];
        if (p.fn_id >= view_.func_count)
            return fail("cbpir: pod fn_id out of bounds");
        if (static_cast<size_t>(p.blocks_start) + static_cast<size_t>(p.blocks_len) > view_.block_count)
            return fail("cbpir: pod blocks out of bounds");
        if (static_cast<size_t>(p.insts_start) + static_cast<size_t>(p.insts_len) > view_.inst_count)
            return fail("cbpir: pod insts out of bounds");
        if (p.blocks_len > 0u && p.entry_block >= p.blocks_len)
            return fail("cbpir: pod entry_block out of bounds");
    }
    for (size_t i = 0; i < view_.block_count; ++i) {
        const auto& b = view_.blocks[i];
        if (static_cast<size_t>(b.insts_start) + static_cast<size_t>(b.insts_len) > view_.extra_u32_count)
            return fail("cbpir: block inst list out of bounds");
        if (static_cast<size_t>(b.cleanups_start) + static_cast<size_t>(b.cleanups_len) > view_.extra_u32_count)
            return fail("cbpir: block cleanups list out of bounds");
    }
    for (size_t i = 0; i < view_.inst_count; ++i) {
        if (view_.insts[i].opcode >= CBPIR_OP_COUNT)
            return fail("cbpir: instruction opcode out of range");
    }
    for (uint32_t fid : config_.shard_fns) {
        if (fid == CBPIR_NONE) continue;
        if (fid >= view_.func_count)
            return fail("cbpir: shard_fn_id out of bounds");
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

static bool requires_raw_ssa(const CbpirInst& ins) {
    return ins.opcode == CBPIR_OP_PHI || ins.opcode == CBPIR_OP_JUMP ||
           ins.opcode == CBPIR_OP_PARAM || ins.opcode == CBPIR_OP_BLOCK;
}

bool PirLowerer::is_mut_slice_type(uint32_t type_id) const noexcept {
    const auto* t = types_.raw_type(type_id);
    return t && t->kind == CBPIR_TY_SLICE_MUT;
}

bool PirLowerer::is_exclusive_fn(const CbpirFuncDecl& f) const noexcept {
    std::string_view link_name = view_.sym_str(f.link_sym);
    if (link_name.empty()) link_name = view_.sym_str(f.name_sym);
    if (link_name.find(".$mut") == std::string_view::npos) return true;
    for (uint32_t pi = 0; pi < f.params_len; ++pi) {
        const auto& p = view_.fields[f.params_start + pi];
        uint32_t ptid = p.type_id;
        if ((p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u) {
            const auto* rt = types_.raw_type(ptid);
            if (rt && rt->first != CBPIR_NONE) ptid = rt->first;
        }
        if (!types_.is_integer(ptid) && !types_.is_float(ptid)) return false;
    }
    return true;
}

bool PirLowerer::expands_mut_slice_params(uint32_t fn_id) const noexcept {
    return fn_id < fn_expands_mut_slice_.size() && fn_expands_mut_slice_[fn_id];
}

// Synthetic ABI slots are only used as copy sources or destinations.
static void mark_copy_slot(llvm::Argument* arg, uint64_t size, bool output) {
    using A = llvm::Attribute;
    arg->addAttr(A::getWithCaptureInfo(arg->getContext(), llvm::CaptureInfo::none()));
    if (size) arg->addAttr(A::getWithDereferenceableBytes(arg->getContext(), size));
    if (output && size) arg->addAttr(A::Writable);
}

bool PirLowerer::predeclare_functions(std::string& err) {
    funcs_.assign(view_.func_count, nullptr);
    fn_is_defined_.assign(view_.func_count, false);
    fn_borrow_byref_.assign(view_.func_count, {});
    fn_is_dps_sret_.assign(view_.func_count, false);
    fn_is_compact_res_.assign(view_.func_count, false);
    fn_expands_mut_slice_.assign(view_.func_count, false);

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
    std::vector<bool> fn_in_vtable(view_.func_count, false);
    for (uint32_t gi = 0; gi < view_.global_count; ++gi) {
        const auto& g = view_.globals[gi];
        if (g.kind == CBPIR_GLOBAL_VTABLE &&
            static_cast<size_t>(g.extra_start) + static_cast<size_t>(g.extra_len) <= view_.extra_u32_count) {
            for (uint32_t mi = 0; mi < g.extra_len; ++mi) {
                uint32_t mfn = view_.extra_u32[g.extra_start + mi];
                if (mfn < view_.func_count) {
                    fn_addr_taken[mfn] = true;
                    fn_in_vtable[mfn] = true;
                }
            }
        }
    }

    // Build parent -> $sl_* map and compute intra-package reachability over all pods
    // so unreachable package-local WEAK_ODR helpers are skipped before LLVM lowering.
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
    std::unordered_map<uint32_t, std::vector<uint32_t>> parent_to_sl;
    std::vector<uint32_t> sl_to_parent(view_.func_count, CBPIR_NONE);
    for (uint32_t i = 0; i < view_.func_count; ++i) {
        if ((view_.funcs[i].flags & CBPIR_FN_SL_ENTRY) == 0u) continue;
        std::string_view lname = view_.sym_str(view_.funcs[i].name_sym);
        std::string_view base = strip_sl_suffix(lname);
        if (!base.empty()) {
            auto it = sym_to_fn.find(base);
            if (it != sym_to_fn.end()) {
                parent_to_sl[it->second].push_back(i);
                sl_to_parent[i] = it->second;
            }
        }
    }

    auto is_mono_spec_name = [](std::string_view s) -> bool {
        return s.find("$m$") != std::string_view::npos ||
               s.find("$eff_sync") != std::string_view::npos ||
               s.find("$eff_susp_") != std::string_view::npos;
    };

    auto is_prunable_local = [&](uint32_t fi) -> bool {
        const auto& fd = view_.funcs[fi];
        if ((fd.flags & CBPIR_FN_WEAK_ODR) == 0u) return false;
        if ((fd.flags & (CBPIR_FN_IS_PUB | CBPIR_FN_PACKAGE_ABI | CBPIR_FN_PINNED |
                         CBPIR_FN_EXTERN | CBPIR_FN_IMPORTED |
                         CBPIR_FN_MAY_SUSPEND | CBPIR_FN_SL_ENTRY)) != 0u) {
            return false;
        }
        if (fd.export_sym != CBPIR_NONE) return false;
        if (parent_to_sl.count(fi) > 0u) return false;
        std::string_view ln = view_.sym_str(fd.name_sym);
        if (ln == "main" || ln == "keel_vthread_entry") return false;
        // Non-generic private helpers may be called by downstream packages that
        // monomorphize generic exports from this package, so only non-coro
        // monomorphized package-local specializations ($m$, $eff_sync, $eff_susp_)
        // are strictly internal to this compilation unit.
        return is_mono_spec_name(ln);
    };

    std::vector<bool> fn_reachable(view_.func_count, false);
    std::vector<uint32_t> bfs;
    bfs.reserve(view_.func_count);
    auto enqueue_fn = [&](uint32_t fi) {
        if (fi < view_.func_count && !fn_reachable[fi]) {
            fn_reachable[fi] = true;
            bfs.push_back(fi);
        }
    };
    auto enqueue_sym = [&](uint32_t sym_id) {
        std::string_view s = view_.sym_str(sym_id);
        if (s.empty()) return;
        if (auto it = sym_to_fn.find(s); it != sym_to_fn.end()) enqueue_fn(it->second);
    };
    if (view_.header->entry_fn_id != CBPIR_NONE) enqueue_fn(view_.header->entry_fn_id);
    for (uint32_t i = 0; i < view_.func_count; ++i) {
        if (!is_prunable_local(i)) enqueue_fn(i);
        if (view_.funcs[i].tls_dtor_fn != CBPIR_NONE) enqueue_fn(view_.funcs[i].tls_dtor_fn);
    }
    for (uint32_t gi = 0; gi < view_.global_count; ++gi) {
        const auto& g = view_.globals[gi];
        if (g.kind == CBPIR_GLOBAL_VTABLE &&
            static_cast<size_t>(g.extra_start) + static_cast<size_t>(g.extra_len) <= view_.extra_u32_count) {
            for (uint32_t mi = 0; mi < g.extra_len; ++mi) {
                enqueue_fn(view_.extra_u32[g.extra_start + mi]);
            }
        }
    }
    for (size_t q = 0; q < bfs.size(); ++q) {
        const uint32_t fi = bfs[q];
        if (auto slit = parent_to_sl.find(fi); slit != parent_to_sl.end()) {
            for (uint32_t sl_id : slit->second) enqueue_fn(sl_id);
        }
        const auto& fd = view_.funcs[fi];
        if (fd.pod_index == CBPIR_NONE || fd.pod_index >= view_.pod_count) continue;
        const auto& pod = view_.pods[fd.pod_index];
        for (uint32_t k = 0; k < pod.insts_len; ++k) {
            const auto& ins = view_.insts[pod.insts_start + k];
            switch (ins.opcode) {
            case CBPIR_OP_CALL:
            case CBPIR_OP_CALL_RESOLVED:
            case CBPIR_OP_MUST_TAIL_CALL:
                if ((ins.flags & CBPIR_IF_AUX_A) != 0u) {
                    enqueue_sym(ins.op2);
                } else {
                    enqueue_fn(ins.op2);
                }
                break;
            case CBPIR_OP_CLOSURE:
                if (ins.op0 != CBPIR_NONE && ins.op0 < view_.func_count) enqueue_fn(ins.op0);
                else enqueue_sym(ins.op2);
                break;
            case CBPIR_OP_FN_ADDR:
                if (ins.op0 != CBPIR_NONE && ins.op0 < view_.func_count) enqueue_fn(ins.op0);
                else enqueue_sym(ins.op1);
                break;
            case CBPIR_OP_ADDRESS_OF:
                if (ins.op0 != CBPIR_NONE && ins.op0 < view_.func_count) enqueue_fn(ins.op0);
                else enqueue_sym(ins.op0);
                break;
            case CBPIR_OP_SPAWN_CLOSURE: {
                uint32_t pos = 0u;
                while (pos + 1u < ins.op1 &&
                       static_cast<size_t>(ins.op0) + pos + 1u < view_.extra_u32_count) {
                    uint32_t tag = view_.extra_u32[ins.op0 + pos];
                    if (tag == CBPIR_XTAG_BINDING) { pos += 3u; continue; }
                    if (tag == CBPIR_XTAG_SYM) {
                        uint32_t sid = view_.extra_u32[ins.op0 + pos + 1u];
                        enqueue_sym(sid);
                        std::string s = std::string(view_.sym_str(sid)) + "$sl_init";
                        if (auto it = sym_to_fn.find(s); it != sym_to_fn.end()) enqueue_fn(it->second);
                    }
                    pos += 2u;
                }
                break;
            }
            default:
                break;
            }
        }
    }

    // When sharding was computed on pre-split FuncIds, include every synthesized
    // `$sl_*` entry (`CBPIR_FN_SL_ENTRY`) in the shard that owns its parent function.
    std::unordered_set<uint32_t> expanded_shard_fns;
    if (config_.has_shard) {
        expanded_shard_fns = config_.shard_fns;
        for (uint32_t i = 0; i < view_.func_count; ++i) {
            if ((view_.funcs[i].flags & CBPIR_FN_SL_ENTRY) == 0u) continue;
            if (expanded_shard_fns.count(i) > 0u) continue;
            uint32_t parent_id = sl_to_parent[i];
            if (parent_id != CBPIR_NONE) {
                const auto& pf = view_.funcs[parent_id];
                const bool parent_defined =
                    (pf.flags & (CBPIR_FN_EXTERN | CBPIR_FN_IMPORTED)) == 0u &&
                    pf.pod_index != CBPIR_NONE;
                if (parent_defined) {
                    if (config_.shard_fns.count(parent_id) > 0u) {
                        expanded_shard_fns.insert(i);
                    }
                    continue;
                }
            }
            if (config_.defines_vtables()) {
                expanded_shard_fns.insert(i);
            }
        }
    }

    // Out-of-shard `@inline(always)` functions (including `pub` and `WEAK_ODR`
    // monomorphizations like `Vec.as_slice`, `buffer_slice`, and `std.simd.*`)
    // are intentionally owned by a single CGU shard. When optimizing a sharded
    // build, emit bodies for out-of-shard `@inline(always)` callees reachable
    // from this shard with `available_externally` linkage so LLVM can inline
    // them across CGU boundaries without emitting duplicate definitions.
    std::unordered_set<uint32_t> avail_ext_inline_fns;
    if (config_.has_shard && config_.optimized && !config_.export_only()) {
        auto can_avail_ext_inline = [&](uint32_t fi) -> bool {
            if (fi >= view_.func_count || !fn_reachable[fi]) return false;
            if (expanded_shard_fns.count(fi) > 0u) return false;
            const auto& cand = view_.funcs[fi];
            if ((cand.flags & (CBPIR_FN_EXTERN | CBPIR_FN_IMPORTED | CBPIR_FN_TLS_CELL)) != 0u) return false;
            if (cand.pod_index == CBPIR_NONE || cand.pod_index >= view_.pod_count) return false;
            if ((cand.flags & CBPIR_FN_ALWAYSINLINE) == 0u) return false;
            if ((cand.flags & (CBPIR_FN_NOINLINE | CBPIR_FN_MAY_SUSPEND |
                               CBPIR_FN_SL_ENTRY | CBPIR_FN_NO_SANITIZE)) != 0u) return false;
            if (parent_to_sl.count(fi) > 0u) return false;
            if (cand.export_sym != CBPIR_NONE || uses_c_abi(cand)) return false;
            std::string_view cname = view_.sym_str(cand.name_sym);
            if (starts_with(cname, "$tls.")) return false;
            return true;
        };
        std::vector<uint32_t> inline_bfs;
        inline_bfs.reserve(expanded_shard_fns.size());
        for (uint32_t fi : expanded_shard_fns) {
            if (fi < view_.func_count) inline_bfs.push_back(fi);
        }
        auto maybe_enqueue_inline = [&](uint32_t callee) {
            if (can_avail_ext_inline(callee) && avail_ext_inline_fns.insert(callee).second) {
                inline_bfs.push_back(callee);
            }
        };
        for (size_t q = 0; q < inline_bfs.size(); ++q) {
            const auto& fd = view_.funcs[inline_bfs[q]];
            if (fd.pod_index == CBPIR_NONE || fd.pod_index >= view_.pod_count) continue;
            const auto& pod = view_.pods[fd.pod_index];
            for (uint32_t k = 0; k < pod.insts_len; ++k) {
                const auto& ins = view_.insts[pod.insts_start + k];
                if (ins.opcode != CBPIR_OP_CALL &&
                    ins.opcode != CBPIR_OP_CALL_RESOLVED &&
                    ins.opcode != CBPIR_OP_MUST_TAIL_CALL) {
                    continue;
                }
                if ((ins.flags & CBPIR_IF_AUX_A) != 0u) {
                    std::string_view s = view_.sym_str(ins.op2);
                    if (!s.empty()) {
                        if (auto it = sym_to_fn.find(s); it != sym_to_fn.end()) {
                            maybe_enqueue_inline(it->second);
                        }
                    }
                } else {
                    maybe_enqueue_inline(ins.op2);
                }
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
        if (!fn_reachable[i]) {
            continue;
        }
        const bool in_shard = !config_.has_shard || expanded_shard_fns.count(i) > 0u;
        const bool avail_ext = !in_shard && avail_ext_inline_fns.count(i) > 0u;
        const bool defined = !is_extern && !is_imported && f.pod_index != CBPIR_NONE && (in_shard || avail_ext);
        fn_is_defined_[i] = defined;

        const bool is_sl_entry = (f.flags & CBPIR_FN_SL_ENTRY) != 0u;
        const bool was_may_suspend =
            (f.flags & CBPIR_FN_MAY_SUSPEND) != 0u || parent_to_sl.count(i) > 0u;
        const bool exclusive = is_exclusive_fn(f);
        const bool expand_mut_slice =
            !uses_c_abi(f) && !was_may_suspend && !is_sl_entry && exclusive && !fn_in_vtable[i];
        fn_expands_mut_slice_[i] = expand_mut_slice;
        const bool compact_res = !fn_addr_taken[i] && !is_sl_entry && types_.is_compact_result_eligible(i, err);
        if (!err.empty()) return false;
        const bool dps_sret = !fn_addr_taken[i] && !is_sl_entry && !compact_res && types_.is_dps_sret_eligible(i, err);
        if (!err.empty()) return false;
        fn_is_compact_res_[i] = compact_res;
        fn_is_dps_sret_[i] = dps_sret;

        // Every shard sees the same pods and address-taken set. Never base the
        // signature on whether this shard happens to define the function.
        bool allow_borrow = !uses_c_abi(f) && !is_sl_entry && !fn_addr_taken[i] &&
            !config_.export_only() && !config_.package_object() && f.export_sym == CBPIR_NONE &&
            (f.flags & (CBPIR_FN_MAY_SUSPEND | CBPIR_FN_IS_PUB | CBPIR_FN_PACKAGE_ABI |
                        CBPIR_FN_IMPORTED | CBPIR_FN_RUNTIME | CBPIR_FN_MULTIVERSION)) == 0u &&
            f.pod_index < view_.pod_count;
        if (allow_borrow) {
            // Raw SSA parameters are values, with no named local to bind.
            const auto& pod = view_.pods[f.pod_index];
            for (uint32_t j = 0; j < pod.insts_len; ++j) {
                if (requires_raw_ssa(view_.insts[pod.insts_start + j])) {
                    allow_borrow = false;
                    break;
                }
            }
        }

        llvm::FunctionType* ft = nullptr;
        CAbiArg ext_ret_abi{};
        std::vector<CAbiArg> ext_param_abis;
        if (uses_c_abi(f)) {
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
                if (allow_borrow && !is_mut_param && p.name_sym != CBPIR_NONE &&
                    (p.flags & (CBPIR_FIELDF_BORROW_REF | CBPIR_FIELDF_BORROW_LARGE))) {
                    PirTypeLayout layout{};
                    if (!types_.get_layout(p.type_id, layout, err)) return false;
                    if (layout.size > 16u || (p.flags & CBPIR_FIELDF_BORROW_REF)) {
                        auto& params = fn_borrow_byref_[i];
                        params.resize(f.params_len);
                        params[pi] = true;
                    }
                }
                if (is_mut_param || is_borrow_byref_param(i, pi)) {
                    param_tys.push_back(types_.ptr_type());
                } else if (expand_mut_slice && is_mut_slice_type(p.type_id)) {
                    param_tys.push_back(types_.ptr_type());
                    param_tys.push_back(types_.word_type());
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
        const auto package_name = view_.sym_str(view_.header->pkg_name_sym);
        const bool runtime_package = package_name == "rt" || package_name.starts_with("rt.");
        const bool ordinary = f.export_sym == CBPIR_NONE && logical_name != "main" &&
                              logical_name != "keel_vthread_entry" && logical_name != "keel_vthread_entry$sl_init";
        if (defined) {
            if (avail_ext) {
                linkage = llvm::GlobalValue::AvailableExternallyLinkage;
            } else if (config_.export_only()) {
                if (config_.package_object()) {
                    linkage = llvm::GlobalValue::WeakODRLinkage;
                    vis = llvm::GlobalValue::HiddenVisibility;
                } else {
                    linkage = llvm::GlobalValue::InternalLinkage;
                }
            } else if ((f.flags & CBPIR_FN_ALWAYSINLINE) != 0u &&
                       (f.flags & (CBPIR_FN_IS_PUB | CBPIR_FN_PACKAGE_ABI |
                                   CBPIR_FN_WEAK_ODR | CBPIR_FN_EXTERN)) == 0u) {
                // Keep a local fallback when -O0 leaves calls intact and the defining package prunes the body.
                linkage = llvm::GlobalValue::InternalLinkage;
            } else if ((f.flags & CBPIR_FN_WEAK_ODR) != 0u) {
                if (!config_.has_shard && is_prunable_local(i)) {
                    linkage = llvm::GlobalValue::InternalLinkage;
                    vis = llvm::GlobalValue::DefaultVisibility;
                } else {
                    linkage = llvm::GlobalValue::WeakODRLinkage;
                    vis = llvm::GlobalValue::HiddenVisibility;
                }
            } else if (runtime_package && config_.has_shard && mod_.getTargetTriple().isOSBinFormatCOFF() && ordinary) {
                linkage = llvm::GlobalValue::WeakODRLinkage;
                vis = llvm::GlobalValue::HiddenVisibility;
            } else if (config_.coff_exe() && ordinary) {
                linkage = llvm::GlobalValue::InternalLinkage;
            } else if ((config_.shared() || config_.has_shard) && ordinary) {
                vis = llvm::GlobalValue::HiddenVisibility;
            }
        }

        llvm::Function* fn = mod_.getFunction(llvm::StringRef(link_name.data(), link_name.size()));
        const bool stub_win32_extern = is_extern && !config_.is_windows &&
            view_.sym_str(view_.header->pkg_name_sym) == "rt.sys.windows";
        if (!fn) {
            fn = llvm::Function::Create(ft, stub_win32_extern ? llvm::GlobalValue::InternalLinkage : linkage,
                                        llvm::StringRef(link_name.data(), link_name.size()), mod_);
            if (uses_c_abi(f)) {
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
        if (defined && config_.export_only() && !config_.is_wasm)
            fn->setUWTableKind(llvm::UWTableKind::Default);
        if (vis != llvm::GlobalValue::DefaultVisibility) fn->setVisibility(vis);
        if (linkage == llvm::GlobalValue::InternalLinkage || vis == llvm::GlobalValue::HiddenVisibility)
            fn->setDSOLocal(true);
        if (defined && linkage == llvm::GlobalValue::WeakODRLinkage &&
            !config_.is_wasm && !mod_.getTargetTriple().isOSBinFormatMachO())
            fn->setComdat(mod_.getOrInsertComdat(fn->getName()));
        if (!is_extern && logical_name != "main" && f.export_sym == CBPIR_NONE && !fn_addr_taken[i])
            fn->setUnnamedAddr((f.flags & CBPIR_FN_IS_PUB) ? llvm::GlobalValue::UnnamedAddr::Local
                                                           : llvm::GlobalValue::UnnamedAddr::Global);
        if (!uses_c_abi(f)) {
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
                fn->addParamAttr(0, llvm::Attribute::getWithCaptureInfo(ctx_, llvm::CaptureInfo::none()));
                fn->addParamAttr(0, llvm::Attribute::NonNull);
                fn->addParamAttr(0, llvm::Attribute::NoUndef);
                fn->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, sret_ty));
                mark_copy_slot(fn->getArg(0), sl.size, true);
                if (sl.align > 1u)
                    fn->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(sl.align)));
                arg_idx = 1u;
            }
            unsigned llvm_arg = arg_idx;
            for (uint32_t pi = 0; pi < f.params_len; ++pi) {
                const auto& p = view_.fields[f.params_start + pi];
                if (llvm_arg >= fn->arg_size()) break;
                const bool is_borrow_mut =
                    (pi == 0u && (f.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u) ||
                    (p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u;
                const bool byref = is_borrow_byref_param(i, pi);
                if (byref || (is_borrow_mut && !was_may_suspend && !is_sl_entry && exclusive)) {
                    fn->addParamAttr(llvm_arg, byref ? llvm::Attribute::ReadOnly : llvm::Attribute::NoAlias);
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NonNull);
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NoUndef);
                    PirTypeLayout pl{};
                    if (!types_.get_layout(p.type_id, pl, err)) return false;
                    if (pl.size) {
                        fn->addParamAttr(llvm_arg, llvm::Attribute::getWithDereferenceableBytes(ctx_, pl.size));
                        if (!byref) fn->addParamAttr(llvm_arg, llvm::Attribute::Writable);
                    }
                    if (pl.align > 1u)
                        fn->addParamAttr(llvm_arg, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(pl.align)));
                } else if (!is_borrow_mut && expand_mut_slice && is_mut_slice_type(p.type_id)) {
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NoAlias);
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NoUndef);
                    if (llvm_arg + 1u < fn->arg_size()) {
                        fn->addParamAttr(llvm_arg + 1u, llvm::Attribute::NoUndef);
                    }
                    llvm_arg += 2u;
                    continue;
                } else if (is_borrow_mut) {
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NonNull);
                    fn->addParamAttr(llvm_arg, llvm::Attribute::NoUndef);
                } else if (!may_suspend && is_non_poison_scalar_type(p.type_id)) {
                    llvm::Type* pty = fn->getArg(llvm_arg)->getType();
                    if (pty->isIntegerTy() || pty->isFloatingPointTy()) {
                        fn->addParamAttr(llvm_arg, llvm::Attribute::NoUndef);
                    }
                }
                llvm_arg += 1u;
            }
            if (!may_suspend && !dps_sret && !compact_res && is_non_poison_scalar_type(f.ret_type)) {
                llvm::Type* rty = fn->getReturnType();
                if (rty->isIntegerTy() || rty->isFloatingPointTy()) {
                    fn->addRetAttr(llvm::Attribute::NoUndef);
                }
            }
        }

        if (f.flags & CBPIR_FN_MV_TARGET_MASK) {
            const llvm::Triple tr(mod_.getTargetTriple());
            llvm::StringRef features;
            if (tr.isX86()) {
                if (f.flags & CBPIR_FN_MV_X86_V4) features = "+avx512f,+avx512bw,+avx512dq,+avx512vl,+avx2,+fma,+bmi,+bmi2,+popcnt,+sse4.2";
                else if (f.flags & CBPIR_FN_MV_X86_V3) features = "+avx2,+fma,+bmi,+bmi2,+popcnt,+sse4.2,+lzcnt,+f16c,+movbe";
                else if (f.flags & CBPIR_FN_MV_X86_V2) features = "+sse4.2,+popcnt,+sse3,+ssse3,+sse4.1,+cx16,+sahf";
            } else if (tr.isAArch64()) {
                if (f.flags & CBPIR_FN_MV_ARM64_SVE) features = "+sve,+neon";
                else if (f.flags & CBPIR_FN_MV_ARM64_DOTPROD) features = "+dotprod,+neon";
                else if (f.flags & CBPIR_FN_MV_ARM64_CRC32) features = "+crc,+neon";
                else if (f.flags & CBPIR_FN_MV_ARM64_NEON) features = "+neon";
            }
            if (!features.empty()) fn->addFnAttr("target-features", features);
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
        if (f.flags & CBPIR_FN_NO_SUSPEND) fn->addFnAttr("keel.no_suspend");
        if (f.flags & CBPIR_FN_MAY_SUSPEND)
            fn->addFnAttr("keel.may_suspend", llvm::StringRef(logical_name.data(), logical_name.size()));
        if (f.flags & CBPIR_FN_HAS_DEFER) fn->addFnAttr("keel.has_defer");
        if (defined) {
            fn->addFnAttr(llvm::Attribute::NoUnwind);
            if (config_.opt_level == 4u || config_.opt_level == 5u || (f.flags & CBPIR_FN_OPTSIZE))
                fn->addFnAttr(llvm::Attribute::OptimizeForSize);
            if (config_.opt_level == 5u) fn->addFnAttr(llvm::Attribute::MinSize);
        }

        funcs_[i] = fn;
        // Note: pir_coro_split clears CBPIR_FN_MAY_SUSPEND on defined pods while
        // leaving it set on imported decls, so large-agg ABI eligibility must not
        // gate on CBPIR_FN_MAY_SUSPEND. Stackless entry points must agree with
        // indirect calls, which also pass aggregates over 64 bytes by pointer.
        if (!uses_c_abi(f) && !compact_res &&
            logical_name != "main" && logical_name != "keel_vthread_entry") {
            large_abi_candidates_.insert(fn);
        }
    }
    return true;
}

// Decode the little-endian wire words independently of host byte order.
// LLVM supplies the actual field offsets and array stride, including padding.
static llvm::Constant* rodata_constant(llvm::Type* ty, const llvm::DataLayout& dl,
                                       const uint32_t* words, uint64_t offset) {
    if (auto* it = llvm::dyn_cast<llvm::IntegerType>(ty)) {
        if (it->getBitWidth() > 64) return nullptr;
        uint64_t bits = 0;
        for (unsigned i = 0; i * 8 < it->getBitWidth(); ++i) {
            const auto pos = offset + i;
            bits |= uint64_t((words[pos / 4] >> (8 * (pos % 4))) & 255u) << (8 * i);
        }
        return llvm::ConstantInt::get(it, bits);
    }
    std::vector<llvm::Constant*> values;
    if (auto* arr = llvm::dyn_cast<llvm::ArrayType>(ty)) {
        auto* elem = arr->getElementType();
        const auto stride = dl.getTypeAllocSize(elem).getFixedValue();
        if (!stride) return llvm::Constant::getNullValue(ty);
        for (uint64_t i = 0; i < arr->getNumElements(); ++i) {
            auto* item = rodata_constant(elem, dl, words, offset + i * stride);
            if (!item) return nullptr;
            values.push_back(item);
        }
        return llvm::ConstantArray::get(arr, values);
    }
    if (auto* st = llvm::dyn_cast<llvm::StructType>(ty)) {
        const auto* layout = dl.getStructLayout(st);
        for (unsigned i = 0; i < st->getNumElements(); ++i) {
            auto* item = rodata_constant(st->getElementType(i), dl, words, offset + layout->getElementOffset(i));
            if (!item) return nullptr;
            values.push_back(item);
        }
        return llvm::ConstantStruct::get(st, values);
    }
    return nullptr;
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
        if (g.kind == CBPIR_GLOBAL_MV_CACHE) {
            auto* cache = new llvm::GlobalVariable(mod_, llvm::Type::getInt64Ty(ctx_), false,
                llvm::GlobalValue::InternalLinkage, llvm::ConstantInt::get(llvm::Type::getInt64Ty(ctx_), 0), gname);
            cache->setAlignment(llvm::Align(8));
            continue;
        }
        if (g.kind == CBPIR_GLOBAL_CTX_SLOT || g.kind == CBPIR_GLOBAL_CTX_KEY) {
            if (!gname.empty()) {
                ctx_slot_ids_[std::string(gname)] = g.context_id;
            }
            continue;
        }
        if (g.kind == CBPIR_GLOBAL_RODATA) {
            auto* ty = types_.get_type(g.type_id, err);
            const auto& dl = mod_.getDataLayout();
            if (!ty || !ty->isSized() || g.context_id > UINT32_MAX ||
                (g.context_id + 3) / 4 != g.extra_len || dl.getTypeAllocSize(ty) != g.context_id) {
                err = "cbpir: invalid rodata layout for " + std::string(gname);
                return false;
            }
            auto* init = rodata_constant(ty, dl, view_.extra_u32 + g.extra_start, 0);
            if (!init) { err = "cbpir: unsupported rodata element type"; return false; }
            auto* gv = new llvm::GlobalVariable(mod_, ty, true, llvm::GlobalValue::InternalLinkage, init, gname);
            gv->setUnnamedAddr(llvm::GlobalValue::UnnamedAddr::Global);
            const auto align = dl.getABITypeAlign(ty);
            gv->setAlignment(align);
            rodata_by_sym_[g.name_sym] = PirPlace{gv, g.type_id, align.value()};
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
                std::string pkg(view_.sym_str(view_.header->pkg_name_sym));
                std::replace(pkg.begin(), pkg.end(), '.', '_');
                cell_name = "kova_fn_" + (pkg.empty() ? std::string() : pkg + "_") + std::string(gname) + ".cell";
            }
            llvm::Type* slot_ty = types_.get_type(g.type_id, err);
            if (!slot_ty) return false;
            if (slot_ty->isVoidTy()) slot_ty = llvm::Type::getInt8Ty(ctx_);
            PirTypeLayout sl{};
            if (!types_.get_layout(g.type_id, sl, err)) return false;
            const bool is_imported =
                matched_fn != CBPIR_NONE && (view_.funcs[matched_fn].flags & CBPIR_FN_IMPORTED) != 0u;
            auto* gv = create_tls_global(slot_ty, sl.align, cell_name, is_imported);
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
                    // Canonical vtable names can be encountered in more than
                    // one package object during bootstrap. Coalesce every
                    // shard definition by ODR identity instead of requiring a
                    // single strong owner.
                    linkage = llvm::GlobalValue::WeakODRLinkage;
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
        tls_globals_[fi] = create_tls_global(slot_ty, sl.align, cell_name, (f.flags & CBPIR_FN_IMPORTED) != 0u);
    }
    return true;
}

llvm::GlobalVariable* PirLowerer::create_tls_global(llvm::Type* slot_ty, uint64_t align,
                                                    const std::string& cell_name, bool is_imported) {
    const bool single_local = !config_.has_shard && !is_imported;
    const bool is_owner = !is_imported && config_.defines_tls();
    auto* gv = new llvm::GlobalVariable(
        mod_, slot_ty, /*isConstant=*/false,
        single_local ? llvm::GlobalValue::InternalLinkage : llvm::GlobalValue::ExternalLinkage,
        (single_local || is_owner) ? llvm::Constant::getNullValue(slot_ty) : nullptr,
        cell_name);
    if (!single_local) {
        gv->setVisibility(llvm::GlobalValue::HiddenVisibility);
        if (!config_.is_wasm) gv->setDSOLocal(true);
    }
    gv->setAlignment(llvm::Align(std::max<uint64_t>(1u, align)));
    if (!config_.is_wasm) {
        gv->setThreadLocalMode(config_.is_linux
                                   ? ((config_.shared() || config_.tls_pic())
                                          ? llvm::GlobalValue::LocalDynamicTLSModel
                                          : llvm::GlobalValue::InitialExecTLSModel)
                                   : llvm::GlobalValue::GeneralDynamicTLSModel);
    }
    return gv;
}

bool PirLowerer::find_tls_place(uint32_t sym, PirPlace& out) {
    auto tit = tls_by_sym_.find(sym);
    if (tit == tls_by_sym_.end()) return false;
    out = tit->second;
    if (!config_.is_wasm) {
        auto* tl_intr = llvm::Intrinsic::getOrInsertDeclaration(
            &mod_, llvm::Intrinsic::threadlocal_address, {types_.ptr_type()});
        out.ptr = builder_.CreateCall(tl_intr, {out.ptr});
    }
    return true;
}

llvm::Value* PirLowerer::create_entry_alloca(FnCtx& fctx, llvm::Type* ty, uint64_t align,
                                             const llvm::Twine& name) {
    llvm::IRBuilder<> eb(fctx.entry_bb, fctx.entry_bb->getFirstInsertionPt());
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
    if (types_.is_void(eff_tid)) {
        // A named unit binding can be read even though it needs no storage.
        if (types_.raw_type(eff_tid)) fctx.locals.push_back({name_sym, eff_tid, nullptr, 1});
        return true;
    }
    PirPlace slot = alloc_local(fctx, eff_tid, err, llvm::StringRef(n.data(), n.size()));
    if (!slot.ptr) return false;
    PirVal coerced{};
    if (!coerce_val(fctx, val, eff_tid, coerced, err)) return false;
    emit_store_val(fctx, coerced.v, slot.ptr, slot.align);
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

llvm::Function* PirLowerer::get_or_declare_export_wrapper(uint32_t fn_id, std::string& err) {
    if (fn_id >= view_.func_count) {
        err = "cbpir: export wrapper fn_id out of bounds";
        return nullptr;
    }
    const auto& fd = view_.funcs[fn_id];
    std::string_view exp_name = fd.export_sym != CBPIR_NONE ? view_.sym_str(fd.export_sym) : std::string_view{};
    if (exp_name.empty()) return funcs_[fn_id];
    llvm::FunctionType* ft = nullptr;
    CAbiArg ret_abi{};
    std::vector<CAbiArg> param_abis;
    if (!build_c_abi_fn_type(fd, true, ft, ret_abi, param_abis, err)) return nullptr;
    llvm::StringRef ename(exp_name.data(), exp_name.size());
    if (llvm::Function* w = mod_.getFunction(ename)) {
        if (!w->isDeclaration() || w->getFunctionType() == ft) return w;
        // Forward-declared with a different prototype; rename old decl and replace.
        w->setName(ename + ".decl_old");
    }
    auto* w = llvm::Function::Create(ft, llvm::GlobalValue::ExternalLinkage, ename, mod_);
    apply_c_abi_fn_attrs(w, ret_abi, param_abis);
    return w;
}

llvm::Function* PirLowerer::get_or_emit_c_abi_thunk(uint32_t fn_id, std::string& err) {
    if (fn_id >= funcs_.size() || !funcs_[fn_id]) {
        err = "cbpir: c-abi thunk fn_id out of bounds";
        return nullptr;
    }
    std::string tname = funcs_[fn_id]->getName().str() + ".cabi_thunk";
    if (auto* existing = mod_.getFunction(tname)) return existing;
    llvm::FunctionType* ft = nullptr;
    CAbiArg ret_abi{};
    std::vector<CAbiArg> param_abis;
    if (!build_c_abi_fn_type(view_.funcs[fn_id], true, ft, ret_abi, param_abis, err)) return nullptr;
    auto* thunk = llvm::Function::Create(ft, llvm::GlobalValue::LinkOnceODRLinkage, tname, mod_);
    thunk->setVisibility(llvm::GlobalValue::HiddenVisibility);
    if (!config_.is_wasm && !mod_.getTargetTriple().isOSBinFormatMachO()) {
        thunk->setComdat(mod_.getOrInsertComdat(thunk->getName()));
    }
    apply_c_abi_fn_attrs(thunk, ret_abi, param_abis);
    thunk->addFnAttr(llvm::Attribute::NoUnwind);
    // Do NOT install an FFI trap guard on `.cabi_thunk`: `std.err.isolate` /
    // `keel_rt_isolate_call` pass captureless `extern "C" fn` closures that
    // must unwind into the enclosing `isolate_call` frame. (Non-`@export`
    // callbacks passed to foreign C do not establish an FFI trap boundary.)
    return emit_c_abi_wrapper_body(fn_id, thunk, ret_abi, param_abis, false, err) ? thunk : nullptr;
}

static bool fn_may_trap_in_module(llvm::Function* root) {
    if (!root || root->isDeclaration()) return true;
    llvm::SmallVector<llvm::Function*, 16> worklist{root};
    std::unordered_set<const llvm::Function*> visited{root};
    while (!worklist.empty()) {
        llvm::Function* fn = worklist.pop_back_val();
        for (const llvm::BasicBlock& bb : *fn) {
            for (const llvm::Instruction& inst : bb) {
                const auto* cb = llvm::dyn_cast<llvm::CallBase>(&inst);
                if (!cb || cb->isInlineAsm()) continue;
                llvm::Function* callee = cb->getCalledFunction();
                if (!callee) return true;
                if (callee->isIntrinsic()) continue;
                if (callee->isDeclaration()) return true;
                if (visited.insert(callee).second) worklist.push_back(callee);
            }
        }
    }
    return false;
}

bool PirLowerer::emit_c_abi_wrapper_body(uint32_t fn_id, llvm::Function* wrapper, const CAbiArg& ret_abi,
                                         const std::vector<CAbiArg>& param_abis, bool guard_ffi_trap,
                                         std::string& err) {
    const auto& fd = view_.funcs[fn_id];
    struct IpGuard {
        llvm::IRBuilder<>& builder;
        llvm::IRBuilderBase::InsertPoint saved;
        ~IpGuard() { builder.restoreIP(saved); }
    } ip_guard{builder_, builder_.saveIP()};
    auto* entry_bb = llvm::BasicBlock::Create(ctx_, "entry", wrapper);
    builder_.SetInsertPoint(entry_bb);

    FnCtx wctx;
    wctx.fn_id = fn_id;
    wctx.fn = wrapper;
    wctx.entry_bb = entry_bb;

    auto* i8_ty = llvm::Type::getInt8Ty(ctx_);
    auto* i64_ty = llvm::Type::getInt64Ty(ctx_);
    auto* ptr_ty = types_.ptr_type();
    auto* void_ty = llvm::Type::getVoidTy(ctx_);
    auto gep_off = [&](llvm::Value* base, uint64_t off) {
        return off ? builder_.CreateInBoundsGEP(i8_ty, base, llvm::ConstantInt::get(i64_ty, off)) : base;
    };

    llvm::Function* ffi_exit_fn = nullptr;
    llvm::Value* ffi_guard = nullptr;
    if (guard_ffi_trap) {
        auto* ffi_enter_fn = get_runtime_fn("kova_rt_ffi_trap_enter", void_ty, {ptr_ty});
        ffi_exit_fn = get_runtime_fn("kova_rt_ffi_trap_exit", void_ty, {ptr_ty});
        ffi_guard = create_entry_alloca(
            wctx, llvm::ArrayType::get(ptr_ty, 3), std::max<uint64_t>(1u, config_.pointer_bits / 8u), "ffi.trap.guard");
        builder_.CreateCall(ffi_enter_fn, {ffi_guard});
    }
    auto finish_ret = [&](llvm::Value* v) {
        if (ffi_exit_fn) builder_.CreateCall(ffi_exit_fn, {ffi_guard});
        if (v) builder_.CreateRet(v);
        else builder_.CreateRetVoid();
    };

    unsigned arg_idx = 0u;
    llvm::Value* sret_ptr = nullptr;
    if (ret_abi.mode == CAbiPass::Sret) {
        sret_ptr = wrapper->getArg(0);
        sret_ptr->setName("result");
        arg_idx = 1u;
    }

    const bool expand_mut_slice = expands_mut_slice_params(fn_id);
    const bool borrowed = (fd.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u;
    llvm::SmallVector<llvm::Value*, 8> call_args;
    for (uint32_t pi = 0; pi < fd.params_len; ++pi) {
        const auto& p = view_.fields[fd.params_start + pi];
        const auto& pa = param_abis[pi];
        llvm::Type* orig_ty = types_.get_type(p.type_id, err);
        if (!orig_ty) return false;

        llvm::Value* unpacked = nullptr;
        if (pa.is_text || pa.enum_tag_ty) {
            llvm::SmallVector<unsigned, 4> path;
            uint32_t inner = p.type_id;
            if (!unwrap_transparent_type(inner, path, err)) return false;
            llvm::Value* value = wrapper->getArg(arg_idx++);
            if (pa.is_text) {
                PirVal tv{};
                if (!emit_from_cstr(wctx, value, inner, tv, err)) return false;
                value = tv.v;
            } else {
                path.push_back(0u);
                if (value->getType() != pa.enum_tag_ty) {
                    value = builder_.CreateIntCast(value, pa.enum_tag_ty, false);
                }
            }
            unpacked = path.empty()
                           ? value
                           : builder_.CreateInsertValue(llvm::Constant::getNullValue(orig_ty), value, path);
        } else if (pa.mode != CAbiPass::Direct) {
            unpacked = builder_.CreateAlignedLoad(orig_ty, wrapper->getArg(arg_idx++), llvm::Align(pa.layout.align));
        } else if (pa.pieces.empty()) {
            unpacked = llvm::Constant::getNullValue(orig_ty->isVoidTy() ? i8_ty : orig_ty);
        } else if (pa.pieces.size() == 1u && pa.pieces[0].llvm_ty == orig_ty) {
            unpacked = wrapper->getArg(arg_idx++);
        } else {
            uint64_t buf_sz = pa.layout.size;
            for (const auto& pc : pa.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
            uint64_t al = std::max<uint64_t>(8u, pa.layout.align);
            llvm::Value* slot = create_entry_alloca(wctx, llvm::ArrayType::get(i8_ty, buf_sz), al, "cabi.unpack");
            for (const auto& pc : pa.pieces) {
                builder_.CreateAlignedStore(wrapper->getArg(arg_idx++), gep_off(slot, pc.offset), llvm::Align(1));
            }
            unpacked = builder_.CreateAlignedLoad(orig_ty, slot, llvm::Align(pa.layout.align));
        }
        const bool is_mut_param = (pi == 0u && borrowed) || (p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u;
        if (!is_mut_param && expand_mut_slice && is_mut_slice_type(p.type_id)) {
            call_args.push_back(builder_.CreateExtractValue(unpacked, {0u}));
            call_args.push_back(builder_.CreateExtractValue(unpacked, {1u}));
        } else {
            call_args.push_back(unpacked);
        }
    }

    auto* res = builder_.CreateCall(funcs_[fn_id], call_args);
    if (ret_abi.mode == CAbiPass::Sret) {
        builder_.CreateAlignedStore(res, sret_ptr, llvm::Align(ret_abi.layout.align));
        finish_ret(nullptr);
    } else if (types_.is_void(fd.ret_type) || ret_abi.pieces.empty()) {
        finish_ret(nullptr);
    } else if (ret_abi.is_text || ret_abi.enum_tag_ty) {
        llvm::SmallVector<unsigned, 4> path;
        uint32_t inner = fd.ret_type;
        if (!unwrap_transparent_type(inner, path, err)) return false;
        llvm::Value* val = path.empty() ? static_cast<llvm::Value*>(res) : builder_.CreateExtractValue(res, path);
        if (ret_abi.is_text) {
            llvm::Value* p = nullptr;
            if (!emit_string_address(wctx, {val, inner, 0}, p, err)) return false;
            finish_ret(p);
        } else {
            llvm::Value* tag = builder_.CreateExtractValue(val, {0u});
            if (tag->getType() != wrapper->getReturnType()) {
                tag = builder_.CreateIntCast(tag, wrapper->getReturnType(), false);
            }
            finish_ret(tag);
        }
    } else if (wrapper->getReturnType() == res->getType()) {
        finish_ret(res);
    } else {
        uint64_t buf_sz = ret_abi.layout.size;
        for (const auto& pc : ret_abi.pieces) buf_sz = std::max(buf_sz, pc.offset + pc.size);
        auto* buf_ty = llvm::ArrayType::get(i8_ty, buf_sz);
        uint64_t al = std::max<uint64_t>(8u, ret_abi.layout.align);
        llvm::Value* slot = create_entry_alloca(wctx, buf_ty, al, "cabi.retpack");
        builder_.CreateAlignedStore(llvm::ConstantAggregateZero::get(buf_ty), slot, llvm::Align(al));
        builder_.CreateAlignedStore(res, slot, llvm::Align(ret_abi.layout.align));
        if (ret_abi.pieces.size() == 1u) {
            const auto& pc = ret_abi.pieces[0];
            finish_ret(builder_.CreateAlignedLoad(pc.llvm_ty, gep_off(slot, pc.offset), llvm::Align(1)));
        } else {
            llvm::Value* comb = llvm::Constant::getNullValue(wrapper->getReturnType());
            for (size_t pi = 0; pi < ret_abi.pieces.size(); ++pi) {
                const auto& pc = ret_abi.pieces[pi];
                llvm::Value* pv = builder_.CreateAlignedLoad(pc.llvm_ty, gep_off(slot, pc.offset), llvm::Align(1));
                comb = builder_.CreateInsertValue(comb, pv, {static_cast<unsigned>(pi)});
            }
            finish_ret(comb);
        }
    }

    return true;
}

bool PirLowerer::emit_export_wrapper(uint32_t fn_id, std::string& err) {
    const auto& fd = view_.funcs[fn_id];
    if (fd.export_sym == CBPIR_NONE || !funcs_[fn_id]) return true;
    std::string_view exp_name = view_.sym_str(fd.export_sym);
    if (exp_name.empty()) return true;
    llvm::Function* wrapper = get_or_declare_export_wrapper(fn_id, err);
    if (!wrapper) return false;
    if (!wrapper->isDeclaration()) return true;
    llvm::FunctionType* wrapper_ft = nullptr;
    CAbiArg ret_abi{};
    std::vector<CAbiArg> param_abis;
    if (!build_c_abi_fn_type(fd, true, wrapper_ft, ret_abi, param_abis, err)) return false;

    const auto package_name = view_.sym_str(view_.header->pkg_name_sym);
    const bool runtime_package =
        package_name == "rt" || package_name.starts_with("rt.") || package_name.starts_with("rt_") ||
        package_name == "runtime" || package_name.starts_with("runtime.");
    const bool coff_comdat_wrapper = mod_.getTargetTriple().isOSBinFormatCOFF() &&
        (runtime_package || (config_.export_only() && config_.package_object()));
    const auto exp_linkage = (coff_comdat_wrapper ||
                              (config_.export_only() && config_.package_object()))
        ? llvm::GlobalValue::WeakODRLinkage
        : llvm::GlobalValue::ExternalLinkage;
    wrapper->setLinkage(exp_linkage);
    wrapper->setVisibility(llvm::GlobalValue::DefaultVisibility);
    if (exp_linkage == llvm::GlobalValue::WeakODRLinkage &&
        !config_.is_wasm && !mod_.getTargetTriple().isOSBinFormatMachO()) {
        wrapper->setComdat(mod_.getOrInsertComdat(wrapper->getName()));
    }
    apply_c_abi_fn_attrs(wrapper, ret_abi, param_abis);
    if (config_.export_only() && !config_.is_wasm) {
        wrapper->setUWTableKind(llvm::UWTableKind::Default);
    } else {
        wrapper->addFnAttr(llvm::Attribute::NoUnwind);
    }
    // Keep runtime C ABI wrappers linkable without making them wasm-ld GC roots.
    llvm::StringRef ename(exp_name.data(), exp_name.size());
    if (config_.is_wasm && !runtime_package) wrapper->addFnAttr("wasm-export-name", ename);
    bool has_text_abi = ret_abi.is_text;
    for (const auto& pa : param_abis) has_text_abi = has_text_abi || pa.is_text;
    const bool guard_ffi_trap =
        !config_.is_wasm && !runtime_package &&
        (has_text_abi || fn_may_trap_in_module(funcs_[fn_id]));
    return emit_c_abi_wrapper_body(fn_id, wrapper, ret_abi, param_abis, guard_ffi_trap, err);
}

bool PirLowerer::eval_val(FnCtx& fctx, uint32_t val_or_inst_id, PirVal& out, std::string& err) {
    if (val_or_inst_id == CBPIR_NONE) {
        out = {nullptr, CBPIR_NONE, 0};
        return true;
    }
    auto use_cached = [&](uint32_t inst_local) {
        if (inst_local < fctx.ssa_void_done.size() && fctx.ssa_void_done[inst_local]) {
            out = {nullptr, fctx.ssa_types[inst_local], 0};
            return true;
        }
        if (inst_local >= fctx.ssa_vals.size() || !fctx.ssa_vals[inst_local]) return false;
        const uint32_t type_id = fctx.ssa_types[inst_local];
        if (type_id != CBPIR_NONE) { std::string cache_err; llvm::Type* expected = types_.get_type(type_id, cache_err);
            if (!expected || expected != fctx.ssa_vals[inst_local]->getType()) return false; }
        out = {fctx.ssa_vals[inst_local], type_id, 0}; return true;
    };
    uint32_t inst_local = val_or_inst_id;
    if (val_or_inst_id < fctx.result_to_inst.size() && fctx.result_to_inst[val_or_inst_id] != CBPIR_NONE) {
        inst_local = fctx.result_to_inst[val_or_inst_id];
    }
    if (use_cached(inst_local)) return true;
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
    const llvm::DebugLoc prev_dl = builder_.getCurrentDebugLocation();
    fctx.cur_opcode = ins.opcode;
    fctx.cur_inst_local = inst_local;
    struct OpcodeGuard {
        FnCtx& ctx;
        llvm::IRBuilder<>& builder;
        uint16_t op;
        uint32_t loc;
        llvm::DebugLoc dl;
        ~OpcodeGuard() {
            ctx.cur_opcode = op;
            ctx.cur_inst_local = loc;
            builder.SetCurrentDebugLocation(dl);
        }
    } op_guard{fctx, builder_, prev_op, prev_loc, prev_dl};
    dwarf_.set_span_location(builder_, fctx.sp, fctx.fn_file_id, *fctx.pod, ins.span_id);

    auto record_ssa = [&](const PirVal& v) {
        record_ssa_val(fctx, inst_local, as_stmt, v, out);
    };

    switch (ins.opcode) {
    case CBPIR_OP_NOP:
    case CBPIR_OP_BLOCK:
    case CBPIR_OP_VOID_VAL:
        out = {nullptr, CBPIR_NONE, 0};
        return true;


    case CBPIR_OP_VAR: {
        PirPlace pl{};
        if (!find_local(fctx, ins.op0, pl) && !find_tls_place(ins.op0, pl)) {
            if (auto it = rodata_by_sym_.find(ins.op0); it != rodata_by_sym_.end()) {
                pl = it->second;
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
        if (!ty) return false;
        if (ty->isVoidTy()) { record_ssa({nullptr, pl.type_id, 0}); return true; }
        if (auto* value = load_local_tag(pl, ty)) {
            record_ssa({value, pl.type_id, 0});
            return true;
        }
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
        uint32_t tls_sym = CBPIR_NONE;
        if (targs[0].tag == CBPIR_XTAG_SYM || targs[0].tag == CBPIR_XTAG_BINDING) {
            if (!find_local(fctx, targs[0].payload, pl)) {
                if (tls_by_sym_.count(targs[0].payload) > 0u) {
                    tls_sym = targs[0].payload;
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
        if (tls_sym != CBPIR_NONE && !find_tls_place(tls_sym, pl)) {
            err = "cbpir: SET target local not found: " + std::string(view_.sym_str(tls_sym));
            return false;
        }
        PirVal coerced{};
        if (!coerce_val(fctx, rhs, pl.type_id, coerced, err)) return false;
        emit_store_val(fctx, coerced.v, pl.ptr, pl.align);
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
            if (!find_local(fctx, targs[idx].payload, pl) && !find_tls_place(targs[idx].payload, pl)) {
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
        if (is_block_terminated()) {
            out = {};
            return true;
        }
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
        if (bin.opcode == CBPIR_OP_ADD && types_.is_text(pl.type_id)) {
            bin.opcode = CBPIR_OP_STR_CONCAT;
        }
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
    const auto& triple = mod_.getTargetTriple();
    if (!config_.is_wasm && !triple.isWasm() && !triple.isOSWindows() &&
        (triple.isOSLinux() || triple.isMacOSX()) &&
        (triple.getArch() == llvm::Triple::x86_64 || triple.isAArch64()))
        fn->addFnAttr("probe-stack", "inline-asm");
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
    fctx.ssa_void_done.assign(pod.insts_len, 0u);

    // Map result_id -> inst_local and detect raw SSA CFG vs structured PIR pod.
    uint32_t max_res = pod.insts_len;
    bool has_ssa_ctrl = false;
    for (uint32_t i = 0; i < pod.insts_len; ++i) {
        const auto& ins = view_.insts[pod.insts_start + i];
        if (ins.result_id != CBPIR_NONE && ins.result_id >= max_res) max_res = ins.result_id + 1u;
        if (requires_raw_ssa(ins)) {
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
    llvm::IRBuilderBase::FastMathFlagGuard fmf_guard(builder_);
    llvm::FastMathFlags fmf;
    if ((fd.flags & CBPIR_FN_FAST_MATH) != 0u) {
        fmf.setAllowReassoc(true);
        fmf.setAllowContract(true);
    }
    builder_.setFastMathFlags(fmf);
    fctx.entry_bb = llvm::BasicBlock::Create(ctx_, "entry", fn);
    builder_.SetInsertPoint(fctx.entry_bb);
    dwarf_.set_location(builder_, fctx.sp, fctx.fn_file_id, fn_line, 1u, fctx.fn_file_id);

    // Bind parameters
    unsigned llvm_arg = 0u;
    if (fctx.is_dps_sret) {
        fctx.dps_out_ptr = fn->getArg(0);
        fctx.dps_out_ptr->setName("__dps.out");
        llvm_arg = 1u;
    }
    const bool borrowed = (fd.flags & CBPIR_FN_BORROW_MUT_SELF) != 0u;
    const bool expand_mut_slice = expands_mut_slice_params(fn_id);
    fctx.param_vals.reserve(fd.params_len);
    fctx.param_types.reserve(fd.params_len);
    for (uint32_t pi = 0; pi < fd.params_len; ++pi) {
        const auto& p = view_.fields[fd.params_start + pi];
        const bool is_mut_param = (pi == 0u && borrowed) || (p.flags & CBPIR_FIELDF_SCOPED_MUT) != 0u;
        const bool is_byref_param = is_borrow_byref_param(fn_id, pi);
        std::string_view pname = view_.sym_str(p.name_sym);
        llvm::Value* param_val = nullptr;
        if (!is_mut_param && !is_byref_param && expand_mut_slice && is_mut_slice_type(p.type_id)) {
            llvm::Argument* ptr_arg = fn->getArg(llvm_arg++);
            llvm::Argument* len_arg = fn->getArg(llvm_arg++);
            if (!pname.empty()) {
                ptr_arg->setName(std::string(pname) + "." + std::to_string(pi) + ".ptr");
                len_arg->setName(std::string(pname) + "." + std::to_string(pi) + ".len");
            }
            llvm::Type* slice_ty = types_.get_type(p.type_id, err);
            if (!slice_ty) return false;
            llvm::Value* sl = llvm::PoisonValue::get(slice_ty);
            sl = builder_.CreateInsertValue(sl, ptr_arg, {0u});
            sl = builder_.CreateInsertValue(sl, len_arg, {1u});
            param_val = sl;
        } else {
            llvm::Argument* arg = fn->getArg(llvm_arg++);
            if (!pname.empty()) {
                arg->setName(std::string(pname) + "." + std::to_string(pi));
            }
            param_val = arg;
        }
        fctx.param_vals.push_back(param_val);
        fctx.param_types.push_back(p.type_id);
        if (!fctx.is_raw_ssa && p.name_sym != CBPIR_NONE) {
            if (is_mut_param || is_byref_param) {
                PirTypeLayout pl{};
                if (!types_.get_layout(p.type_id, pl, err)) return false;
                fctx.locals.push_back({p.name_sym, p.type_id, param_val, std::max<uint64_t>(1u, pl.align)});
            } else {
                if (!bind_local(fctx, p.name_sym, p.type_id, {param_val, p.type_id, 0}, err)) return false;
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
    std::vector<uint32_t> export_fns;
    for (uint32_t pi = 0; pi < view_.pod_count; ++pi) {
        const auto& pod = view_.pods[pi];
        if (!fn_is_defined_[pod.fn_id] || !funcs_[pod.fn_id]) continue;
        if (view_.funcs[pod.fn_id].pod_index != pi) continue;
        if (!lower_pod(pod.fn_id, pod, err)) return false;
        if (view_.funcs[pod.fn_id].export_sym != CBPIR_NONE &&
            funcs_[pod.fn_id]->getLinkage() != llvm::GlobalValue::AvailableExternallyLinkage) {
            export_fns.push_back(pod.fn_id);
        }
    }
    for (uint32_t fn_id : export_fns) {
        if (!emit_export_wrapper(fn_id, err)) return false;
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

bool PirLowerer::rewrite_large_aggregates(std::string& err) {
    (void)err;
    const llvm::DataLayout& dl = mod_.getDataLayout();
    auto* void_ty = llvm::Type::getVoidTy(ctx_);
    auto* ptr_ty = types_.ptr_type();
    auto* i32_ty = llvm::Type::getInt32Ty(ctx_);

    struct RewrittenFnInfo {
        llvm::Function* new_fn = nullptr;
        llvm::FunctionType* old_ft = nullptr;
        llvm::FunctionType* new_ft = nullptr;
        bool need_sret = false;
        std::vector<bool> param_indirect;
    };

    auto emit_copy_val_to_ptr = [&](llvm::IRBuilder<>& b, llvm::Value* val, llvm::Value* dst,
                                    uint64_t dst_align,
                                    llvm::SmallVectorImpl<llvm::Instruction*>& dead_loads) {
        if (!val || !dst || llvm::isa<llvm::UndefValue>(val)) return;
        const uint64_t eff_align = std::max<uint64_t>(1u, dst_align);
        llvm::Type* vty = val->getType();
        if (is_large_agg_type(vty)) {
            const uint64_t sz = dl.getTypeAllocSize(vty).getFixedValue();
            if (auto* c = llvm::dyn_cast<llvm::Constant>(val); c && c->isNullValue()) {
                b.CreateMemSet(dst, b.getInt8(0), sz, llvm::Align(eff_align));
                return;
            }
            if (auto* ld = llvm::dyn_cast<llvm::LoadInst>(val)) {
                if (is_safe_load_to_point(ld, b.GetInsertBlock(), b.GetInsertPoint())) {
                    llvm::Value* src = ld->getPointerOperand();
                    if (src != dst) {
                        if (are_provably_disjoint_ptrs(dst, src)) {
                            b.CreateMemCpy(dst, llvm::Align(eff_align), src, ld->getAlign(), sz);
                        } else {
                            b.CreateMemMove(dst, llvm::Align(eff_align), src, ld->getAlign(), sz);
                        }
                    }
                    dead_loads.push_back(ld);
                    return;
                }
            }
        }
        b.CreateAlignedStore(val, dst, llvm::Align(eff_align));
    };

    auto needs_rewrite = [&](llvm::FunctionType* ft) {
        if (ft->isVarArg()) return false;
        if (is_large_agg_type(ft->getReturnType())) return true;
        for (auto* ty : ft->params())
            if (is_large_agg_type(ty)) return true;
        return false;
    };
    auto rewrite_signature = [&](llvm::FunctionType* ft) {
        RewrittenFnInfo info;
        info.old_ft = ft;
        info.need_sret = is_large_agg_type(ft->getReturnType());
        llvm::SmallVector<llvm::Type*, 8> params;
        if (info.need_sret) params.push_back(ptr_ty);
        for (auto* ty : ft->params()) {
            info.param_indirect.push_back(is_large_agg_type(ty));
            params.push_back(info.param_indirect.back() ? ptr_ty : ty);
        }
        auto* ret = info.need_sret ? void_ty : ft->getReturnType();
        info.new_ft = llvm::FunctionType::get(ret, params, false);
        return info;
    };

    // Phase 1: Rewrite eligible Kova functions (defined and declared) with >64B aggregate
    // return values to sret and >64B aggregate by-value parameters to readonly ptr.
    // Deterministic across all packages, shards, Debug (-O0) and Release (-O2/-O3).
    std::unordered_map<llvm::Function*, RewrittenFnInfo> rewritten;
    std::vector<llvm::Function*> old_fns_ordered;
    for (llvm::Function& f : mod_) {
        if (large_abi_candidates_.count(&f) == 0u) continue;
        if (!needs_rewrite(f.getFunctionType())) continue;
        old_fns_ordered.push_back(&f);
        rewritten.emplace(&f, rewrite_signature(f.getFunctionType()));
    }

    llvm::SmallVector<llvm::Instruction*, 64> dead_loads;
    for (llvm::Function* old_fn : old_fns_ordered) {
        auto& info = rewritten[old_fn];
        llvm::FunctionType* old_ft = info.old_ft;
        llvm::Type* old_ret_ty = old_ft->getReturnType();
        auto* new_fn = llvm::Function::Create(info.new_ft, old_fn->getLinkage(), "", &mod_);
        new_fn->takeName(old_fn);
        new_fn->setVisibility(old_fn->getVisibility());
        new_fn->setDSOLocal(old_fn->isDSOLocal());
        new_fn->setCallingConv(old_fn->getCallingConv());
        new_fn->setUnnamedAddr(old_fn->getUnnamedAddr());
        if (old_fn->hasUWTable()) new_fn->setUWTableKind(old_fn->getUWTableKind());
        if (old_fn->hasSection()) new_fn->setSection(old_fn->getSection());
        if (old_fn->hasComdat()) new_fn->setComdat(old_fn->getComdat());

        // Copy attributes cleanly (shifting param indices when sret is prepended).
        const llvm::AttributeList old_attrs = old_fn->getAttributes();
        new_fn->addFnAttrs(llvm::AttrBuilder(ctx_, old_attrs.getFnAttrs()));
        if (!info.need_sret) {
            new_fn->addRetAttrs(llvm::AttrBuilder(ctx_, old_attrs.getRetAttrs()));
        } else {
            const uint64_t ret_align = std::max<uint64_t>(1u, dl.getABITypeAlign(old_ret_ty).value());
            new_fn->addParamAttr(0, llvm::Attribute::NoAlias);
            new_fn->addParamAttr(0, llvm::Attribute::WriteOnly);
            mark_copy_slot(new_fn->getArg(0), dl.getTypeAllocSize(old_ret_ty), true);
            new_fn->addParamAttr(0, llvm::Attribute::NonNull);
            new_fn->addParamAttr(0, llvm::Attribute::NoUndef);
            new_fn->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, old_ret_ty));
            if (ret_align > 1u) {
                new_fn->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(ret_align)));
            }
        }
        const unsigned shift = info.need_sret ? 1u : 0u;
        for (unsigned pi = 0; pi < old_ft->getNumParams(); ++pi) {
            const unsigned ni = pi + shift;
            if (info.param_indirect[pi]) {
                const uint64_t p_align = std::max<uint64_t>(
                    1u, dl.getABITypeAlign(old_ft->getParamType(pi)).value());
                new_fn->addParamAttr(ni, llvm::Attribute::NonNull);
                new_fn->addParamAttr(ni, llvm::Attribute::NoUndef);
                new_fn->addParamAttr(ni, llvm::Attribute::ReadOnly);
                mark_copy_slot(new_fn->getArg(ni), dl.getTypeAllocSize(old_ft->getParamType(pi)), false);
                if (p_align > 1u) {
                    new_fn->addParamAttr(ni, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(p_align)));
                }
            } else {
                new_fn->addParamAttrs(ni, llvm::AttrBuilder(ctx_, old_attrs.getParamAttrs(pi)));
            }
        }

        // Transfer metadata & DWARF subprogram.
        llvm::SmallVector<std::pair<unsigned, llvm::MDNode*>, 4> mds;
        old_fn->getAllMetadata(mds);
        for (const auto& [kind, node] : mds) {
            new_fn->setMetadata(kind, node);
        }
        if (auto* sp = old_fn->getSubprogram()) {
            new_fn->setSubprogram(sp);
            old_fn->setSubprogram(nullptr);
        }

        info.new_fn = new_fn;

        if (!old_fn->isDeclaration()) {
            new_fn->splice(new_fn->begin(), old_fn);

            for (unsigned pi = 0; pi < old_ft->getNumParams(); ++pi) {
                const unsigned ni = pi + shift;
                llvm::Argument* old_arg = old_fn->getArg(pi);
                llvm::Argument* new_arg = new_fn->getArg(ni);
                new_arg->setName(old_arg->getName());
                if (!info.param_indirect[pi]) {
                    old_arg->replaceAllUsesWith(new_arg);
                    continue;
                }
                llvm::Type* pty = old_ft->getParamType(pi);
                const uint64_t psz = dl.getTypeAllocSize(pty).getFixedValue();
                const uint64_t palign = std::max<uint64_t>(1u, dl.getABITypeAlign(pty).value());
                llvm::SmallVector<llvm::StoreInst*, 4> arg_stores;
                for (llvm::User* u : old_arg->users()) {
                    if (auto* st = llvm::dyn_cast<llvm::StoreInst>(u)) {
                        if (st->getValueOperand() == old_arg && !st->isVolatile() && !st->isAtomic()) {
                            arg_stores.push_back(st);
                        }
                    }
                }
                for (llvm::StoreInst* st : arg_stores) {
                    llvm::IRBuilder<> sb(st);
                    sb.SetCurrentDebugLocation(st->getDebugLoc());
                    llvm::Value* dst = st->getPointerOperand();
                    if (llvm::isa<llvm::AllocaInst>(strip_ptr_base(dst))) {
                        sb.CreateMemCpy(dst, st->getAlign(), new_arg, llvm::Align(palign), psz);
                    } else {
                        sb.CreateMemMove(dst, st->getAlign(), new_arg, llvm::Align(palign), psz);
                    }
                    st->eraseFromParent();
                }
                if (!old_arg->use_empty()) {
                    llvm::BasicBlock& entry = new_fn->getEntryBlock();
                    llvm::IRBuilder<> eb(ctx_);
                    auto it = entry.getFirstInsertionPt();
                    if (it != entry.end()) eb.SetInsertPoint(&*it);
                    else eb.SetInsertPoint(&entry);
                    auto* ld = eb.CreateAlignedLoad(pty, new_arg, llvm::Align(palign),
                                                    new_arg->getName() + ".val");
                    old_arg->replaceAllUsesWith(ld);
                }
            }

            if (info.need_sret) {
                llvm::Argument* sret_arg = new_fn->getArg(0);
                sret_arg->setName("__large.sret");
                const uint64_t ret_align = std::max<uint64_t>(1u, dl.getABITypeAlign(old_ret_ty).value());
                llvm::SmallVector<llvm::ReturnInst*, 8> rets;
                for (llvm::BasicBlock& bb : *new_fn) {
                    if (auto* ri = llvm::dyn_cast<llvm::ReturnInst>(bb.getTerminator())) {
                        rets.push_back(ri);
                    }
                }
                for (llvm::ReturnInst* ri : rets) {
                    llvm::IRBuilder<> rb(ri);
                    rb.SetCurrentDebugLocation(ri->getDebugLoc());
                    if (llvm::Value* rv = ri->getReturnValue()) {
                        emit_copy_val_to_ptr(rb, rv, sret_arg, ret_align, dead_loads);
                    }
                    rb.CreateRetVoid();
                    ri->eraseFromParent();
                }
            }
        }
    }

    // Phase 2: Rewrite all direct calls to rewritten functions AND indirect calls
    // with >64B aggregate return or parameter types.
    std::vector<llvm::CallInst*> calls_to_rewrite;
    for (llvm::Function& f : mod_) {
        for (llvm::BasicBlock& bb : f) {
            for (llvm::Instruction& inst : bb) {
                auto* ci = llvm::dyn_cast<llvm::CallInst>(&inst);
                if (!ci || ci->isInlineAsm()) continue;
                if (auto* cf = ci->getCalledFunction()) {
                    if (rewritten.count(cf)) calls_to_rewrite.push_back(ci);
                } else if (ci->isIndirectCall() && !ci->hasFnAttr("keel.c_abi_indirect") &&
                           needs_rewrite(ci->getFunctionType())) {
                    calls_to_rewrite.push_back(ci);
                }
            }
        }
    }

    for (auto* ci : calls_to_rewrite) {
        auto* caller = ci->getFunction();
        auto* old_ft = ci->getFunctionType();
        auto* old_ret_ty = old_ft->getReturnType();
        auto* direct = ci->getCalledFunction();
        const auto info = direct ? rewritten.at(direct) : rewrite_signature(old_ft);
        const bool need_sret = info.need_sret;
        const auto& p_ind = info.param_indirect;
        auto* callee_val = direct ? info.new_fn : ci->getCalledOperand();
        llvm::IRBuilder<> cb(ci);
        cb.SetCurrentDebugLocation(ci->getDebugLoc());
        llvm::SmallVector<llvm::Value*, 8> new_args;
        llvm::AllocaInst* sret_slot = nullptr;
        uint64_t ret_align = 1u;
        if (need_sret) {
            ret_align = std::max<uint64_t>(1u, dl.getABITypeAlign(old_ret_ty).value());
            sret_slot = create_fn_entry_alloca(caller, old_ret_ty, ret_align, "large.sret");
            new_args.push_back(sret_slot);
        }
        for (unsigned pi = 0; pi < ci->arg_size(); ++pi) {
            if (pi < p_ind.size() && p_ind[pi]) {
                llvm::Value* av = ci->getArgOperand(pi);
                llvm::Type* pty = old_ft->getParamType(pi);
                const uint64_t palign = std::max<uint64_t>(1u, dl.getABITypeAlign(pty).value());
                auto* arg_slot = create_fn_entry_alloca(caller, pty, palign, "large.arg");
                emit_copy_val_to_ptr(cb, av, arg_slot, palign, dead_loads);
                new_args.push_back(arg_slot);
            } else {
                new_args.push_back(ci->getArgOperand(pi));
            }
        }

        auto* new_call = cb.CreateCall(info.new_ft, callee_val, new_args);
        new_call->setCallingConv(ci->getCallingConv());
        const llvm::AttributeList old_call_attrs = ci->getAttributes();
        for (const llvm::Attribute& attr : old_call_attrs.getFnAttrs()) {
            new_call->addFnAttr(attr);
        }
        const unsigned shift = need_sret ? 1u : 0u;
        // Rewritten callees only copy values through these hidden ABI pointers.
        auto borrowed = llvm::Attribute::getWithCaptureInfo(ctx_, llvm::CaptureInfo::none());
        if (need_sret) {
            new_call->addParamAttr(0, borrowed);
            new_call->addParamAttr(0, llvm::Attribute::NoAlias);
            new_call->addParamAttr(0, llvm::Attribute::WriteOnly);
            new_call->addParamAttr(0, llvm::Attribute::NonNull);
            new_call->addParamAttr(0, llvm::Attribute::NoUndef);
            new_call->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, old_ret_ty));
            if (ret_align > 1u) {
                new_call->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(ret_align)));
            }
        }
        for (unsigned pi = 0; pi < ci->arg_size(); ++pi) {
            const unsigned ni = pi + shift;
            if (pi < p_ind.size() && p_ind[pi]) {
                const uint64_t palign = std::max<uint64_t>(
                    1u, dl.getABITypeAlign(old_ft->getParamType(pi)).value());
                new_call->addParamAttr(ni, llvm::Attribute::NonNull);
                new_call->addParamAttr(ni, llvm::Attribute::NoUndef);
                new_call->addParamAttr(ni, borrowed);
                new_call->addParamAttr(ni, llvm::Attribute::ReadOnly);
                if (palign > 1u) {
                    new_call->addParamAttr(ni, llvm::Attribute::getWithAlignment(ctx_, llvm::Align(palign)));
                }
            } else {
                for (const llvm::Attribute& attr : old_call_attrs.getParamAttrs(pi)) {
                    new_call->addParamAttr(ni, attr);
                }
            }
        }

        if (need_sret) {
            if (!ci->use_empty()) {
                auto* ld = cb.CreateAlignedLoad(old_ret_ty, sret_slot, llvm::Align(ret_align));
                ci->replaceAllUsesWith(ld);
            }
        } else if (!ci->getType()->isVoidTy()) {
            ci->replaceAllUsesWith(new_call);
        }
        ci->eraseFromParent();
    }

    for (llvm::Instruction* dl_inst : dead_loads) {
        if (dl_inst->getParent() && dl_inst->use_empty()) {
            dl_inst->eraseFromParent();
        }
    }
    dead_loads.clear();

    // Phase 3: Replace non-call uses of old_fn (vtables, closures, fn_addr) and erase old_fn.
    for (llvm::Function* old_fn : old_fns_ordered) {
        llvm::Function* new_fn = rewritten[old_fn].new_fn;
        old_fn->replaceAllUsesWith(new_fn);
        old_fn->eraseFromParent();
    }

    // Phase 4: Iterative large-aggregate load/extract/store/insert -> GEP + memcpy/memset cleanup.
    for (llvm::Function& f : mod_) {
        if (f.isDeclaration()) continue;
        for (int round = 0; round < 4; ++round) {
            bool changed = false;

            // 4a. Rewrite extractvalue(load %Big, ptr %p) -> GEP + load
            llvm::SmallVector<llvm::ExtractValueInst*, 16> evs;
            for (llvm::BasicBlock& bb : f) {
                for (llvm::Instruction& inst : bb) {
                    if (auto* ev = llvm::dyn_cast<llvm::ExtractValueInst>(&inst)) {
                        if (auto* ld = llvm::dyn_cast<llvm::LoadInst>(ev->getAggregateOperand())) {
                            if (is_large_agg_type(ld->getType()) &&
                                is_safe_load_to_point(ld, &bb, ev->getIterator())) {
                                evs.push_back(ev);
                            }
                        }
                    }
                }
            }
            for (llvm::ExtractValueInst* ev : evs) {
                auto* ld = llvm::cast<llvm::LoadInst>(ev->getAggregateOperand());
                llvm::IRBuilder<> eb(ev);
                eb.SetCurrentDebugLocation(ev->getDebugLoc());
                llvm::SmallVector<llvm::Value*, 4> idx;
                idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
                for (unsigned k : ev->indices()) {
                    idx.push_back(llvm::ConstantInt::get(i32_ty, k));
                }
                auto* gep = eb.CreateInBoundsGEP(ld->getType(), ld->getPointerOperand(), idx);
                const llvm::Align field_align = compute_aggregate_field_align(
                    dl, ld->getType(), ev->getType(), idx, ld->getAlign());
                auto* sub_ld = eb.CreateAlignedLoad(ev->getType(), gep, field_align);
                ev->replaceAllUsesWith(sub_ld);
                ev->eraseFromParent();
                changed = true;
            }

            // 4b. Rewrite large-aggregate stores (null -> memset, load -> memcpy/memmove,
            //     insertvalue chain -> base + GEP stores).
            llvm::SmallVector<llvm::StoreInst*, 16> stores;
            for (llvm::BasicBlock& bb : f) {
                for (llvm::Instruction& inst : bb) {
                    if (auto* st = llvm::dyn_cast<llvm::StoreInst>(&inst)) {
                        if (!st->isVolatile() && !st->isAtomic() &&
                            is_large_agg_type(st->getValueOperand()->getType())) {
                            stores.push_back(st);
                        }
                    }
                }
            }
            for (llvm::StoreInst* st : stores) {
                llvm::Value* v = st->getValueOperand();
                llvm::Value* dst = st->getPointerOperand();
                llvm::Type* vty = v->getType();
                const uint64_t sz = dl.getTypeAllocSize(vty).getFixedValue();
                llvm::IRBuilder<> sb(st);
                sb.SetCurrentDebugLocation(st->getDebugLoc());

                if (auto* c = llvm::dyn_cast<llvm::Constant>(v); c && c->isNullValue()) {
                    sb.CreateMemSet(dst, sb.getInt8(0), sz, st->getAlign());
                    st->eraseFromParent();
                    changed = true;
                    continue;
                }
                if (auto* ld = llvm::dyn_cast<llvm::LoadInst>(v)) {
                    if (is_safe_load_to_point(ld, st->getParent(), st->getIterator())) {
                        llvm::Value* src = ld->getPointerOperand();
                        if (src != dst) {
                            if (are_provably_disjoint_ptrs(dst, src)) {
                                sb.CreateMemCpy(dst, st->getAlign(), src, ld->getAlign(), sz);
                            } else {
                                sb.CreateMemMove(dst, st->getAlign(), src, ld->getAlign(), sz);
                            }
                        }
                        st->eraseFromParent();
                        changed = true;
                        continue;
                    }
                }
                if (auto* iv = llvm::dyn_cast<llvm::InsertValueInst>(v)) {
                    llvm::SmallVector<llvm::InsertValueInst*, 8> chain;
                    llvm::Value* base = iv;
                    while (auto* cur = llvm::dyn_cast<llvm::InsertValueInst>(base)) {
                        chain.push_back(cur);
                        base = cur->getAggregateOperand();
                    }
                    bool base_ok = false;
                    if (auto* bc = llvm::dyn_cast<llvm::Constant>(base); bc && bc->isNullValue()) {
                        base_ok = true;
                    } else if (auto* bld = llvm::dyn_cast<llvm::LoadInst>(base);
                               bld && is_safe_load_to_point(bld, st->getParent(), st->getIterator())) {
                        base_ok = true;
                    }
                    if (base_ok && llvm::isa<llvm::AllocaInst>(strip_ptr_base(dst))) {
                        llvm::SmallVector<llvm::Instruction*, 4> tmp_dead;
                        emit_copy_val_to_ptr(sb, base, dst, st->getAlign().value(), tmp_dead);
                        for (auto rit = chain.rbegin(); rit != chain.rend(); ++rit) {
                            llvm::InsertValueInst* cur = *rit;
                            llvm::Value* elem = cur->getInsertedValueOperand();
                            llvm::SmallVector<llvm::Value*, 4> idx;
                            idx.push_back(llvm::ConstantInt::get(i32_ty, 0));
                            for (unsigned k : cur->indices()) {
                                idx.push_back(llvm::ConstantInt::get(i32_ty, k));
                            }
                            auto* gep = sb.CreateInBoundsGEP(vty, dst, idx);
                            const llvm::Align field_align = compute_aggregate_field_align(
                                dl, vty, elem->getType(), idx, st->getAlign());
                            emit_copy_val_to_ptr(sb, elem, gep, field_align.value(), tmp_dead);
                        }
                        st->eraseFromParent();
                        changed = true;
                        continue;
                    }
                }
            }

            // 4c. Erase dead large-aggregate loads and insertvalues.
            llvm::SmallVector<llvm::Instruction*, 16> dead;
            for (llvm::BasicBlock& bb : f) {
                for (auto it = bb.rbegin(); it != bb.rend(); ++it) {
                    llvm::Instruction& inst = *it;
                    if (!inst.use_empty()) continue;
                    if (auto* ld = llvm::dyn_cast<llvm::LoadInst>(&inst)) {
                        if (!ld->isVolatile() && !ld->isAtomic() && is_large_agg_type(ld->getType())) {
                            dead.push_back(ld);
                        }
                    } else if (auto* iv = llvm::dyn_cast<llvm::InsertValueInst>(&inst)) {
                        if (is_large_agg_type(iv->getType())) {
                            dead.push_back(iv);
                        }
                    }
                }
            }
            for (llvm::Instruction* d : dead) {
                if (d->use_empty()) {
                    d->eraseFromParent();
                    changed = true;
                }
            }

            if (!changed) break;
        }
    }
    return true;
}

// A restart in a loop must never destroy a value carried around the backedge.
static void mark_slot(llvm::AllocaInst& slot, llvm::DominatorTree& dom,
                      const llvm::SmallPtrSetImpl<llvm::BasicBlock*>& cyclic) {
    using namespace llvm;
    auto size = slot.getAllocationSize(slot.getModule()->getDataLayout());
    if (!slot.isStaticAlloca() || slot.isArrayAllocation() ||
        !size || size->isScalable() || !size->getFixedValue()) return;
    SmallVector<Value*> work{&slot};
    SmallDenseMap<BasicBlock*, Instruction*, 4> last;
    BasicBlock* root = nullptr;
    Instruction* first = nullptr;
    while (!work.empty()) {
        for (Use& u : work.pop_back_val()->uses()) {
            auto* i = dyn_cast<Instruction>(u.getUser());
            if (!i || !dom.isReachableFromEntry(i->getParent())) return;
            if (isa<GetElementPtrInst, BitCastInst>(i)) {
                work.push_back(i);
            } else if (auto* call = dyn_cast<CallInst>(i)) {
                if (!call->isArgOperand(&u) || call->isMustTailCall() || call->isLifetimeStartOrEnd()) return;
                unsigned n = call->getArgOperandNo(&u);
                auto* fn = call->getCalledFunction();
                // For ordinary mut/borrow arguments require a proof from the actual body.
                bool borrowed = fn && fn->hasExactDefinition() && n < fn->arg_size() &&
                                fn->getArg(n)->getType()->isPointerTy() &&
                                !PointerMayBeCaptured(fn->getArg(n), true);
                StringRef name = fn && fn->isDeclaration() ? fn->getName() : StringRef();
                // Only the input descriptor of cstr is borrowed. Its scratch buffer can escape.
                if (!borrowed && !call->doesNotCapture(n) && !call->paramHasAttr(n, Attribute::ByVal) &&
                    name != "keel_str_value_concat" && name != "keel_str_value_eq" &&
                    !(n == 0 && (name == "keel_str_value_cstr" || name == "keel_str_value_copy"))) return;
            } else if (!isa<LoadInst>(i) && !(isa<StoreInst>(i) && u.getOperandNo() == 1)) {
                return; // Includes pointer stores, PHIs, ptrtoint and returns.
            }
            auto* bb = i->getParent();
            // Once the common dominator moves up, it cannot return to a descendant.
            root = root ? dom.findNearestCommonDominator(root, bb) : bb;
            auto*& end = last[bb];
            if (!end || end->comesBefore(i)) end = i;
            if (bb == root && (!first || first->getParent() != bb || i->comesBefore(first))) first = i;
        }
    }
    if (!root) return;
    // A common dominator with no use of its own only needs a start at its branch.
    if (first->getParent() != root) first = root->getTerminator();
    if (cyclic.contains(root)) {
        auto* st = dyn_cast<StoreInst>(first);
        auto* call = dyn_cast<CallInst>(first);
        auto* mem = dyn_cast<MemIntrinsic>(first);
        auto* len = mem ? dyn_cast<ConstantInt>(mem->getLength()) : nullptr;
        bool store = st && st->getPointerOperand() == &slot &&
                     st->getValueOperand()->getType() == slot.getAllocatedType();
        bool copy = len && mem->getRawDest() == &slot && len->equalsInt(size->getFixedValue()) &&
                    (!isa<MemTransferInst>(mem) || cast<MemTransferInst>(mem)->getRawSource() != &slot);
        bool result = call && call->hasStructRetAttr() && call->paramHasAttr(0, Attribute::WriteOnly) &&
                      call->getArgOperand(0) == &slot;
        if (!store && !copy && !result) return;
    }
    // Walk backwards to the start, stopping there even on backedges. End after
    // the last use only when no successor can reach a use without restarting.
    SmallPtrSet<BasicBlock*, 16> live;
    SmallVector<BasicBlock*> todo;
    for (auto [bb, end] : last) todo.push_back(bb);
    while (!todo.empty()) {
        auto* bb = todo.pop_back_val();
        if (bb != root && live.insert(bb).second) todo.append(pred_begin(bb), pred_end(bb));
    }
    IRBuilder<>(first).CreateLifetimeStart(&slot);
    for (auto [bb, end] : last)
        if (none_of(successors(bb), [&](BasicBlock* s) { return live.contains(s); }))
            IRBuilder<>(end->getNextNode()).CreateLifetimeEnd(&slot);
}

static void mark_lifetimes(llvm::Function& f) {
    llvm::DominatorTree dom(f);
    llvm::SmallPtrSet<llvm::BasicBlock*, 32> cyclic;
    for (auto it = llvm::scc_begin(&f); !it.isAtEnd(); ++it)
        if (it.hasCycle()) cyclic.insert(it->begin(), it->end());
    for (auto& i : f.getEntryBlock())
        if (auto* slot = llvm::dyn_cast<llvm::AllocaInst>(&i)) mark_slot(*slot, dom, cyclic);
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
    if (!rewrite_large_aggregates(err)) return false;
    for (auto& fn : mod_) {
        if (!fn.hasExactDefinition()) continue;
        using A = llvm::Attribute;
        for (auto& arg : fn.args())
            if (arg.getType()->isPointerTy() && arg.getDereferenceableBytes() && !arg.hasAttribute(A::Captures) &&
                !llvm::PointerMayBeCaptured(&arg, true))
                arg.addAttr(A::getWithCaptureInfo(ctx_, llvm::CaptureInfo::none()));
        // Allocation and suspension contracts do not exclude drops or synchronization.
        bool nofree = true, nosync = true, leaf = true;
        for (auto& bb : fn) for (auto& inst : bb) {
            nosync &= !inst.isAtomic() && !inst.isVolatile() && !llvm::isa<llvm::FenceInst>(inst);
            if (auto* call = llvm::dyn_cast<llvm::CallBase>(&inst)) {
                nofree &= call->hasFnAttr(A::NoFree);
                nosync &= call->hasFnAttr(A::NoSync);
                leaf = false;
            }
        }
        if (nofree) fn.addFnAttr(A::NoFree);
        if (nosync) fn.addFnAttr(A::NoSync);
        if (fn.size() != 1) continue;
        auto* ret = llvm::dyn_cast<llvm::ReturnInst>(fn.front().getTerminator());
        if (ret && leaf) fn.addFnAttr(A::WillReturn);
        llvm::Value* value = ret ? ret->getReturnValue() : nullptr;
        if (!value || value->getType()->isAggregateType()) continue;
        // At O0 a parameter may round-trip through a private stack slot.
        if (auto* load = llvm::dyn_cast<llvm::LoadInst>(value)) {
            auto* slot = load->getPointerOperand();
            auto* store = llvm::dyn_cast_or_null<llvm::StoreInst>(load->getPrevNode());
            if (!llvm::isa<llvm::AllocaInst>(slot) || !slot->hasNUses(2) || !store ||
                store->getPointerOperand() != slot || !store->isSimple() || !load->isSimple()) continue;
            value = store->getValueOperand();
        }
        auto* arg = llvm::dyn_cast<llvm::Argument>(value);
        if (arg && !arg->hasByValAttr() && arg->getType() == fn.getReturnType()) arg->addAttr(A::Returned);
    }
    for (auto& f : mod_) if (!f.isDeclaration()) mark_lifetimes(f);
    if (config_.is_windows) {
        // Multiple runtime roots can include the same package. COFF weak
        // externals alone give each copy a different fallback symbol.
        for (auto& object : mod_.global_objects()) {
            if (object.hasWeakODRLinkage() && !object.isDeclaration() && !object.hasComdat())
                object.setComdat(mod_.getOrInsertComdat(object.getName()));
        }
    }
    dwarf_.finalize();
    return true;
}

bool lower_cbpir_to_module(const cbpir::CbpirView& view, const PirLowerConfig& config,
                           llvm::LLVMContext& ctx, llvm::Module& mod, std::string& err) {
    PirLowerer lowerer(view, config, ctx, mod);
    return lowerer.run(err);
}

} // namespace kova::pir
