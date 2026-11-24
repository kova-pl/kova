#include "keel/codegen/llvm_backend.hpp"

#include <llvm/IR/IRBuilder.h>
#include <llvm/IR/LLVMContext.h>
#include <llvm/IR/LegacyPassManager.h>
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/MC/TargetRegistry.h>
#include <llvm/Support/CodeGen.h>
#include <llvm/Support/FileSystem.h>
#include <llvm/Support/TargetSelect.h>
#include <llvm/Support/raw_ostream.h>
#include <llvm/Target/TargetMachine.h>
#include <llvm/Target/TargetOptions.h>
#include <llvm/TargetParser/Host.h>
#include <llvm/TargetParser/Triple.h>

#include <cstdlib>
#include <memory>
#include <unordered_map>
#include <vector>

namespace keel::codegen {
namespace {

void ensure_native_target_initialized() {
    static const bool init = [] {
        llvm::InitializeNativeTarget();
        llvm::InitializeNativeTargetAsmPrinter();
        llvm::InitializeNativeTargetAsmParser();
        return true;
    }();
    (void)init;
}

class LlvmLowerer {
public:
    LlvmLowerer(const ir::IrModule& mod, llvm::LLVMContext& ctx)
        : mod_(mod), tp_(*mod.types), ctx_(ctx), builder_(ctx) {
        llvm_mod_ = std::make_unique<llvm::Module>(
            mod.package_name.empty() ? "keel_module" : mod.package_name, ctx_);
    }

    std::unique_ptr<llvm::Module> build(std::string& error_out) {
        declare_runtime();
        declare_types();
        declare_functions();

        bool has_main = false;
        sema::SemTypeId main_ret = tp_.void_type();
        for (const auto& fn : mod_.functions) {
            if (fn.name == "main") {
                has_main = true;
                main_ret = fn.ret_type;
            }
            emit_function(fn);
        }

        if (has_main) {
            emit_c_main_wrapper(main_ret);
        }

        std::string verify_err;
        llvm::raw_string_ostream os(verify_err);
        if (llvm::verifyModule(*llvm_mod_, &os)) {
            error_out = "LLVM IR verification failed:\n" + verify_err;
            return nullptr;
        }
        return std::move(llvm_mod_);
    }

private:
    const ir::IrModule& mod_;
    const sema::TypePool& tp_;
    llvm::LLVMContext& ctx_;
    llvm::IRBuilder<> builder_;
    std::unique_ptr<llvm::Module> llvm_mod_;

    std::unordered_map<sema::SemTypeId, llvm::Type*> type_cache_;
    std::unordered_map<std::string, llvm::Function*> fn_map_;

    // Lexical variable scopes: name -> (alloca ptr, SemTypeId)
    std::vector<std::unordered_map<std::string, std::pair<llvm::AllocaInst*, sema::SemTypeId>>> scopes_;
    // Active loop targets for break / continue
    std::vector<std::pair<llvm::BasicBlock*, llvm::BasicBlock*>> loop_stack_;

    llvm::Function* cur_llvm_fn_ = nullptr;
    sema::SemTypeId cur_fn_ret_ = sema::kInvalidType;

    llvm::PointerType* ptr_ty() { return llvm::PointerType::get(ctx_, 0); }
    llvm::IntegerType* i1_ty() { return llvm::Type::getInt1Ty(ctx_); }
    llvm::IntegerType* i8_ty() { return llvm::Type::getInt8Ty(ctx_); }
    llvm::IntegerType* i32_ty() { return llvm::Type::getInt32Ty(ctx_); }
    llvm::IntegerType* i64_ty() { return llvm::Type::getInt64Ty(ctx_); }
    llvm::Type* f64_ty() { return llvm::Type::getDoubleTy(ctx_); }
    llvm::Type* void_ty() { return llvm::Type::getVoidTy(ctx_); }

    void push_scope() { scopes_.emplace_back(); }
    void pop_scope() { if (!scopes_.empty()) scopes_.pop_back(); }

    llvm::AllocaInst* create_entry_alloca(llvm::Type* ty, const std::string& name) {
        llvm::IRBuilder<> tmp(&cur_llvm_fn_->getEntryBlock(), cur_llvm_fn_->getEntryBlock().begin());
        return tmp.CreateAlloca(ty, nullptr, name);
    }

    std::pair<llvm::AllocaInst*, sema::SemTypeId>* lookup_var(const std::string& name) {
        for (auto it = scopes_.rbegin(); it != scopes_.rend(); ++it) {
            if (auto f = it->find(name); f != it->end()) return &f->second;
        }
        return nullptr;
    }

