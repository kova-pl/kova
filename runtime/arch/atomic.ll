; Native implementations of the intrinsics reserved by compiler/rt_atomic_intrinsics.kova.

define hidden i32 @__kovar_llvm_atomic_load_u32_relaxed(i64 %addr) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %val = load atomic i32, ptr %ptr monotonic, align 4
  ret i32 %val
}

define hidden i32 @__kovar_llvm_atomic_load_u32_acquire(i64 %addr) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %val = load atomic i32, ptr %ptr acquire, align 4
  ret i32 %val
}

define hidden i32 @__kovar_llvm_atomic_load_u32_seq_cst(i64 %addr) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %val = load atomic i32, ptr %ptr seq_cst, align 4
  ret i32 %val
}

define hidden i64 @__kovar_llvm_atomic_load_u64_relaxed(i64 %addr) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %val = load atomic i64, ptr %ptr monotonic, align 8
  ret i64 %val
}

define hidden i64 @__kovar_llvm_atomic_load_u64_acquire(i64 %addr) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %val = load atomic i64, ptr %ptr acquire, align 8
  ret i64 %val
}

define hidden i64 @__kovar_llvm_atomic_load_u64_seq_cst(i64 %addr) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %val = load atomic i64, ptr %ptr seq_cst, align 8
  ret i64 %val
}

define hidden void @__kovar_llvm_atomic_store_u32_relaxed(i64 %addr, i32 %val) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  store atomic i32 %val, ptr %ptr monotonic, align 4
  ret void
}

define hidden void @__kovar_llvm_atomic_store_u32_release(i64 %addr, i32 %val) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  store atomic i32 %val, ptr %ptr release, align 4
  ret void
}

define hidden void @__kovar_llvm_atomic_store_u32_seq_cst(i64 %addr, i32 %val) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  store atomic i32 %val, ptr %ptr seq_cst, align 4
  ret void
}

define hidden void @__kovar_llvm_atomic_store_u64_relaxed(i64 %addr, i64 %val) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  store atomic i64 %val, ptr %ptr monotonic, align 8
  ret void
}

define hidden void @__kovar_llvm_atomic_store_u64_release(i64 %addr, i64 %val) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  store atomic i64 %val, ptr %ptr release, align 8
  ret void
}

define hidden void @__kovar_llvm_atomic_store_u64_seq_cst(i64 %addr, i64 %val) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  store atomic i64 %val, ptr %ptr seq_cst, align 8
  ret void
}

define hidden i64 @__kovar_llvm_atomic_fetch_add_u64_acq_rel(i64 %addr, i64 %delta) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %prev = atomicrmw add ptr %ptr, i64 %delta acq_rel, align 8
  ret i64 %prev
}

define hidden i32 @__kovar_llvm_atomic_fetch_sub_u32_acq_rel(i64 %addr, i32 %delta) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %prev = atomicrmw sub ptr %ptr, i32 %delta acq_rel, align 4
  ret i32 %prev
}

define hidden i1 @__kovar_llvm_atomic_cmpxchg_u64_acq_rel(i64 %addr, i64 %exp, i64 %des, i64 %out_addr) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %pair = cmpxchg ptr %ptr, i64 %exp, i64 %des acq_rel acquire, align 8
  %old = extractvalue { i64, i1 } %pair, 0
  %ok = extractvalue { i64, i1 } %pair, 1
  %has_out = icmp ne i64 %out_addr, 0
  br i1 %has_out, label %write_old, label %done
write_old:
  %out_ptr = inttoptr i64 %out_addr to ptr
  store i64 %old, ptr %out_ptr, align 8
  br label %done
done:
  ret i1 %ok
}

define hidden i1 @__kovar_llvm_atomic_cmpxchg_u32_acq_rel(i64 %addr, i32 %exp, i32 %des, i64 %out_addr) alwaysinline nounwind {
entry:
  %ptr = inttoptr i64 %addr to ptr
  %pair = cmpxchg ptr %ptr, i32 %exp, i32 %des acq_rel acquire, align 4
  %old = extractvalue { i32, i1 } %pair, 0
  %ok = extractvalue { i32, i1 } %pair, 1
  %has_out = icmp ne i64 %out_addr, 0
  br i1 %has_out, label %write_old, label %done
write_old:
  %out_ptr = inttoptr i64 %out_addr to ptr
  store i32 %old, ptr %out_ptr, align 4
  br label %done
done:
  ret i1 %ok
}

define hidden void @__kovar_llvm_atomic_fence_acq_rel() alwaysinline nounwind {
entry:
  fence acq_rel
  ret void
}
