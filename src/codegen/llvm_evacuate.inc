    llvm::Value* evacuate_value(llvm::Value* value, sema::SemTypeId type) {
        if (!tp_.contains_island_buffer(type)) return value;
        auto found = evacuation_helpers_.find(type);
        if (found == evacuation_helpers_.end()) {
            auto* layout = llvm_type(type);
            auto* signature = llvm::FunctionType::get(layout, {layout}, false);
            auto* helper = llvm::Function::Create(signature, llvm::GlobalValue::InternalLinkage,
                "keel_evacuate." + tp_.mangle(type), llvm_mod_.get());
            // Register the helper before lowering child types, including Vec[T]
            // where T can contain another Vec[T].
            evacuation_helpers_.emplace(type, helper);
            {
                llvm::IRBuilderBase::InsertPointGuard restore(builder_);
                auto* previous_function = std::exchange(cur_llvm_fn_, helper);
                builder_.SetInsertPoint(llvm::BasicBlock::Create(ctx_, "entry", helper));
                builder_.SetCurrentDebugLocation({});
                builder_.CreateRet(evacuate_layout(helper->getArg(0), type));
                cur_llvm_fn_ = previous_function;
            }
            return builder_.CreateCall(helper, {value});
        }
        return builder_.CreateCall(found->second, {value});
    }

    void evacuate_range(llvm::Value* source, llvm::Value* destination, llvm::Value* length,
                        sema::SemTypeId element, uint64_t stride) {
        auto* type = llvm_type(element);
        if (type->isVoidTy() || llvm_mod_->getDataLayout().getTypeStoreSize(type).isZero()) return;
        const auto align = natural_alignment(type);
        auto* start = builder_.GetInsertBlock();
        auto* test = llvm::BasicBlock::Create(ctx_, "copy.test", cur_llvm_fn_);
        auto* copy = llvm::BasicBlock::Create(ctx_, "copy.element", cur_llvm_fn_);
        auto* end = llvm::BasicBlock::Create(ctx_, "copy.end", cur_llvm_fn_);
        builder_.CreateBr(test);
        builder_.SetInsertPoint(test);
        auto* index = builder_.CreatePHI(i64_ty(), 2);
        index->addIncoming(builder_.getInt64(0), start);
        builder_.CreateCondBr(builder_.CreateICmpULT(index, length), copy, end);
        builder_.SetInsertPoint(copy);
        auto* offset = builder_.CreateMul(index, builder_.getInt64(stride));
        auto* item = builder_.CreateAlignedLoad(type, builder_.CreateGEP(i8_ty(), source, offset), align);
        auto* saved = evacuate_value(item, element);
        builder_.CreateAlignedStore(saved, builder_.CreateGEP(i8_ty(), destination, offset), align);
        auto* next = builder_.CreateAdd(index, builder_.getInt64(1));
        index->addIncoming(next, builder_.GetInsertBlock());
        builder_.CreateBr(test);
        builder_.SetInsertPoint(end);
    }

    llvm::Value* evacuate_vec(llvm::Value* value, sema::SemTypeId element) {
        auto* source = extract_field(value, 0);
        emit_trap_branch(builder_.CreateIsNull(source), "invalid source Vec");
        auto* length = island_runtime("keel_typed_buf_len", i64_ty(), {source});
        auto* capacity = island_runtime("keel_typed_buf_cap", i64_ty(), {source});
        auto* type = llvm_type(element);
        const uint64_t alignment = type->isVoidTy() ? 1 : natural_alignment(type).value();
        const uint64_t size = type->isVoidTy() ? 1 : llvm_mod_->getDataLayout().getTypeAllocSize(type).getFixedValue();
        const auto stride = llvm::alignTo(std::max<uint64_t>(size, 1), alignment);
        const auto limit = static_cast<uint64_t>(std::numeric_limits<int64_t>::max()) / stride;
        auto* invalid = builder_.CreateOr(builder_.CreateICmpUGT(length, capacity),
                                          builder_.CreateICmpUGT(length, builder_.getInt64(limit)));
        emit_trap_branch(invalid, "invalid source Vec extent");
        auto* copied = island_runtime("keel_typed_buf_create", i64_ty(),
                                      {builder_.getInt64(stride), builder_.getInt64(alignment), length});
        emit_trap_branch(builder_.CreateIsNull(copied), "Vec evacuation allocation failed");
        auto* source_data = island_runtime("keel_typed_buf_data", i64_ty(), {source});
        auto* copied_data = island_runtime("keel_typed_buf_data", i64_ty(), {copied});
        evacuate_range(builder_.CreateIntToPtr(source_data, ptr_ty()), builder_.CreateIntToPtr(copied_data, ptr_ty()),
                       length, element, stride);
        island_runtime("keel_typed_buf_set_len", void_ty(), {copied, length});
        return builder_.CreateInsertValue(value, copied, {0});
    }

    llvm::Value* evacuate_collection(llvm::Value* source, const sema::StructTypeSem& collection,
                                      std::string_view insert) {
        const auto method = [&](std::string_view name, llvm::ArrayRef<llvm::Value*> args) {
            return builder_.CreateCall(fn_map_.at(collection.name + "__" + std::string(name)), args);
        };
        auto* length = method("iter_len", {source});
        auto* capacity = collection.generic_name == "BoundedVec" ? extract_field(source, 1) : length;
        auto* destination = method("with_capacity", {capacity});
        auto* start = builder_.GetInsertBlock();
        auto* test = llvm::BasicBlock::Create(ctx_, "copy.test", cur_llvm_fn_);
        auto* body = llvm::BasicBlock::Create(ctx_, "copy.entry", cur_llvm_fn_);
        auto* end = llvm::BasicBlock::Create(ctx_, "copy.end", cur_llvm_fn_);
        builder_.CreateBr(test);
        builder_.SetInsertPoint(test);
        auto* index = builder_.CreatePHI(i64_ty(), 2);
        index->addIncoming(builder_.getInt64(0), start);
        builder_.CreateCondBr(builder_.CreateICmpULT(index, length), body, end);
        builder_.SetInsertPoint(body);
        auto* entry = method("iter_get", {source, index});
        const auto element = collection.type_arguments.front();
        if (collection.generic_name == "HashMap") {
            auto* key = evacuate_value(extract_field(entry, 0), element);
            auto* value = evacuate_value(extract_field(entry, 1), collection.type_arguments[1]);
            method(insert, {destination, key, value});
        } else {
            auto* value = evacuate_value(entry, element);
            method(insert, {destination, value});
        }
        index->addIncoming(builder_.CreateAdd(index, builder_.getInt64(1)), builder_.GetInsertBlock());
        builder_.CreateBr(test);
        builder_.SetInsertPoint(end);
        return destination;
    }

    llvm::Value* evacuate_wrapped(llvm::Value* value, sema::SemTypeId yes, sema::SemTypeId no) {
        auto* slot = create_entry_alloca(value->getType(), "copy.result");
        auto* yes_branch = llvm::BasicBlock::Create(ctx_, "copy.present", cur_llvm_fn_);
        auto* no_branch = llvm::BasicBlock::Create(ctx_, "copy.absent", cur_llvm_fn_);
        auto* end = llvm::BasicBlock::Create(ctx_, "copy.end", cur_llvm_fn_);
        builder_.CreateCondBr(builder_.CreateExtractValue(value, 0), yes_branch, no_branch);
        const auto copy = [&](llvm::BasicBlock* block, sema::SemTypeId type, unsigned index) {
            builder_.SetInsertPoint(block);
            llvm::Value* result = value;
            if (tp_.contains_island_buffer(type)) {
                auto* payload = evacuate_value(builder_.CreateExtractValue(value, index), type);
                result = builder_.CreateInsertValue(value, payload, index);
            }
            builder_.CreateStore(result, slot);
            builder_.CreateBr(end);
        };
        copy(yes_branch, yes, 1);
        copy(no_branch, no, 2);
        builder_.SetInsertPoint(end);
        return builder_.CreateLoad(value->getType(), slot);
    }

    llvm::Value* evacuate_tagged(llvm::Value* value,
                                 const std::vector<std::vector<sema::SemTypeId>>& variants) {
        auto* layout = value->getType();
        auto* slot = create_entry_alloca(layout, "copy.tagged");
        builder_.CreateStore(value, slot);
        auto* tag = builder_.CreateExtractValue(value, 0);
        auto* payload = builder_.CreateStructGEP(layout, slot, 1);
        auto* end = llvm::BasicBlock::Create(ctx_, "copy.end", cur_llvm_fn_);
        auto* dispatch = builder_.CreateSwitch(tag, end, variants.size());
        for (size_t index = 0; index < variants.size(); ++index) {
            const auto& fields = variants[index];
            if (std::ranges::none_of(fields, [&](auto field) { return tp_.contains_island_buffer(field); }))
                continue;
            auto* branch = llvm::BasicBlock::Create(ctx_, "copy.variant", cur_llvm_fn_);
            dispatch->addCase(llvm::ConstantInt::get(llvm::cast<llvm::IntegerType>(tag->getType()), index), branch);
            builder_.SetInsertPoint(branch);
            uint64_t offset = 0;
            for (auto type : fields) {
                auto* field = llvm_type(type);
                if (field->isVoidTy()) continue;
                if (tp_.contains_island_buffer(type)) {
                    auto* address = builder_.CreateGEP(i8_ty(), payload, builder_.getInt64(offset));
                    auto* item = builder_.CreateAlignedLoad(field, address, llvm::Align(1));
                    builder_.CreateAlignedStore(evacuate_value(item, type), address, llvm::Align(1));
                }
                offset += enum_payload_slot_size(field);
            }
            builder_.CreateBr(end);
        }
        builder_.SetInsertPoint(end);
        return builder_.CreateLoad(layout, slot);
    }

    llvm::Value* evacuate_layout(llvm::Value* value, sema::SemTypeId type) {
        if (german_text(type)) return evacuate_text(value);
        const auto& kind = tp_.get(type).kind;
        if (const auto* structure = std::get_if<sema::StructTypeSem>(&kind)) {
            if (structure->defining_pkg == "std.bytes" && structure->name == "Bytes") {
                auto* source = extract_field(value, 0);
                emit_trap_branch(builder_.CreateIsNull(source), "invalid source byte buffer");
                auto* copy = island_runtime("keel_bytes_evacuate", i64_ty(), {source});
                emit_trap_branch(builder_.CreateIsNull(copy), "byte buffer evacuation allocation failed");
                auto* result = builder_.CreateInsertValue(value, copy, {0});
                result = builder_.CreateInsertValue(result,
                    island_runtime("keel_bytes_inline_address", i64_ty(), {copy}), {1});
                return builder_.CreateInsertValue(result,
                    island_runtime("keel_bytes_owner", i64_ty(), {copy}), {2});
            }
            if (tp_.heap_collection(type)) {
                if (structure->generic_name == "Vec")
                    return evacuate_vec(value, structure->type_arguments.front());
                if (const auto insert = sema::evacuation_insert_method(structure->generic_name); !insert.empty())
                    return evacuate_collection(value, *structure, insert);
            }
            auto* layout = value->getType();
            auto* slot = create_entry_alloca(layout, "copy.record");
            builder_.CreateStore(value, slot);
            for (size_t i = 0; i < structure->fields.size(); ++i) {
                const auto field = structure->fields[i].type;
                if (!tp_.contains_island_buffer(field)) continue;
                auto* old = extract_field(value, static_cast<unsigned>(i));
                auto* copied = evacuate_value(old, field);
                builder_.CreateAlignedStore(copied, field_address(layout, slot, static_cast<unsigned>(i)), llvm::Align(1));
            }
            return builder_.CreateLoad(layout, slot);
        }
        if (const auto* array = std::get_if<sema::FixedArraySem>(&kind)) {
            auto* layout = value->getType();
            auto* slot = create_entry_alloca(layout, "copy.array");
            builder_.CreateStore(value, slot);
            const auto stride = llvm_mod_->getDataLayout().getTypeAllocSize(llvm_type(array->element)).getFixedValue();
            evacuate_range(slot, slot, builder_.getInt64(array->length), array->element, stride);
            return builder_.CreateLoad(layout, slot);
        }
        if (const auto* option = std::get_if<sema::OptionTypeSem>(&kind))
            return evacuate_wrapped(value, option->inner, sema::kInvalidType);
        if (const auto* result = std::get_if<sema::ResultTypeSem>(&kind))
            return evacuate_wrapped(value, result->ok, result->err);
        std::vector<std::vector<sema::SemTypeId>> variants;
        if (const auto* enumeration = std::get_if<sema::EnumTypeSem>(&kind)) {
            for (const auto& variant : enumeration->variants) variants.push_back(variant.payload_types);
        } else if (const auto* error_union = std::get_if<sema::ErrorUnionTypeSem>(&kind)) {
            for (auto member : error_union->members) variants.push_back({member});
        }
        return evacuate_tagged(value, variants);
    }

    llvm::Value* emit_evacuate(const ir::IrEvacuate& evacuation) {
        auto* value = emit_expr(*evacuation.value);
        const auto type = evacuation.value->type;
        if (builder_.GetInsertBlock()->hasTerminator() || !tp_.contains_island_buffer(type)) return value;
        if (evacuation.use_outer_manager)
            builder_.CreateCall(fn_map_.at("keel_mem_push"), {evacuation_destinations_.back()});
        auto* copied = evacuate_value(value, type);
        if (evacuation.use_outer_manager) builder_.CreateCall(fn_map_.at("keel_mem_pop"), {});
        return copied;
    }