    llvm::Type* llvm_type(sema::SemTypeId id) {
        if (id >= tp_.size()) return i64_ty();
        if (auto it = type_cache_.find(id); it != type_cache_.end()) return it->second;

        llvm::Type* t = std::visit(
            [&](const auto& v) -> llvm::Type* {
                using T = std::decay_t<decltype(v)>;
                if constexpr (std::is_same_v<T, sema::PrimType>) {
                    switch (v.kind) {
                        case sema::PrimType::Kind::Void: return void_ty();
                        case sema::PrimType::Kind::Bool: return i1_ty();
                        case sema::PrimType::Kind::I64: return i64_ty();
                        case sema::PrimType::Kind::F64: return f64_ty();
                        case sema::PrimType::Kind::String: return ptr_ty();
                        default: return i64_ty();
                    }
                } else if constexpr (std::is_same_v<T, sema::StructTypeSem>) {
                    auto* st = llvm::StructType::create(ctx_, "struct." + v.name);
                    type_cache_[id] = st;
                    std::vector<llvm::Type*> fields;
                    for (const auto& f : v.fields) {
                        llvm::Type* ft = llvm_type(f.type);
                        fields.push_back(ft->isVoidTy() ? static_cast<llvm::Type*>(i8_ty()) : ft);
                    }
                    if (fields.empty()) fields.push_back(i8_ty());
                    st->setBody(fields);
                    return st;
                } else if constexpr (std::is_same_v<T, sema::EnumTypeSem>) {
                    // Tagged enum: { i32 tag, [32 x i8] payload }
                    auto* st = llvm::StructType::create(ctx_, "enum." + v.name);
                    st->setBody({i32_ty(), llvm::ArrayType::get(i8_ty(), 32)});
                    return st;
                } else if constexpr (std::is_same_v<T, sema::ErrorUnionTypeSem>) {
                    // Error union: { i32 member_idx, [40 x i8] payload }
                    auto* st = llvm::StructType::create(ctx_, "errunion." + tp_.mangle(id));
                    st->setBody({i32_ty(), llvm::ArrayType::get(i8_ty(), 40)});
                    return st;
                } else if constexpr (std::is_same_v<T, sema::OptionTypeSem>) {
                    llvm::Type* inner = (tp_.is_unknown(v.inner) || tp_.is_error(v.inner) || v.inner == tp_.void_type())
                                            ? static_cast<llvm::Type*>(i8_ty())
                                            : llvm_type(v.inner);
                    return llvm::StructType::get(ctx_, {i1_ty(), inner});
                } else if constexpr (std::is_same_v<T, sema::ResultTypeSem>) {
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
        decl("keel_println", void_ty(), {ptr_ty()});
        decl("keel_print_str", void_ty(), {ptr_ty()});
        decl("keel_print_i64", void_ty(), {i64_ty()});
        decl("keel_print_f64", void_ty(), {f64_ty()});
        decl("keel_print_bool", void_ty(), {i1_ty()});
        decl("keel_assert_eq", void_ty(), {i64_ty(), i64_ty()});
        decl("keel_str_concat", ptr_ty(), {ptr_ty(), ptr_ty()});
        decl("keel_ctx_push", void_ty(), {i64_ty(), ptr_ty()});
        decl("keel_ctx_pop", void_ty(), {i64_ty()});
        decl("keel_ctx_get", ptr_ty(), {i64_ty()});
    }

    void declare_types() {
        for (auto tid : mod_.enum_types) (void)llvm_type(tid);
        for (auto tid : mod_.struct_types) (void)llvm_type(tid);
    }

    void declare_functions() {
        for (const auto& fn : mod_.functions) {
            std::vector<llvm::Type*> params;
            for (const auto& p : fn.params) params.push_back(llvm_type(p.type));
            auto* ft = llvm::FunctionType::get(llvm_type(fn.ret_type), params, false);
            auto* lfn = llvm::Function::Create(ft, llvm::Function::ExternalLinkage,
                                               "keel_fn_" + fn.name, llvm_mod_.get());
            fn_map_[fn.name] = lfn;
        }
    }

    void emit_c_main_wrapper(sema::SemTypeId main_ret) {
        auto* ft = llvm::FunctionType::get(i32_ty(), {}, false);
        auto* main_fn = llvm::Function::Create(ft, llvm::Function::ExternalLinkage, "main", llvm_mod_.get());
        auto* entry = llvm::BasicBlock::Create(ctx_, "entry", main_fn);
        builder_.SetInsertPoint(entry);
        auto* keel_main = fn_map_["main"];
        if (main_ret == tp_.i64_type()) {
            llvm::Value* r = builder_.CreateCall(keel_main, {});
            builder_.CreateRet(builder_.CreateTrunc(r, i32_ty()));
        } else {
            builder_.CreateCall(keel_main, {});
            builder_.CreateRet(llvm::ConstantInt::get(i32_ty(), 0));
        }
    }

    void emit_function(const ir::IrFunction& fn) {
        cur_llvm_fn_ = fn_map_[fn.name];
        cur_fn_ret_ = fn.ret_type;
        auto* entry = llvm::BasicBlock::Create(ctx_, "entry", cur_llvm_fn_);
        builder_.SetInsertPoint(entry);

        push_scope();
        size_t idx = 0;
        for (auto& arg : cur_llvm_fn_->args()) {
            const auto& p = fn.params[idx++];
            arg.setName(p.name);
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
    }

    void emit_stmts(const std::vector<ir::IrStmtPtr>& stmts) {
        for (const auto& s : stmts) {
            if (builder_.GetInsertBlock()->hasTerminator()) break;
            emit_stmt(*s);
        }
    }

    llvm::Value* emit_lvalue_ptr(const ir::IrExpr& e) {
        if (auto* v = std::get_if<ir::IrVar>(&e.kind)) {
            if (auto* found = lookup_var(v->name)) return found->first;
        } else if (auto* f = std::get_if<ir::IrField>(&e.kind)) {
            llvm::Value* base_ptr = emit_lvalue_ptr(*f->base);
            if (base_ptr) {
                return builder_.CreateStructGEP(llvm_type(f->base->type), base_ptr, f->field_index, f->field + "_ptr");
            }
        }
        return nullptr;
    }

    void emit_stmt(const ir::IrStmt& stmt) {
        std::visit(
            [&](const auto& s) {
                using T = std::decay_t<decltype(s)>;
                if constexpr (std::is_same_v<T, ir::IrLet>) {
                    llvm::Value* val = emit_expr(*s.init);
                    llvm::Type* ty = llvm_type(s.type);
                    if (!ty->isVoidTy() && s.name != "_") {
                        auto* slot = create_entry_alloca(ty, s.name);
                        if (val) builder_.CreateStore(coerce_value(val, s.init->type, s.type), slot);
                        scopes_.back()[s.name] = {slot, s.type};
                    }
                } else if constexpr (std::is_same_v<T, ir::IrAssign>) {
                    llvm::Value* ptr = emit_lvalue_ptr(*s.target);
                    llvm::Value* rhs = emit_expr(*s.value);
                    if (!ptr || !rhs) return;
                    llvm::Type* ty = llvm_type(s.target->type);
                    if (s.op == TokenKind::Eq) {
                        builder_.CreateStore(coerce_value(rhs, s.value->type, s.target->type), ptr);
                    } else {
                        llvm::Value* cur = builder_.CreateLoad(ty, ptr);
                        llvm::Value* res = emit_binary_op(s.op, cur, rhs, s.target->type);
                        builder_.CreateStore(res, ptr);
                    }
                } else if constexpr (std::is_same_v<T, ir::IrReturn>) {
                    if (s.value && cur_fn_ret_ != tp_.void_type()) {
                        llvm::Value* v = emit_expr(*s.value);
                        if (!builder_.GetInsertBlock()->hasTerminator()) {
                            builder_.CreateRet(coerce_value(v, s.value->type, cur_fn_ret_));
                        }
                    } else {
                        if (!builder_.GetInsertBlock()->hasTerminator()) {
                            builder_.CreateRetVoid();
                        }
                    }
                } else if constexpr (std::is_same_v<T, ir::IrExprStmt>) {
                    (void)emit_expr(*s.expr);
                } else if constexpr (std::is_same_v<T, ir::IrBlock>) {
                    push_scope();
                    emit_stmts(s.stmts);
                    pop_scope();
                } else if constexpr (std::is_same_v<T, ir::IrIf>) {
                    llvm::Value* cond = emit_expr(*s.cond);
                    auto* then_bb = llvm::BasicBlock::Create(ctx_, "if.then", cur_llvm_fn_);
                    auto* else_bb = llvm::BasicBlock::Create(ctx_, "if.else", cur_llvm_fn_);
                    auto* merge_bb = llvm::BasicBlock::Create(ctx_, "if.end", cur_llvm_fn_);
                    builder_.CreateCondBr(cond, then_bb, s.else_stmts.empty() ? merge_bb : else_bb);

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
                    builder_.CreateCondBr(cond, body_bb, end_bb);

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
                    builder_.CreateStore(builder_.CreateAdd(cur2, llvm::ConstantInt::get(i64_ty(), 1)), idx_slot);
                    builder_.CreateBr(cond_bb);

                    builder_.SetInsertPoint(end_bb);
                } else if constexpr (std::is_same_v<T, ir::IrBreak>) {
                    if (!loop_stack_.empty()) builder_.CreateBr(loop_stack_.back().second);
                } else if constexpr (std::is_same_v<T, ir::IrContinue>) {
                    if (!loop_stack_.empty()) builder_.CreateBr(loop_stack_.back().first);
                } else if constexpr (std::is_same_v<T, ir::IrContextPop>) {
                    builder_.CreateCall(fn_map_["keel_ctx_pop"],
                                        {llvm::ConstantInt::get(i64_ty(), s.context_type_id)});
                }
            },
            stmt.kind);
    }

    llvm::Value* coerce_value(llvm::Value* v, sema::SemTypeId from_ty, sema::SemTypeId to_ty) {
        if (!v || from_ty == to_ty) return v;
        llvm::Type* dst_t = llvm_type(to_ty);
        if (v->getType() == dst_t) return v;
        // Widen enum into error union if needed
        if (tp_.is_error_union(to_ty)) {
            int idx = tp_.error_union_member_index(to_ty, from_ty);
            if (idx >= 0) {
                return pack_error_union(to_ty, idx, v);
            }
        }
        // Re-pack Result[T, E1] -> Result[T, E1 | E2] or Option[unknown] -> Option[T]
        if (tp_.is_option(to_ty) && tp_.is_option(from_ty)) {
            auto* slot = create_entry_alloca(dst_t, "opt_coerce");
            builder_.CreateStore(llvm::Constant::getNullValue(dst_t), slot);
            llvm::Value* is_some = builder_.CreateExtractValue(v, 0);
            builder_.CreateStore(is_some, builder_.CreateStructGEP(dst_t, slot, 0));
            return builder_.CreateLoad(dst_t, slot);
        }
        if (tp_.is_result(to_ty) && tp_.is_result(from_ty)) {
            const auto& r_from = std::get<sema::ResultTypeSem>(tp_.get(from_ty).kind);
            const auto& r_to = std::get<sema::ResultTypeSem>(tp_.get(to_ty).kind);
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

    llvm::Value* pack_error_union(sema::SemTypeId union_ty, int32_t member_idx, llvm::Value* inner_val) {
        llvm::Type* ut = llvm_type(union_ty);
        auto* slot = create_entry_alloca(ut, "err_union");
        builder_.CreateStore(llvm::Constant::getNullValue(ut), slot);
        builder_.CreateStore(llvm::ConstantInt::get(i32_ty(), member_idx),
                             builder_.CreateStructGEP(ut, slot, 0));
        llvm::Value* payload_ptr = builder_.CreateStructGEP(ut, slot, 1);
        builder_.CreateStore(inner_val, payload_ptr);
        return builder_.CreateLoad(ut, slot);
    }

    llvm::Value* emit_binary_op(TokenKind op, llvm::Value* l, llvm::Value* r, sema::SemTypeId ty) {
        const bool is_fp = (ty == tp_.f64_type());
        switch (op) {
            case TokenKind::Plus:
            case TokenKind::PlusEq:    return is_fp ? builder_.CreateFAdd(l, r) : builder_.CreateAdd(l, r);
            case TokenKind::Minus:
            case TokenKind::MinusEq:   return is_fp ? builder_.CreateFSub(l, r) : builder_.CreateSub(l, r);
            case TokenKind::Star:
            case TokenKind::StarEq:    return is_fp ? builder_.CreateFMul(l, r) : builder_.CreateMul(l, r);
            case TokenKind::Slash:
            case TokenKind::SlashEq:   return is_fp ? builder_.CreateFDiv(l, r) : builder_.CreateSDiv(l, r);
            case TokenKind::Percent:
            case TokenKind::PercentEq: return builder_.CreateSRem(l, r);
            case TokenKind::PlusPlus:  return builder_.CreateCall(fn_map_["keel_str_concat"], {l, r});
            case TokenKind::Amp:
            case TokenKind::AmpEq:     return builder_.CreateAnd(l, r);
            case TokenKind::Pipe:
            case TokenKind::PipeEq:    return builder_.CreateOr(l, r);
            case TokenKind::Caret:
            case TokenKind::CaretEq:   return builder_.CreateXor(l, r);
            case TokenKind::Shl:
            case TokenKind::ShlEq:     return builder_.CreateShl(l, r);
            case TokenKind::Shr:
            case TokenKind::ShrEq:     return builder_.CreateAShr(l, r);
            case TokenKind::EqEq:      return is_fp ? builder_.CreateFCmpOEQ(l, r) : builder_.CreateICmpEQ(l, r);
            case TokenKind::BangEq:    return is_fp ? builder_.CreateFCmpONE(l, r) : builder_.CreateICmpNE(l, r);
            case TokenKind::Lt:        return is_fp ? builder_.CreateFCmpOLT(l, r) : builder_.CreateICmpSLT(l, r);
            case TokenKind::Le:        return is_fp ? builder_.CreateFCmpOLE(l, r) : builder_.CreateICmpSLE(l, r);
            case TokenKind::Gt:        return is_fp ? builder_.CreateFCmpOGT(l, r) : builder_.CreateICmpSGT(l, r);
            case TokenKind::Ge:        return is_fp ? builder_.CreateFCmpOGE(l, r) : builder_.CreateICmpSGE(l, r);
            case TokenKind::AmpAmp:    return builder_.CreateAnd(l, r);
            case TokenKind::PipePipe:  return builder_.CreateOr(l, r);
            default:                   return l;
        }
    }

    llvm::Value* emit_expr(const ir::IrExpr& expr) {
        return std::visit(
            [&](const auto& e) -> llvm::Value* {
                using T = std::decay_t<decltype(e)>;
                if constexpr (std::is_same_v<T, ir::IrIntLit>) {
                    return llvm::ConstantInt::get(i64_ty(), static_cast<uint64_t>(e.value), true);
                } else if constexpr (std::is_same_v<T, ir::IrFloatLit>) {
                    return llvm::ConstantFP::get(f64_ty(), e.value);
                } else if constexpr (std::is_same_v<T, ir::IrStringLit>) {
                    return builder_.CreateGlobalString(e.value);
                } else if constexpr (std::is_same_v<T, ir::IrBoolLit>) {
                    return llvm::ConstantInt::get(i1_ty(), e.value ? 1 : 0);
                } else if constexpr (std::is_same_v<T, ir::IrVoidLit>) {
                    return nullptr;
                } else if constexpr (std::is_same_v<T, ir::IrVar>) {
                    if (auto* found = lookup_var(e.name)) {
                        return builder_.CreateLoad(llvm_type(found->second), found->first, e.name);
                    }
                    return llvm::Constant::getNullValue(llvm_type(expr.type));
                } else if constexpr (std::is_same_v<T, ir::IrEnumLit>) {
                    llvm::Type* et = llvm_type(expr.type);
                    auto* slot = create_entry_alloca(et, "enum_val");
                    builder_.CreateStore(llvm::Constant::getNullValue(et), slot);
                    builder_.CreateStore(llvm::ConstantInt::get(i32_ty(), e.tag),
                                         builder_.CreateStructGEP(et, slot, 0));
                    if (!e.payload.empty()) {
                        llvm::Value* payload_ptr = builder_.CreateStructGEP(et, slot, 1);
                        // Pack tuple payload sequentially (1st element at offset 0, etc.)
                        uint64_t off = 0;
                        for (const auto& pe : e.payload) {
                            llvm::Value* pv = emit_expr(*pe);
                            llvm::Value* gep = builder_.CreateInBoundsGEP(
                                i8_ty(), payload_ptr, llvm::ConstantInt::get(i64_ty(), off));
                            builder_.CreateStore(pv, gep);
                            off += 8;
                        }
                    }
                    return builder_.CreateLoad(et, slot);
                } else if constexpr (std::is_same_v<T, ir::IrWidenError>) {
                    llvm::Value* inner = emit_expr(*e.inner);
                    return pack_error_union(expr.type, e.member_index, inner);
                } else if constexpr (std::is_same_v<T, ir::IrUnary>) {
                    llvm::Value* v = emit_expr(*e.operand);
                    if (e.op == TokenKind::Minus) {
                        return (expr.type == tp_.f64_type()) ? builder_.CreateFNeg(v) : builder_.CreateNeg(v);
                    }
                    if (e.op == TokenKind::Bang) return builder_.CreateNot(v);
                    if (e.op == TokenKind::Tilde) return builder_.CreateNot(v);
                    return v;
                } else if constexpr (std::is_same_v<T, ir::IrBinary>) {
                    llvm::Value* l = emit_expr(*e.lhs);
                    llvm::Value* r = emit_expr(*e.rhs);
                    return emit_binary_op(e.op, l, r, e.lhs->type);
                } else if constexpr (std::is_same_v<T, ir::IrCast>) {
                    llvm::Value* v = emit_expr(*e.expr);
                    if (e.expr->type == tp_.i64_type() && e.target == tp_.f64_type()) {
                        return builder_.CreateSIToFP(v, f64_ty());
                    }
                    if (e.expr->type == tp_.f64_type() && e.target == tp_.i64_type()) {
                        return builder_.CreateFPToSI(v, i64_ty());
                    }
                    if (e.expr->type == tp_.bool_type() && e.target == tp_.i64_type()) {
                        return builder_.CreateZExt(v, i64_ty());
                    }
                    return v;
                } else if constexpr (std::is_same_v<T, ir::IrCall>) {
                    std::string target = e.callee;
                    if (target == "println" || target == "print_str" || target == "print_i64" ||
                        target == "print_f64" || target == "print_bool" || target == "assert_eq") {
                        target = "keel_" + target;
                    }
                    llvm::Function* callee = fn_map_[target];
                    if (!callee) return nullptr;
                    std::vector<llvm::Value*> args;
                    for (size_t i = 0; i < e.args.size(); ++i) {
                        llvm::Value* av = emit_expr(*e.args[i]);
                        args.push_back(av);
                    }
                    llvm::CallInst* ci = builder_.CreateCall(callee, args);
                    return callee->getReturnType()->isVoidTy() ? nullptr : static_cast<llvm::Value*>(ci);
                } else if constexpr (std::is_same_v<T, ir::IrField>) {
                    llvm::Value* bv = emit_expr(*e.base);
                    return builder_.CreateExtractValue(bv, {e.field_index}, e.field);
                } else if constexpr (std::is_same_v<T, ir::IrStructLit>) {
                    llvm::Type* st = llvm_type(expr.type);
                    auto* slot = create_entry_alloca(st, e.struct_name);
                    builder_.CreateStore(llvm::Constant::getNullValue(st), slot);
                    const auto& st_sem = std::get<sema::StructTypeSem>(tp_.get(expr.type).kind);
                    for (const auto& f : e.fields) {
                        uint32_t fidx = 0;
                        sema::SemTypeId fty = tp_.i64_type();
                        for (size_t i = 0; i < st_sem.fields.size(); ++i) {
                            if (st_sem.fields[i].name == f.first) {
                                fidx = static_cast<uint32_t>(i);
                                fty = st_sem.fields[i].type;
                                break;
                            }
                        }
                        llvm::Value* fv = emit_expr(*f.second);
                        builder_.CreateStore(coerce_value(fv, f.second->type, fty),
                                             builder_.CreateStructGEP(st, slot, fidx));
                    }
                    return builder_.CreateLoad(st, slot);
                } else if constexpr (std::is_same_v<T, ir::IrWrap>) {
                    llvm::Type* wt = llvm_type(expr.type);
                    auto* slot = create_entry_alloca(wt, "wrap");
                    builder_.CreateStore(llvm::Constant::getNullValue(wt), slot);
                    if (e.kind == ir::IrWrap::Kind::Ok) {
                        builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 1),
                                             builder_.CreateStructGEP(wt, slot, 0));
                        if (e.value) {
                            const auto& rs = std::get<sema::ResultTypeSem>(tp_.get(expr.type).kind);
                            llvm::Value* v = emit_expr(*e.value);
                            if (v && !tp_.is_unknown(rs.ok) && rs.ok != tp_.void_type()) {
                                builder_.CreateStore(coerce_value(v, e.value->type, rs.ok),
                                                     builder_.CreateStructGEP(wt, slot, 1));
                            }
                        }
                    } else if (e.kind == ir::IrWrap::Kind::Err) {
                        builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 0),
                                             builder_.CreateStructGEP(wt, slot, 0));
                        if (e.value) {
                            const auto& rs = std::get<sema::ResultTypeSem>(tp_.get(expr.type).kind);
                            llvm::Value* v = emit_expr(*e.value);
                            if (v && !tp_.is_unknown(rs.err) && rs.err != tp_.void_type()) {
                                builder_.CreateStore(coerce_value(v, e.value->type, rs.err),
                                                     builder_.CreateStructGEP(wt, slot, 2));
                            }
                        }
                    } else if (e.kind == ir::IrWrap::Kind::Some) {
                        builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 1),
                                             builder_.CreateStructGEP(wt, slot, 0));
                        if (e.value) {
                            const auto& os = std::get<sema::OptionTypeSem>(tp_.get(expr.type).kind);
                            llvm::Value* v = emit_expr(*e.value);
                            if (v && !tp_.is_unknown(os.inner)) {
                                builder_.CreateStore(coerce_value(v, e.value->type, os.inner),
                                                     builder_.CreateStructGEP(wt, slot, 1));
                            }
                        }
                    } else {
                        builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 0),
                                             builder_.CreateStructGEP(wt, slot, 0));
                    }
                    return builder_.CreateLoad(wt, slot);
                } else if constexpr (std::is_same_v<T, ir::IrTry>) {
                    llvm::Value* rv = emit_expr(*e.expr);
                    llvm::Value* is_ok = builder_.CreateExtractValue(rv, 0, "try.is_ok");
                    auto* ok_bb = llvm::BasicBlock::Create(ctx_, "try.ok", cur_llvm_fn_);
                    auto* err_bb = llvm::BasicBlock::Create(ctx_, "try.err", cur_llvm_fn_);
                    builder_.CreateCondBr(is_ok, ok_bb, err_bb);

                    builder_.SetInsertPoint(err_bb);
                    // Execute LIFO defers + context pops before early error return!
                    emit_stmts(e.cleanup_on_err);
                    const auto& in_r = std::get<sema::ResultTypeSem>(tp_.get(e.expr->type).kind);
                    const auto& fn_r = std::get<sema::ResultTypeSem>(tp_.get(cur_fn_ret_).kind);
                    llvm::Value* err_val = builder_.CreateExtractValue(rv, 2, "try.err_val");
                    llvm::Value* widened = coerce_value(err_val, in_r.err, fn_r.err);

                    llvm::Type* ret_t = llvm_type(cur_fn_ret_);
                    auto* ret_slot = create_entry_alloca(ret_t, "try.ret_err");
                    builder_.CreateStore(llvm::Constant::getNullValue(ret_t), ret_slot);
                    builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 0),
                                         builder_.CreateStructGEP(ret_t, ret_slot, 0));
                    builder_.CreateStore(widened, builder_.CreateStructGEP(ret_t, ret_slot, 2));
                    builder_.CreateRet(builder_.CreateLoad(ret_t, ret_slot));

