// Legacy keel_llvm_bridge_* forwarding shims strictly for materializing the
// pinned v0.5.0 portable bitcode seed (stage1_seed.bc -> kova-seed).
// Never linked into Stage-1 kova or libkova_llvm_bridge.

#include "llvm_bridge.h"

int32_t keel_llvm_bridge_worker_entry(const char* request_path) {
    return kova_llvm_bridge_worker_entry(request_path);
}

int64_t keel_llvm_bridge_gzip_size(const uint8_t* data, int64_t size) {
    return kova_llvm_bridge_gzip_size(data, size);
}

kova_llvm_bridge_status keel_llvm_bridge_wasm_symbols(
    const char* path, const char* output_path, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_wasm_symbols(path, output_path, error);
}

kova_llvm_bridge_status keel_llvm_bridge_default_host_triple(char* buf, size_t cap) {
    return kova_llvm_bridge_default_host_triple(buf, cap);
}

kova_llvm_bridge_status keel_llvm_bridge_host_cpu_profile(char* buf, size_t cap) {
    return kova_llvm_bridge_host_cpu_profile(buf, cap);
}

int32_t keel_llvm_bridge_is_host_target(const char* triple) {
    return kova_llvm_bridge_is_host_target(triple);
}

kova_llvm_bridge_status keel_llvm_bridge_canonical_layout_target(
    const char* triple, char* buf, size_t cap) {
    return kova_llvm_bridge_canonical_layout_target(triple, buf, cap);
}

kova_llvm_bridge_status keel_llvm_bridge_layout_query(
    const char* triple,
    const char* ir_decls,
    const char* type_name,
    uint64_t* out_size,
    uint64_t* out_align,
    char* out_field_offsets_json,
    size_t json_cap,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_layout_query(
        triple, ir_decls, type_name, out_size, out_align, out_field_offsets_json, json_cap, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_create(
    const kova_llvm_bridge_cgu_options* options,
    kova_llvm_bridge_cgu** out_cgu,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_create(options, out_cgu, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_create_with_cpu(
    const kova_llvm_bridge_cgu_options* options,
    const char* target_cpu,
    kova_llvm_bridge_cgu** out_cgu,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_create_with_cpu(options, target_cpu, out_cgu, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_get_target_info(
    const kova_llvm_bridge_cgu* cgu,
    kova_llvm_bridge_target_info* out_target,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_get_target_info(cgu, out_target, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_load_ir(
    kova_llvm_bridge_cgu* cgu,
    const char* ir,
    size_t ir_size,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_load_ir(cgu, ir, ir_size, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_lower_pir(
    kova_llvm_bridge_cgu* cgu,
    const uint8_t* pir_blob,
    size_t pir_size,
    const kova_llvm_bridge_pir_options* options,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_lower_pir(cgu, pir_blob, pir_size, options, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_load_portable_bitcode(
    kova_llvm_bridge_cgu* cgu, const char* path, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_load_portable_bitcode(cgu, path, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_optimize(
    kova_llvm_bridge_cgu* cgu, uint32_t opt_level, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_optimize(cgu, opt_level, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_optimize_sanitized(
    kova_llvm_bridge_cgu* cgu,
    uint32_t opt_level,
    uint32_t sanitizer,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_optimize_sanitized(cgu, opt_level, sanitizer, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_run_coroutine_passes(
    kova_llvm_bridge_cgu* cgu, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_run_coroutine_passes(cgu, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_ir(
    kova_llvm_bridge_cgu* cgu, const char* output_path, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_emit_ir(cgu, output_path, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_bitcode(
    kova_llvm_bridge_cgu* cgu,
    const char* output_path,
    uint32_t thin_lto,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_emit_bitcode(cgu, output_path, thin_lto, error);
}

kova_llvm_bridge_status keel_llvm_bridge_cgu_emit_object(
    kova_llvm_bridge_cgu* cgu,
    const char* output_path,
    const char* split_dwarf_output_path,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_cgu_emit_object(cgu, output_path, split_dwarf_output_path, error);
}

void keel_llvm_bridge_cgu_destroy(kova_llvm_bridge_cgu* cgu) {
    kova_llvm_bridge_cgu_destroy(cgu);
}

kova_llvm_bridge_status keel_llvm_bridge_write_archive(
    const char* output_path,
    const char* const* member_paths,
    size_t member_count,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_write_archive(output_path, member_paths, member_count, error);
}

kova_llvm_bridge_status keel_llvm_bridge_link_native(
    const kova_llvm_bridge_link_options* options, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_link_native(options, error);
}

kova_llvm_bridge_status keel_llvm_bridge_link_wasm(
    const kova_llvm_bridge_link_options* options, kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_link_wasm(options, error);
}

kova_llvm_bridge_status keel_llvm_bridge_jitlink_hotpatch(
    const char* object_path,
    const char* uds_socket_path,
    const char* entry_symbol,
    uint32_t slot_index,
    uint64_t addr_hint,
    uint64_t* out_entry_addr,
    uint64_t* out_epoch,
    kova_llvm_bridge_error* error) {
    return kova_llvm_bridge_jitlink_hotpatch(
        object_path,
        uds_socket_path,
        entry_symbol,
        slot_index,
        addr_hint,
        out_entry_addr,
        out_epoch,
        error);
}

kova_llvm_bridge_status keel_llvm_bridge_jit_run_objects(
    const char* const* object_paths,
    size_t object_count,
    const char* runtime_dylib_path,
    int argc,
    const char* const* argv,
    int* out_exit_code,
    char* error_buf) {
    return kova_llvm_bridge_jit_run_objects(
        object_paths, object_count, runtime_dylib_path, argc, argv, out_exit_code, error_buf);
}
