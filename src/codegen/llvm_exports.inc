    struct CAbiPiece {
        llvm::Type* type;
        uint64_t offset = 0;
    };

    struct CAbiArgument {
        llvm::Type* keel_type;
        std::vector<CAbiPiece> native;
        bool indirect = false;
        bool by_value = false;
        bool c_string = false;
        llvm::Attribute::AttrKind extend = llvm::Attribute::None;
    };

    struct CAbiRegisters {
        unsigned integer = 6;
        unsigned floating = 8;
    };

    static bool aggregate_abi(const sema::TypePool& types, sema::SemTypeId type) {
        return std::holds_alternative<sema::StructTypeSem>(types.get(type).kind);
    }

    sema::SemTypeId transparent_field(sema::SemTypeId id) {
        const auto* type = std::get_if<sema::StructTypeSem>(&tp_.get(id).kind);
        if (type && type->transparent) {
            for (const auto& field : type->fields) {
                auto* field_type = llvm_type(field.type);
                if (!field_type->isVoidTy() &&
                    llvm_mod_->getDataLayout().getTypeAllocSize(field_type).getFixedValue() != 0)
                    return transparent_field(field.type);
            }
        }
        return id;
    }

    uint64_t layout_size(llvm::Type* type) const {
        return llvm_mod_->getDataLayout().getTypeAllocSize(type).getFixedValue();
    }

    uint64_t field_offset(llvm::Type* type, unsigned field) {
        const auto& layout = llvm_mod_->getDataLayout();
        const auto found = field_paths_.find(type);
        if (found == field_paths_.end())
            return layout.getStructLayout(llvm::cast<llvm::StructType>(type))->getElementOffset(field);
        uint64_t offset = 0;
        for (auto index : found->second[field]) {
            auto* structure = llvm::cast<llvm::StructType>(type);
            offset += layout.getStructLayout(structure)->getElementOffset(index);
            type = structure->getElementType(index);
        }
        return offset;
    }

    void c_abi_leaves(sema::SemTypeId id, uint64_t offset, std::vector<CAbiPiece>& leaves) {
        if (aggregate_abi(tp_, id)) {
            auto* type = llvm_type(id);
            const auto& fields = std::get<sema::StructTypeSem>(tp_.get(id).kind).fields;
            for (unsigned i = 0; i < fields.size(); ++i)
                c_abi_leaves(fields[i].type, offset + field_offset(type, i), leaves);
        } else if (id != tp_.void_type()) {
            leaves.push_back({llvm_type(id), offset});
        }
    }

    CAbiArgument c_abi_argument(sema::SemTypeId id, bool result, CAbiRegisters& registers) {
        const auto& platform = llvm_mod_->getTargetTriple();
        const bool arm = platform.isAArch64();
        const bool windows = platform.isOSWindows();
        const bool sysv = !arm && !windows && !platform.isWasm();
        auto* keel_type = llvm_type(id);
        CAbiArgument argument{keel_type, {}};
        if (keel_type->isVoidTy()) return argument;
        const auto effective = transparent_field(id);
        if (!aggregate_abi(tp_, effective)) {
            argument.c_string = effective == tp_.string_type();
            auto* physical = argument.c_string ? ptr_ty() : llvm_type(effective);
            argument.native.push_back({physical});
            if (physical->isIntegerTy() && physical->getIntegerBitWidth() < 32 &&
                ((arm && platform.isOSDarwin()) || sysv || (windows && id == tp_.bool_type()))) {
                argument.extend = tp_.is_signed_int(effective) ? llvm::Attribute::SExt : llvm::Attribute::ZExt;
            }
            if (sysv && !result) {
                if (physical->isFloatingPointTy()) registers.floating -= registers.floating > 0;
                else if (physical->isIntegerTy(128)) registers.integer -= registers.integer >= 2 ? 2 : 0;
                else registers.integer -= registers.integer > 0;
            }
            return argument;
        }

        const auto size = layout_size(keel_type);
        if (!size) return argument;
        const auto alignment = llvm_mod_->getDataLayout().getABITypeAlign(keel_type).value();
        const auto i = [&](unsigned bits) { return llvm::IntegerType::get(ctx_, bits); };
        const auto indirect = [&] {
            argument.native = {{ptr_ty()}};
            argument.indirect = true;
            argument.by_value = (sysv || platform.isWasm()) && !result;
            if (sysv && result && registers.integer) --registers.integer;
            return argument;
        };
        if (platform.isWasm()) {
            std::vector<CAbiPiece> leaves;
            c_abi_leaves(id, 0, leaves);
            if (leaves.size() != 1 || leaves.front().offset != 0 ||
                layout_size(leaves.front().type) != size || leaves.front().type->isIntegerTy(128))
                return indirect();
            argument.native = std::move(leaves);
            return argument;
        }
        if (arm) {
            std::vector<CAbiPiece> leaves;
            c_abi_leaves(id, 0, leaves);
            if (!leaves.empty() && leaves.size() <= 4 && leaves.front().type->isFloatingPointTy()) {
                const auto* first = leaves.front().type;
                const auto scalar = layout_size(leaves.front().type);
                bool homogeneous = size == leaves.size() * scalar;
                for (size_t n = 0; n < leaves.size(); ++n)
                    homogeneous &= leaves[n].type == first && leaves[n].offset == n * scalar;
                if (homogeneous) {
                    argument.native.push_back({result ? keel_type : llvm::ArrayType::get(leaves.front().type, leaves.size())});
                    return argument;
                }
            }
            if (size > 16) return indirect();
            if (size <= 8) argument.native.push_back({i(result ? static_cast<unsigned>(size * 8) : 64)});
            else argument.native.push_back({alignment >= 16 ? static_cast<llvm::Type*>(i(128)) : llvm::ArrayType::get(i64_ty(), 2)});
            return argument;
        }
        if (windows) {
            if (size > 8 || !std::has_single_bit(size)) return indirect();
            argument.native.push_back({i(static_cast<unsigned>(size * 8))});
            return argument;
        }
        if (size > 16) return indirect();

        std::vector<CAbiPiece> leaves;
        c_abi_leaves(id, 0, leaves);
        unsigned integers = 0, floats = 0;
        for (uint64_t byte = 0; byte < size; byte += 8) {
            const auto next = byte + 8;
            bool integer = false;
            unsigned singles = 0;
            llvm::Type* fp = nullptr;
            for (const auto& leaf : leaves) {
                if (leaf.offset >= next || leaf.offset + layout_size(leaf.type) <= byte) continue;
                if (leaf.offset % llvm_mod_->getDataLayout().getABITypeAlign(leaf.type).value() != 0) return indirect();
                integer |= !leaf.type->isFloatingPointTy();
                if (leaf.type->isFloatingPointTy()) fp = leaf.type;
                if (leaf.type->isFloatTy()) ++singles;
            }
            if (integer || !fp) {
                argument.native.push_back({i(static_cast<unsigned>(std::min(size - byte, uint64_t{8}) * 8)), byte});
                ++integers;
            } else {
                argument.native.push_back({singles == 2 ? llvm::FixedVectorType::get(fp, 2) : fp, byte});
                ++floats;
            }
        }
        if (!result) {
            if (integers > registers.integer || floats > registers.floating) return indirect();
            registers.integer -= integers;
            registers.floating -= floats;
        }
        return argument;
    }

    static void function_annotations(llvm::Function& function, const ir::IrFunction& fn) {
        using Inline = ir::IrFunction::Inline;
        if (fn.inline_mode == Inline::Hint) function.addFnAttr(llvm::Attribute::InlineHint);
        if (fn.inline_mode == Inline::Always) function.addFnAttr(llvm::Attribute::AlwaysInline);
        if (fn.inline_mode == Inline::Never) function.addFnAttr(llvm::Attribute::NoInline);
        if (fn.cold) function.addFnAttr(llvm::Attribute::Cold);
        if (fn.hot) function.addFnAttr(llvm::Attribute::Hot);
    }

    llvm::Value* byte_offset(llvm::Value* address, uint64_t offset) {
        return offset ? builder_.CreateInBoundsGEP(i8_ty(), address, builder_.getInt64(offset)) : address;
    }

    template<typename Iterator>
    llvm::Value* c_abi_unpack_argument(const CAbiArgument& layout, Iterator& current) {
        if (layout.native.empty()) return llvm::Constant::getNullValue(layout.keel_type);
        if (layout.c_string) {
            auto* value = string_from_c(&*current++);
            if (layout.keel_type == german_text_type()) return value;
            auto* slot = create_entry_alloca(layout.keel_type, "abi.text.argument");
            builder_.CreateStore(llvm::Constant::getNullValue(layout.keel_type), slot);
            builder_.CreateAlignedStore(value, slot, llvm::Align(1));
            return builder_.CreateLoad(layout.keel_type, slot);
        }
        if (layout.indirect)
            return builder_.CreateAlignedLoad(layout.keel_type, &*current++, llvm::Align(1));
        if (layout.native.size() == 1 && layout.native.front().type == layout.keel_type)
            return &*current++;
        uint64_t size = layout_size(layout.keel_type);
        for (const auto& piece : layout.native) size = std::max(size, piece.offset + layout_size(piece.type));
        auto* slot = create_entry_alloca(llvm::ArrayType::get(i8_ty(), size), "abi.argument");
        for (const auto& piece : layout.native)
            builder_.CreateAlignedStore(&*current++, byte_offset(slot, piece.offset), llvm::Align(1));
        return builder_.CreateAlignedLoad(layout.keel_type, slot, llvm::Align(1));
    }

    llvm::Value* c_abi_pack_result(const CAbiArgument& layout, llvm::Type* return_type, llvm::Value* value) {
        if (layout.c_string) {
            if (layout.keel_type != german_text_type()) {
                auto* slot = create_entry_alloca(layout.keel_type, "abi.text.return");
                builder_.CreateStore(value, slot);
                value = builder_.CreateAlignedLoad(german_text_type(), slot, llvm::Align(1));
            }
            return string_address(value);
        }
        if (return_type == layout.keel_type) return value;
        uint64_t size = layout_size(layout.keel_type);
        for (const auto& piece : layout.native) size = std::max(size, piece.offset + layout_size(piece.type));
        auto* buffer = create_entry_alloca(llvm::ArrayType::get(i8_ty(), size), "abi.return");
        builder_.CreateMemSet(buffer, builder_.getInt8(0), intptr(size), llvm::Align(1));
        builder_.CreateAlignedStore(value, buffer, llvm::Align(1));
        if (layout.native.size() == 1) return builder_.CreateAlignedLoad(return_type, buffer, llvm::Align(1));
        llvm::Value* packed = llvm::UndefValue::get(return_type);
        for (unsigned i = 0; i < layout.native.size(); ++i) {
            const auto& piece = layout.native[i];
            auto* item = builder_.CreateAlignedLoad(piece.type, byte_offset(buffer, piece.offset), llvm::Align(1));
            packed = builder_.CreateInsertValue(packed, item, i);
        }
        return packed;
    }

    void emit_c_export(const ir::IrFunction& fn, llvm::Function* implementation) {
        CAbiRegisters registers;
        const auto result = c_abi_argument(fn.ret_type, true, registers);
        std::vector<CAbiArgument> params;
        std::vector<llvm::Type*> abi_params;
        if (result.indirect) abi_params.push_back(ptr_ty());
        for (const auto& parameter : fn.params) {
            auto layout = c_abi_argument(parameter.type, false, registers);
            for (const auto& piece : layout.native) abi_params.push_back(piece.type);
            params.push_back(std::move(layout));
        }
        llvm::Type* ret = void_ty();
        if (!result.indirect && !result.native.empty()) {
            if (result.native.size() == 1) ret = result.native.front().type;
            else {
                std::vector<llvm::Type*> pieces;
                for (const auto& piece : result.native) pieces.push_back(piece.type);
                ret = llvm::StructType::get(ctx_, pieces);
            }
        }
        auto* signature = llvm::FunctionType::get(ret, abi_params, false);
        auto* wrapper = llvm::Function::Create(signature, llvm::Function::ExternalLinkage, fn.export_symbol, llvm_mod_.get());
        wrapper->setVisibility(llvm::GlobalValue::DefaultVisibility);
        if (llvm_mod_->getTargetTriple().isWasm())
            wrapper->addFnAttr("wasm-export-name", wrapper->getName());
        if (llvm_mod_->getTargetTriple().isOSWindows())
            wrapper->setDLLStorageClass(llvm::GlobalValue::DLLExportStorageClass);
        function_annotations(*wrapper, fn);
        const auto& module_layout = llvm_mod_->getDataLayout();
        if (result.indirect) {
            wrapper->addParamAttr(0, llvm::Attribute::getWithStructRetType(ctx_, result.keel_type));
            wrapper->addParamAttr(0, llvm::Attribute::getWithAlignment(ctx_, module_layout.getABITypeAlign(result.keel_type)));
        } else if (result.extend != llvm::Attribute::None) {
            wrapper->addRetAttr(result.extend);
        }
        unsigned index = result.indirect ? 1 : 0;
        for (const auto& parameter : params) {
            if (parameter.by_value) {
                wrapper->addParamAttr(index, llvm::Attribute::getWithByValType(ctx_, parameter.keel_type));
                wrapper->addParamAttr(index, llvm::Attribute::getWithAlignment(ctx_,
                    std::max(llvm_mod_->getTargetTriple().isWasm() ? llvm::Align(1) : llvm::Align(8),
                             module_layout.getABITypeAlign(parameter.keel_type))));
            } else if (parameter.extend != llvm::Attribute::None) {
                wrapper->addParamAttr(index, parameter.extend);
            }
            index += static_cast<unsigned>(parameter.native.size());
        }

        cur_llvm_fn_ = wrapper;
        auto* entry = llvm::BasicBlock::Create(ctx_, "entry", wrapper);
        builder_.SetInsertPoint(entry);
        auto next = wrapper->arg_begin();
        auto* sret = result.indirect ? &*next++ : nullptr;
        std::vector<llvm::Value*> args;
        for (const auto& parameter : params) args.push_back(c_abi_unpack_argument(parameter, next));
        auto* value = builder_.CreateCall(implementation, args);
        if (sret) {
            builder_.CreateAlignedStore(value, sret, module_layout.getABITypeAlign(result.keel_type));
            builder_.CreateRetVoid();
        } else if (ret->isVoidTy()) {
            builder_.CreateRetVoid();
        } else {
            builder_.CreateRet(c_abi_pack_result(result, ret, value));
        }
    }

    // The host and the self-hosted compiler link these two entry points
    // directly. Their published signatures use C strings.
    void emit_stage1_host_text_entry(const ir::IrFunction& fn, llvm::Function* implementation,
                                     llvm::StringRef symbol) {
        std::vector<llvm::Type*> params;
        for (const auto& parameter : fn.params)
            params.push_back(german_text(parameter.type) ? ptr_ty() : llvm_type(parameter.type));
        auto* signature = llvm::FunctionType::get(ptr_ty(), params, false);
        auto* wrapper = llvm::Function::Create(signature, llvm::Function::ExternalLinkage, symbol, llvm_mod_.get());
        llvm::IRBuilderBase::InsertPointGuard saved(builder_);
        builder_.SetInsertPoint(llvm::BasicBlock::Create(ctx_, "entry", wrapper));
        auto* saved_function = std::exchange(cur_llvm_fn_, wrapper);
        std::vector<llvm::Value*> args;
        for (auto& arg : wrapper->args())
            args.push_back(german_text(fn.params[arg.getArgNo()].type) ? string_from_c(&arg) : &arg);
        builder_.CreateRet(string_address(builder_.CreateCall(implementation, args)));
        cur_llvm_fn_ = saved_function;
    }