                    builder_.SetInsertPoint(ok_bb);
                    return builder_.CreateExtractValue(rv, 1, "try.ok_val");
                } else if constexpr (std::is_same_v<T, ir::IrOrelse>) {
                    llvm::Value* ov = emit_expr(*e.lhs);
                    llvm::Value* is_some = builder_.CreateExtractValue(ov, 0, "orelse.is_some");
                    llvm::Type* res_t = llvm_type(expr.type);
                    auto* res_slot = create_entry_alloca(res_t, "orelse.res");

                    auto* some_bb = llvm::BasicBlock::Create(ctx_, "orelse.some", cur_llvm_fn_);
                    auto* none_bb = llvm::BasicBlock::Create(ctx_, "orelse.none", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "orelse.end", cur_llvm_fn_);
                    builder_.CreateCondBr(is_some, some_bb, none_bb);

                    builder_.SetInsertPoint(some_bb);
                    builder_.CreateStore(builder_.CreateExtractValue(ov, 1), res_slot);
                    builder_.CreateBr(end_bb);

                    builder_.SetInsertPoint(none_bb);
                    llvm::Value* fb = emit_expr(*e.fallback);
                    if (!builder_.GetInsertBlock()->hasTerminator()) {
                        if (fb) builder_.CreateStore(coerce_value(fb, e.fallback->type, expr.type), res_slot);
                        builder_.CreateBr(end_bb);
                    }

                    builder_.SetInsertPoint(end_bb);
                    return builder_.CreateLoad(res_t, res_slot);
                } else if constexpr (std::is_same_v<T, ir::IrCatch>) {
                    llvm::Value* rv = emit_expr(*e.lhs);
                    llvm::Value* is_ok = builder_.CreateExtractValue(rv, 0, "catch.is_ok");
                    const auto& res_sem = std::get<sema::ResultTypeSem>(tp_.get(e.lhs->type).kind);
                    llvm::Type* ok_t = llvm_type(expr.type);
                    llvm::AllocaInst* res_slot = ok_t->isVoidTy() ? nullptr : create_entry_alloca(ok_t, "catch.res");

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
                        if (e.handler_tail && res_slot) {
                            llvm::Value* hv = emit_expr(*e.handler_tail);
                            if (hv && !builder_.GetInsertBlock()->hasTerminator()) {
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
                    llvm::AllocaInst* res_slot = rt->isVoidTy() ? nullptr : create_entry_alloca(rt, "if.res");

                    auto* then_bb = llvm::BasicBlock::Create(ctx_, "ifx.then", cur_llvm_fn_);
                    auto* else_bb = llvm::BasicBlock::Create(ctx_, "ifx.else", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "ifx.end", cur_llvm_fn_);
                    builder_.CreateCondBr(cond, then_bb, else_bb);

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
                } else if constexpr (std::is_same_v<T, ir::IrMatch>) {
                    llvm::Value* scr_val = emit_expr(*e.scrutinee);
                    llvm::Type* scr_t = llvm_type(e.scrutinee->type);
                    auto* scr_slot = create_entry_alloca(scr_t, "match.scr");
                    builder_.CreateStore(scr_val, scr_slot);

                    llvm::Type* res_t = llvm_type(expr.type);
                    llvm::AllocaInst* res_slot = res_t->isVoidTy() ? nullptr : create_entry_alloca(res_t, "match.res");
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "match.end", cur_llvm_fn_);

                    for (size_t i = 0; i < e.arms.size(); ++i) {
                        const auto& arm = e.arms[i];
                        auto* arm_bb = llvm::BasicBlock::Create(ctx_, "match.arm", cur_llvm_fn_);
                        auto* next_bb = (i + 1 < e.arms.size())
                                            ? llvm::BasicBlock::Create(ctx_, "match.next", cur_llvm_fn_)
                                            : end_bb;

                        llvm::Value* matched = nullptr;
                        switch (arm.pat_kind) {
                            case ir::IrMatchArm::PatKind::Wildcard:
                                matched = llvm::ConstantInt::get(i1_ty(), 1);
                                break;
                            case ir::IrMatchArm::PatKind::Int:
                                matched = builder_.CreateICmpEQ(
                                    scr_val, llvm::ConstantInt::get(i64_ty(), static_cast<uint64_t>(arm.int_val), true));
                                break;
                            case ir::IrMatchArm::PatKind::Bool:
                                matched = builder_.CreateICmpEQ(
                                    scr_val, llvm::ConstantInt::get(i1_ty(), arm.int_val ? 1 : 0));
                                break;
                            case ir::IrMatchArm::PatKind::Some:
                            case ir::IrMatchArm::PatKind::Ok:
                                matched = builder_.CreateExtractValue(scr_val, 0);
                                break;
                            case ir::IrMatchArm::PatKind::None:
                            case ir::IrMatchArm::PatKind::Err:
                                matched = builder_.CreateNot(builder_.CreateExtractValue(scr_val, 0));
                                break;
                            case ir::IrMatchArm::PatKind::EnumVariant: {
                                llvm::Value* tag = builder_.CreateExtractValue(scr_val, 0);
                                matched = builder_.CreateICmpEQ(
                                    tag, llvm::ConstantInt::get(i32_ty(), static_cast<uint32_t>(arm.int_val)));
                                break;
                            }
                            case ir::IrMatchArm::PatKind::ErrorUnionVariant: {
                                llvm::Value* midx = builder_.CreateExtractValue(scr_val, 0);
                                llvm::Value* m_ok = builder_.CreateICmpEQ(
                                    midx, llvm::ConstantInt::get(i32_ty(), static_cast<uint32_t>(arm.union_member_idx)));
                                llvm::Value* payload_ptr = builder_.CreateStructGEP(scr_t, scr_slot, 1);
                                llvm::Value* inner_enum = builder_.CreateLoad(llvm_type(arm.enum_type), payload_ptr);
                                llvm::Value* etag = builder_.CreateExtractValue(inner_enum, 0);
                                llvm::Value* t_ok = builder_.CreateICmpEQ(
                                    etag, llvm::ConstantInt::get(i32_ty(), static_cast<uint32_t>(arm.int_val)));
                                matched = builder_.CreateAnd(m_ok, t_ok);
                                break;
                            }
                        }
                        builder_.CreateCondBr(matched, arm_bb, next_bb);

                        builder_.SetInsertPoint(arm_bb);
                        push_scope();
                        // Bind pattern variables
                        if (!arm.bindings.empty()) {
                            if (arm.pat_kind == ir::IrMatchArm::PatKind::Some ||
                                arm.pat_kind == ir::IrMatchArm::PatKind::Ok) {
                                if (arm.bindings[0] != "_" && !arm.binding_types.empty()) {
                                    llvm::Type* bt = llvm_type(arm.binding_types[0]);
                                    auto* bslot = create_entry_alloca(bt, arm.bindings[0]);
                                    builder_.CreateStore(builder_.CreateExtractValue(scr_val, 1), bslot);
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
                                    if (arm.bindings[bi] != "_") {
                                        llvm::Type* bt = llvm_type(arm.binding_types[bi]);
                                        llvm::Value* gep = builder_.CreateInBoundsGEP(
                                            i8_ty(), payload_ptr, llvm::ConstantInt::get(i64_ty(), off));
                                        llvm::Value* bv = builder_.CreateLoad(bt, gep);
                                        auto* bslot = create_entry_alloca(bt, arm.bindings[bi]);
                                        builder_.CreateStore(bv, bslot);
                                        scopes_.back()[arm.bindings[bi]] = {bslot, arm.binding_types[bi]};
                                    }
                                    off += 8;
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

                        if (next_bb != end_bb) {
                            builder_.SetInsertPoint(next_bb);
                        }
                    }

                    builder_.SetInsertPoint(end_bb);
                    return res_slot ? builder_.CreateLoad(res_t, res_slot) : nullptr;
                } else if constexpr (std::is_same_v<T, ir::IrContextGet>) {
                    llvm::Value* raw_ptr = builder_.CreateCall(
                        fn_map_["keel_ctx_get"], {llvm::ConstantInt::get(i64_ty(), e.context_type_id)});
                    llvm::Value* is_non_null = builder_.CreateICmpNE(
                        raw_ptr, llvm::ConstantPointerNull::get(ptr_ty()));

                    llvm::Type* opt_t = llvm_type(expr.type);
                    auto* opt_slot = create_entry_alloca(opt_t, "ctx.get");
                    builder_.CreateStore(llvm::Constant::getNullValue(opt_t), opt_slot);

                    auto* found_bb = llvm::BasicBlock::Create(ctx_, "ctx.found", cur_llvm_fn_);
                    auto* end_bb = llvm::BasicBlock::Create(ctx_, "ctx.end", cur_llvm_fn_);
                    builder_.CreateCondBr(is_non_null, found_bb, end_bb);

                    builder_.SetInsertPoint(found_bb);
                    builder_.CreateStore(llvm::ConstantInt::get(i1_ty(), 1),
                                         builder_.CreateStructGEP(opt_t, opt_slot, 0));
                    llvm::Value* loaded = builder_.CreateLoad(llvm_type(e.value_type), raw_ptr);
                    builder_.CreateStore(loaded, builder_.CreateStructGEP(opt_t, opt_slot, 1));
                    builder_.CreateBr(end_bb);

                    builder_.SetInsertPoint(end_bb);
                    return builder_.CreateLoad(opt_t, opt_slot);
                } else if constexpr (std::is_same_v<T, ir::IrWithExpr>) {
                    // Push all @context_value structs onto thread-local context stack
                    for (const auto& p : e.pushes) {
                        llvm::Value* val = emit_expr(*p.value);
                        llvm::Type* vt = llvm_type(p.value->type);
                        auto* slot = create_entry_alloca(vt, "with.ctx");
                        builder_.CreateStore(val, slot);
                        builder_.CreateCall(fn_map_["keel_ctx_push"],
                                            {llvm::ConstantInt::get(i64_ty(), p.context_type_id), slot});
                    }

                    push_scope();
                    emit_stmts(e.body_stmts);
                    llvm::Value* tail_val = nullptr;
                    if (e.body_tail && !builder_.GetInsertBlock()->hasTerminator()) {
                        tail_val = emit_expr(*e.body_tail);
                    }
                    pop_scope();

                    // Pop in reverse (LIFO) order on normal scope exit
                    if (!builder_.GetInsertBlock()->hasTerminator()) {
                        for (auto it = e.pushes.rbegin(); it != e.pushes.rend(); ++it) {
                            builder_.CreateCall(fn_map_["keel_ctx_pop"],
                                                {llvm::ConstantInt::get(i64_ty(), it->context_type_id)});
                        }
                    }
                    return tail_val;
                }
                return nullptr;
            },
            expr.kind);
    }
};

}  // namespace

bool LlvmBackend::emit_llvm_ir(const ir::IrModule& mod,
                               std::string& ir_out,
                               std::string& error_out) {
    llvm::LLVMContext ctx;
    LlvmLowerer lowerer(mod, ctx);
    auto llvm_mod = lowerer.build(error_out);
    if (!llvm_mod) return false;

    llvm::raw_string_ostream os(ir_out);
    llvm_mod->print(os, nullptr);
    return true;
}

bool LlvmBackend::compile_object(const ir::IrModule& mod,
                                 const std::string& obj_path,
                                 std::string& error_out) {
    ensure_native_target_initialized();

    llvm::LLVMContext ctx;
    LlvmLowerer lowerer(mod, ctx);
    auto llvm_mod = lowerer.build(error_out);
    if (!llvm_mod) return false;

    const std::string triple_str = llvm::sys::getDefaultTargetTriple();
    const llvm::Triple triple(triple_str);
    llvm_mod->setTargetTriple(triple);

    std::string target_err;
    const llvm::Target* target = llvm::TargetRegistry::lookupTarget(triple, target_err);
    if (!target) {
        error_out = "LLVM lookupTarget failed: " + target_err;
        return false;
    }

    llvm::TargetOptions opt;
    std::unique_ptr<llvm::TargetMachine> tm(
        target->createTargetMachine(triple, "generic", "", opt, llvm::Reloc::PIC_));
    if (!tm) {
        error_out = "LLVM failed to create TargetMachine";
        return false;
    }
    llvm_mod->setDataLayout(tm->createDataLayout());

    std::error_code ec;
    llvm::raw_fd_ostream dest(obj_path, ec, llvm::sys::fs::OF_None);
    if (ec) {
        error_out = "cannot open object output `" + obj_path + "`: " + ec.message();
        return false;
    }

    llvm::legacy::PassManager pass;
    if (tm->addPassesToEmitFile(pass, dest, nullptr, llvm::CodeGenFileType::ObjectFile)) {
        error_out = "LLVM TargetMachine cannot emit object file";
        return false;
    }
    pass.run(*llvm_mod);
    dest.flush();
    return true;
}

bool LlvmBackend::link_executable(const std::string& obj_path,
                                  const std::string& exe_path,
                                  std::string& error_out) {
    const std::string cmd = "cc \"" + obj_path + "\" \"" + std::string(KEEL_RT_LIB_PATH) +
                            "\" -o \"" + exe_path + "\"";
    const int rc = std::system(cmd.c_str());
    if (rc != 0) {
        error_out = "linker failed with exit code " + std::to_string(rc);
        return false;
    }
    return true;
}

}  // namespace keel::codegen
