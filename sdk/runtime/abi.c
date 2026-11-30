#include "keel/runtime_sdk.h"

_Static_assert(sizeof(keel_str_t) == 24, "String ABI size");
_Static_assert(_Alignof(keel_str_t) == 8, "String ABI alignment");
_Static_assert(offsetof(keel_str_t, u.view.owner_island) == 8, "String owner ABI");
_Static_assert(offsetof(keel_str_t, u.view.len) == 16, "String length ABI");
_Static_assert(offsetof(keel_str_t, u.sso.meta) == 23, "String tag ABI");
_Static_assert(sizeof(keel_german_bytes_t) == sizeof(keel_str_t), "Bytes ABI");
_Static_assert(sizeof(keel_runtime_sdk_abi_t) == 18 * sizeof(uint32_t), "SDK descriptor ABI");

const keel_runtime_sdk_abi_t* keel_runtime_sdk_abi(void) {
    static const keel_runtime_sdk_abi_t abi = {
        KEEL_RUNTIME_SDK_ABI_VERSION,
        sizeof(keel_runtime_sdk_abi_t),
        sizeof(void*),
        sizeof(keel_str_t),
        _Alignof(keel_str_t),
        offsetof(keel_str_t, u.view.owner_island),
        offsetof(keel_str_t, u.view.len),
        offsetof(keel_str_t, u.sso.meta),
        sizeof(keel_layout_t),
        _Alignof(keel_layout_t),
        sizeof(keel_allocator_t),
        _Alignof(keel_allocator_t),
        sizeof(keel_managed_ref_t),
        offsetof(keel_managed_ref_t, generation),
        sizeof(keel_vec_i64_t),
        offsetof(keel_vec_i64_t, len),
        sizeof(keel_map_i64_t),
        offsetof(keel_map_i64_t, seed),
    };
    return &abi;
}
