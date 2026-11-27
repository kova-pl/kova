    void pattern_test(llvm::Value* condition, llvm::BasicBlock* failure) {
        auto* next = llvm::BasicBlock::Create(ctx_, "pattern.pass", cur_llvm_fn_);
        builder_.CreateCondBr(condition, next, failure);
        builder_.SetInsertPoint(next);
    }

    void pattern_bindings(const sema::PatternBindings& bindings) {
        for (const auto& [name, binding] : bindings) {
            auto* type = llvm_type(binding.type);
            if (!type->isVoidTy()) scopes_.back()[name] = {create_entry_alloca(type, name), binding.type};
        }
    }

    void match_pattern(const sema::CheckedPattern& pattern, llvm::Value* value, llvm::BasicBlock* failure) {
        using Kind = sema::CheckedPattern::Kind;
        switch (pattern.kind) {
            case Kind::Any: return;
            case Kind::Bind:
                if (value && !value->getType()->isVoidTy()) {
                    auto* slot = scopes_.back().at(pattern.binding).first;
                    builder_.CreateStore(value, slot);
                }
                return;
            case Kind::Literal: {
                auto* type = llvm::cast<llvm::IntegerType>(value->getType());
                llvm::Value* literal = llvm::ConstantInt::get(type, pattern.value,
                                                            tp_.is_signed_int(pattern.type));
                pattern_test(builder_.CreateICmpEQ(value, literal), failure);
                return;
            }
            case Kind::Struct:
                for (size_t i = 0; i < pattern.children.size(); ++i) {
                    if (pattern.children[i].kind != Kind::Any && pattern.children[i].type != tp_.void_type())
                        match_pattern(pattern.children[i], extract_field(value, static_cast<unsigned>(i)), failure);
                }
                return;
            case Kind::Or: {
                auto* joined = llvm::BasicBlock::Create(ctx_, "pattern.or.success", cur_llvm_fn_);
                for (size_t i = 0; i < pattern.children.size(); ++i) {
                    const bool last = i + 1 == pattern.children.size();
                    auto* next = last ? failure : llvm::BasicBlock::Create(ctx_, "pattern.or.next", cur_llvm_fn_);
                    match_pattern(pattern.children[i], value, next);
                    builder_.CreateBr(joined);
                    if (!last) builder_.SetInsertPoint(next);
                }
                builder_.SetInsertPoint(joined);
                return;
            }
            case Kind::Variant:
                match_variant(pattern, value, failure);
                return;
            case Kind::Slice:
                match_slice(pattern, value, failure);
                return;
        }
    }

    void match_variant(const sema::CheckedPattern& pattern, llvm::Value* value, llvm::BasicBlock* failure) {
        using Kind = sema::CheckedPattern::Kind;
        if (tp_.is_option(pattern.type) || tp_.is_result(pattern.type)) {
            auto* present = option_present(value);
            pattern_test(pattern.value ? present : builder_.CreateNot(present), failure);
            if (!pattern.children.empty() && pattern.children.front().kind != Kind::Any &&
                pattern.children.front().type != tp_.void_type()) {
                auto* item = pattern.value ? option_payload(value) : builder_.CreateExtractValue(value, 2);
                match_pattern(pattern.children.front(), item, failure);
            }
            return;
        }

        auto* type = llvm_type(pattern.owner);
        const bool is_union = tp_.is_error_union(pattern.type);
        if (is_union) {
            const auto member_id = tp_.error_union_member_index(pattern.type, pattern.owner);
            auto* tag = builder_.CreateExtractValue(value, 0);
            pattern_test(builder_.CreateICmpEQ(tag, builder_.getInt32(member_id)), failure);
            auto* holder = create_entry_alloca(value->getType(), "pattern.union");
            builder_.CreateStore(value, holder);
            auto* packed = builder_.CreateStructGEP(value->getType(), holder, 1);
            value = builder_.CreateAlignedLoad(type, packed, llvm::Align(1));
        }
        auto* tag = builder_.CreateExtractValue(value, 0);
        pattern_test(builder_.CreateICmpEQ(tag, llvm::ConstantInt::get(tag->getType(), pattern.value)), failure);
        if (std::ranges::all_of(pattern.children, [](const auto& item) { return item.kind == Kind::Any; })) return;
        auto* slot = create_entry_alloca(type, "pattern.enum");
        builder_.CreateStore(value, slot);
        auto* data = builder_.CreateStructGEP(type, slot, 1);
        uint64_t offset = 0;
        for (const auto& item : pattern.children) {
            auto* item_type = llvm_type(item.type);
            if (item_type->isVoidTy()) continue;
            if (item.kind != Kind::Any) {
                auto* address = builder_.CreateInBoundsGEP(i8_ty(), data, builder_.getInt64(offset));
                auto* payload = builder_.CreateAlignedLoad(item_type, address, llvm::Align(1));
                match_pattern(item, payload, failure);
            }
            offset += enum_payload_slot_size(item_type);
        }
    }

    llvm::Value* copy_string_segment(llvm::Value* data, llvm::Value* length) {
        auto* allocated = builder_.CreateCall(fn_map_.at("keel_arena_alloc"),
            {llvm::ConstantPointerNull::get(ptr_ty()), builder_.CreateAdd(length, builder_.getInt64(1))});
        builder_.CreateMemCpy(allocated, llvm::Align(1), data, llvm::Align(1),
                              builder_.CreateZExtOrTrunc(length, intptr_ty()));
        builder_.CreateStore(builder_.getInt8(0), builder_.CreateInBoundsGEP(i8_ty(), allocated, length));
        return allocated;
    }

    void match_slice(const sema::CheckedPattern& pattern, llvm::Value* value, llvm::BasicBlock* failure) {
        using Kind = sema::CheckedPattern::Kind;
        const auto slice = slice_value(value, pattern.type);
        auto* length_type = llvm::cast<llvm::IntegerType>(slice.length->getType());
        auto* minimum = llvm::ConstantInt::get(length_type, pattern.value);
        pattern_test(pattern.rest ? builder_.CreateICmpUGE(slice.length, minimum) :
            builder_.CreateICmpEQ(slice.length, minimum), failure);
        auto* rest_width = pattern.rest ? builder_.CreateSub(slice.length, minimum) : nullptr;
        auto* element = slice_element(pattern.type);
        uint64_t offset = 0;
        for (size_t i = 0; i < pattern.children.size(); ++i) {
            const auto& item = pattern.children[i];
            const bool rest = pattern.rest && i == *pattern.rest;
            const bool segment = rest || pattern.widths[i] != 1 || item.type !=
                (tp_.slice(pattern.type) ? tp_.slice(pattern.type)->element : tp_.u8_type());
            if (item.kind != Kind::Any) {
                llvm::Value* index = llvm::ConstantInt::get(length_type, offset);
                if (pattern.rest && i > *pattern.rest) index = builder_.CreateAdd(index, rest_width);
                auto* data = builder_.CreateGEP(element, slice.data, index, "pattern.element");
                if (segment) {
                    auto* length = rest ? rest_width : llvm::ConstantInt::get(length_type, pattern.widths[i]);
                    auto* narrowed = item.type == tp_.string_type() ? copy_string_segment(data, length) :
                        slice_pair(llvm_type(item.type), data, length);
                    match_pattern(item, narrowed, failure);
                } else {
                    match_pattern(item, builder_.CreateAlignedLoad(element, data, llvm::Align(1)), failure);
                }
            }
            offset += pattern.widths[i];
        }
    }
