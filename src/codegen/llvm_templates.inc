    llvm::FunctionCallee platform_function(llvm::StringRef name, llvm::Type* result,
                                          std::initializer_list<llvm::Type*> params, bool variadic = false) {
        return llvm_mod_->getOrInsertFunction(name, llvm::FunctionType::get(result, params, variadic));
    }

    llvm::Value* template_text(std::string_view value) {
        return builder_.CreateGlobalString(value, ".template", 0, llvm_mod_.get());
    }

    void append_template_text(llvm::Value* buffer, llvm::Value* text) {
        builder_.CreateCall(platform_function("keel_buf_push_str", void_ty(), {i64_ty(), ptr_ty()}), {buffer, text});
    }

    void append_template_byte(llvm::Value* buffer, llvm::Value* byte) {
        builder_.CreateCall(platform_function("keel_buf_push_byte", void_ty(), {i64_ty(), i64_ty()}),
                            {buffer, builder_.CreateZExtOrTrunc(byte, i64_ty())});
    }

    void emit_debug_string(llvm::Value* buffer, llvm::Value* text) {
        auto* data = string_data(text);
        auto* end = builder_.CreateGEP(i8_ty(), data, string_length(text));
        append_template_text(buffer, template_text("\""));
        const auto string_byte = [&](unsigned value) { return llvm::ConstantInt::get(i8_ty(), value); };
        auto* start = builder_.GetInsertBlock();
        auto* scan = llvm::BasicBlock::Create(ctx_, "debug.scan", cur_llvm_fn_);
        auto* emit = llvm::BasicBlock::Create(ctx_, "debug.emit", cur_llvm_fn_);
        auto* done = llvm::BasicBlock::Create(ctx_, "debug.done", cur_llvm_fn_);
        builder_.CreateBr(scan);
        builder_.SetInsertPoint(scan);
        auto* cursor = builder_.CreatePHI(ptr_ty(), 2);
        cursor->addIncoming(data, start);
        builder_.CreateCondBr(builder_.CreateICmpEQ(cursor, end), done, emit);
        builder_.SetInsertPoint(emit);
        auto* byte = builder_.CreateLoad(i8_ty(), cursor);
        auto* raw = llvm::BasicBlock::Create(ctx_, "debug.raw", cur_llvm_fn_);
        auto* next = llvm::BasicBlock::Create(ctx_, "debug.next", cur_llvm_fn_);
        auto* escape = builder_.CreateSwitch(byte, raw, 6);
        for (const auto& [value, escaped] : std::initializer_list<std::pair<char, const char*>>{
                {'\0', "\\0"}, {'\n', "\\n"}, {'\r', "\\r"}, {'\t', "\\t"}, {'\\', "\\\\"}, {'"', "\\\""}}) {
            auto* arm = llvm::BasicBlock::Create(ctx_, "debug.escape", cur_llvm_fn_);
            escape->addCase(string_byte(static_cast<unsigned char>(value)), arm);
            builder_.SetInsertPoint(arm);
            append_template_text(buffer, template_text(escaped));
            builder_.CreateBr(next);
        }
        builder_.SetInsertPoint(raw);
        append_template_byte(buffer, byte);
        builder_.CreateBr(next);
        builder_.SetInsertPoint(next);
        cursor->addIncoming(builder_.CreateInBoundsGEP(i8_ty(), cursor, builder_.getInt64(1)), next);
        builder_.CreateBr(scan);
        builder_.SetInsertPoint(done);
        append_template_text(buffer, template_text("\""));
    }

    void emit_template_char(llvm::Value* buffer, llvm::Value* character, bool debug) {
        const auto push = [&](unsigned byte) { append_template_byte(buffer, builder_.getInt32(byte)); };
        auto* done = llvm::BasicBlock::Create(ctx_, "char.done", cur_llvm_fn_);
        if (debug) {
            push('\'');
            auto* encode = llvm::BasicBlock::Create(ctx_, "char.encode", cur_llvm_fn_);
            auto* escape = builder_.CreateSwitch(character, encode, 6);
            for (const auto& [value, escaped] : std::initializer_list<std::pair<char, const char*>>{
                    {'\0', "\\0"}, {'\n', "\\n"}, {'\r', "\\r"}, {'\t', "\\t"},
                    {'\\', "\\\\"}, {'\'', "\\'"}}) {
                auto* arm = llvm::BasicBlock::Create(ctx_, "char.escape", cur_llvm_fn_);
                escape->addCase(builder_.getInt32(static_cast<unsigned char>(value)), arm);
                builder_.SetInsertPoint(arm);
                append_template_text(buffer, template_text(escaped));
                builder_.CreateBr(done);
            }
            builder_.SetInsertPoint(encode);
        }
        const unsigned limits[] = {0x7f, 0x7ff, 0xffff, 0x10ffff};
        const unsigned prefix[] = {0, 0xc0, 0xe0, 0xf0};
        for (unsigned count = 1; count <= 4; ++count) {
            auto* arm = llvm::BasicBlock::Create(ctx_, "char.bytes", cur_llvm_fn_);
            auto* longer = count == 4 ? arm : llvm::BasicBlock::Create(ctx_, "char.longer", cur_llvm_fn_);
            if (count == 4) builder_.CreateBr(arm);
            else builder_.CreateCondBr(builder_.CreateICmpULE(character, builder_.getInt32(limits[count - 1])), arm, longer);
            builder_.SetInsertPoint(arm);
            const auto first = builder_.CreateLShr(character, 6 * (count - 1));
            append_template_byte(buffer, builder_.CreateOr(first, prefix[count - 1]));
            for (unsigned pos = count - 1; pos > 0; --pos) {
                auto* tail = builder_.CreateLShr(character, 6 * (pos - 1));
                append_template_byte(buffer, builder_.CreateOr(builder_.CreateAnd(tail, 63), 128));
            }
            builder_.CreateBr(done);
            builder_.SetInsertPoint(longer);
        }
        builder_.SetInsertPoint(done);
        if (debug) push('\'');
    }

    void append_template_value(llvm::Value* buffer, const ir::IrExpr& expr, std::string_view spec) {
        auto* value = emit_expr(expr);
        if (!value || builder_.GetInsertBlock()->hasTerminator()) return;
        if (expr.type == tp_.string_type()) {
            if (spec == "?") emit_debug_string(buffer, value);
            else island_runtime("keel_buf_push_span", void_ty(),
                {buffer, string_data(value), builder_.CreateZExtOrTrunc(string_length(value), intptr_ty())});
        } else if (expr.type == tp_.bool_type()) {
            append_template_text(buffer, builder_.CreateSelect(value, template_text("true"), template_text("false")));
        } else if (expr.type == tp_.char_type()) {
            emit_template_char(buffer, value, spec == "?");
        } else if (llvm_mod_->getTargetTriple().isWasm() && tp_.is_signed_int(expr.type) &&
                   spec != "x" && spec != "X") {
            builder_.CreateCall(platform_function("keel_buf_push_i64", void_ty(), {i64_ty(), i64_ty()}),
                                {buffer, builder_.CreateSExtOrTrunc(value, i64_ty())});
        } else {
            std::string format;
            if (tp_.is_float_type(expr.type)) {
                format = spec.starts_with('.') ? "%" + std::string(spec) : "%.17g";
                if (value->getType()->isFloatTy()) value = builder_.CreateFPExt(value, f64_ty());
            } else {
                const bool signed_number = tp_.is_signed_int(expr.type) && spec != "x" && spec != "X";
                if (signed_number) value = builder_.CreateSExtOrTrunc(value, i64_ty());
                else value = builder_.CreateZExtOrTrunc(value, i64_ty());
                format = spec == "x" ? "%llx" : spec == "X" ? "%llX" : signed_number ? "%lld" : "%llu";
            }
            // 309 integral digits cover the largest finite f64 in fixed notation.
            constexpr unsigned max_format_bytes = 384;
            auto* temp = create_entry_alloca(llvm::ArrayType::get(i8_ty(), max_format_bytes), "format.scalar");
            auto* size = llvm_mod_->getDataLayout().getIntPtrType(ctx_);
            builder_.CreateCall(platform_function("snprintf", i32_ty(), {ptr_ty(), size, ptr_ty()}, true),
                                {temp, llvm::ConstantInt::get(size, max_format_bytes), template_text(format), value});
            llvm::Value* rendered = temp;
            if (tp_.is_float_type(expr.type) && !spec.starts_with('.')) {
                auto* negative_zero = llvm::ConstantFP::get(f64_ty(), -0.0);
                auto* bits = builder_.CreateBitCast(value, i64_ty());
                auto* negative_zero_bits = builder_.CreateBitCast(negative_zero, i64_ty());
                rendered = builder_.CreateSelect(builder_.CreateICmpEQ(bits, negative_zero_bits),
                    template_text("-0.0"), rendered);
            }
            if (tp_.is_float_type(expr.type)) {
                rendered = builder_.CreateSelect(builder_.CreateFCmpUNO(value, value), template_text("nan"), rendered);
            }
            append_template_text(buffer, rendered);
        }
    }

    llvm::Value* emit_template(const ir::IrTemplate& expr) {
        llvm::BasicBlock* skip = nullptr;
        if (expr.log) {
            auto* value = builder_.CreateCall(platform_function("getenv", ptr_ty(), {ptr_ty()}), {template_text("KEEL_LOG")});
            auto* text = builder_.CreateSelect(builder_.CreateIsNull(value), template_text(""), value);
            auto* comparison = builder_.CreateCall(platform_function("strcmp", i32_ty(), {ptr_ty(), ptr_ty()}),
                                                   {text, template_text("1")});
            auto* write = llvm::BasicBlock::Create(ctx_, "log.enabled", cur_llvm_fn_);
            skip = llvm::BasicBlock::Create(ctx_, "log.end", cur_llvm_fn_);
            builder_.CreateCondBr(builder_.CreateIsNull(comparison), write, skip);
            builder_.SetInsertPoint(write);
        }

        auto* buffer = builder_.CreateCall(platform_function("keel_buf_new", i64_ty(), {}));
        for (size_t index = 0; index < expr.parts.size(); ++index) {
            if (!expr.parts[index].empty()) append_template_text(buffer, template_text(expr.parts[index]));
            if (index == expr.values.size()) continue;
            append_template_value(buffer, *expr.values[index], expr.specs[index]);
            if (builder_.GetInsertBlock()->hasTerminator()) {
                if (skip) builder_.SetInsertPoint(skip);
                return nullptr;
            }
        }
        auto* text = builder_.CreateCall(platform_function("keel_buf_as_str", ptr_ty(), {i64_ty()}), {buffer});
        llvm::Value* result = nullptr;
        if (expr.log) builder_.CreateCall(platform_function("keel_println", void_ty(), {ptr_ty()}), {text});
        else result = copy_string_segment(text, island_runtime("keel_buf_byte_len", intptr_ty(), {buffer}));
        builder_.CreateCall(platform_function("keel_buf_free", void_ty(), {i64_ty()}), {buffer});
        if (skip) {
            builder_.CreateBr(skip);
            builder_.SetInsertPoint(skip);
        }
        return result;
    }

    struct SliceValue { llvm::Value* data; llvm::Value* length; };

    SliceValue slice_value(llvm::Value* value, sema::SemTypeId type) {
        if (type == tp_.string_type() || type == tp_.bytes_type()) {
            return {string_data(value), string_length(value)};
        }
        return {builder_.CreateExtractValue(value, 0), builder_.CreateExtractValue(value, 1)};
    }

    llvm::Type* slice_element(sema::SemTypeId type) {
        const auto* slice = tp_.slice(type);
        return slice ? llvm_type(slice->element) : i8_ty();
    }

    llvm::Value* slice_element_address(const ir::IrSliceByte& expr, bool read_only = false) {
        if (const auto* array = tp_.fixed_array(expr.base->type)) {
            auto* type = llvm_type(expr.base->type);
            auto* base = emit_lvalue_ptr(*expr.base);
            if (!base) {
                auto* value = emit_expr(*expr.base);
                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                if (read_only) base = constant_array(value);
                if (!base) {
                    base = create_entry_alloca(type, "array.index");
                    builder_.CreateStore(value, base);
                }
            }
            auto* index = emit_expr(*expr.index);
            if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
            emit_trap_branch(builder_.CreateICmpUGE(builder_.CreateZExtOrTrunc(index, i64_ty()), builder_.getInt64(array->length)), "array index out of bounds");
            return builder_.CreateInBoundsGEP(type, base, {builder_.getInt64(0), index});
        }
        auto* base = emit_expr(*expr.base);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        const auto slice = slice_value(base, expr.base->type);
        auto* index = emit_expr(*expr.index);
        if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
        emit_trap_branch(builder_.CreateICmpUGE(builder_.CreateZExtOrTrunc(index, i64_ty()),
                                               builder_.CreateZExtOrTrunc(slice.length, i64_ty())),
                         "slice index out of bounds");
        return builder_.CreateInBoundsGEP(slice_element(expr.base->type), slice.data, index);
    }

    llvm::Value* slice_pair(llvm::Type* type, llvm::Value* data, llvm::Value* length) {
        auto* pair = builder_.CreateInsertValue(llvm::UndefValue::get(type), data, 0);
        auto* field = llvm::cast<llvm::StructType>(type)->getElementType(1);
        if (field->isIntegerTy()) length = builder_.CreateZExtOrTrunc(length, field);
        return builder_.CreateInsertValue(pair, length, 1);
    }

    llvm::Value* emit_slice(const ir::IrSliceLit& expr, sema::SemTypeId type) {
        if (tp_.fixed_array(type)) {
            llvm::Value* array = llvm::PoisonValue::get(llvm_type(type));
            for (unsigned i = 0; i < expr.elements.size(); ++i) {
                auto* value = emit_expr(*expr.elements[i]);
                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                const auto element = tp_.fixed_array(type)->element;
                array = builder_.CreateInsertValue(array, coerce_value(value, expr.elements[i]->type, element), i);
            }
            return array;
        }
        auto* count = intptr(expr.elements.size());
        auto* element = slice_element(type);
        llvm::Value* data = llvm::ConstantPointerNull::get(ptr_ty());
        if (!expr.elements.empty()) {
            data = allocate_storage(element, data, expr.elements.size());
            for (size_t i = 0; i < expr.elements.size(); ++i) {
                auto* value = emit_expr(*expr.elements[i]);
                if (builder_.GetInsertBlock()->hasTerminator()) return nullptr;
                auto* address = builder_.CreateInBoundsGEP(element, data, builder_.getInt64(i));
                builder_.CreateAlignedStore(value, address, llvm::Align(1));
            }
        }
        return slice_pair(llvm_type(type), data, count);
    }
