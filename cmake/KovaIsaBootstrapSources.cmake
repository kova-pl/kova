# Closed explicit allowlist of allocation-free L1 `packages/kova_isa/` primitives
# permitted inside the Stage-1 bootstrap compiler closure.
#
# STRICTLY EXCLUDED (never add here):
#   - L2 Vec-backed buffers/emitters: core.kova, aarch64.kova, x86_64.kova, metadata.kova, isa.kova
#   - L3 executable memory & linker: exec_mem.kova, linker.kova
#
# Enforced statically by `scripts/audit_isa_boundaries.py` and
# `scripts/audit_stage1_boundaries.py`.

set(KOVA_ISA_L1_DIR "${CMAKE_CURRENT_SOURCE_DIR}/packages/kova_isa/x/isa")

set(KOVA_ISA_L1_SOURCES
    "${KOVA_ISA_L1_DIR}/types.kova"
    "${KOVA_ISA_L1_DIR}/aarch64_types.kova"
    "${KOVA_ISA_L1_DIR}/x86_64_types.kova"
    "${KOVA_ISA_L1_DIR}/aarch64_enc.kova"
    "${KOVA_ISA_L1_DIR}/x86_64_enc.kova"
    "${KOVA_ISA_L1_DIR}/fixup.kova"
    "${KOVA_ISA_L1_DIR}/metadata_types.kova"
)

foreach(_kova_isa_l1_file IN LISTS KOVA_ISA_L1_SOURCES)
    if(NOT EXISTS "${_kova_isa_l1_file}")
        message(FATAL_ERROR "Missing required Kova ISA L1 bootstrap source: ${_kova_isa_l1_file}")
    endif()
endforeach()
