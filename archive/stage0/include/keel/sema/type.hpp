#pragma once

#include "keel/kir/type.hpp"

namespace keel::sema {

using keel::RefCap;
using kir::SemTypeId;
using kir::kInvalidType;
using kir::PrimType;
using kir::StructFieldSem;
using kir::StructTypeSem;
using kir::ConstScalarSem;
using kir::FixedArraySem;
using kir::evacuation_insert_method;
using kir::SliceTypeSem;
using kir::HeapRefSem;
using kir::RawPointerSem;
using kir::EnumVariantSem;
using kir::EnumTypeSem;
using kir::ErrorUnionTypeSem;
using kir::EnumVariantLookup;
using kir::OptionTypeSem;
using kir::KeyTypeSem;
using kir::ResultTypeSem;
using kir::DynTraitSem;
using kir::FnTypeSem;
using kir::TypeVariableSem;
using kir::SemType;
using kir::TypePool;
using kir::c_layout_type;
using kir::c_abi_type;

}  // namespace keel::sema
