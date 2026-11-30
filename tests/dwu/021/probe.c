#include <keel/runtime_sdk.h>

#include <stdio.h>
#include <string.h>

#define CHECK(condition) do { \
    if (!(condition)) { \
        fprintf(stderr, "line %d: %s\n", __LINE__, #condition); \
        return 1; \
    } \
} while (0)

_Static_assert(sizeof(keel_str_t) == 24, "String size");
_Static_assert(_Alignof(keel_str_t) == 8, "String alignment");
_Static_assert(sizeof(keel_german_bytes_t) == 24, "German Bytes size");
_Static_assert(offsetof(keel_str_t, u.view.ptr) == 0, "String data slot");
_Static_assert(offsetof(keel_str_t, u.view.owner_island) == 8, "String owner slot");
_Static_assert(offsetof(keel_str_t, u.view.len) == 16, "String length slot");
_Static_assert(offsetof(keel_str_t, u.sso.meta) == 23, "String inline tag");
_Static_assert(offsetof(keel_str_t, u.view.meta) == 23, "String view tag");

static int check_abi(void) {
    const keel_runtime_sdk_abi_t* abi = keel_runtime_sdk_abi();
    CHECK(abi != NULL);
    CHECK(abi->abi_version == KEEL_RUNTIME_SDK_ABI_VERSION);
    CHECK(abi->descriptor_size == sizeof(*abi));
#define FIELD(name, expected) CHECK(abi->name == (expected))
    FIELD(pointer_size, sizeof(void*));
    FIELD(str_size, sizeof(keel_str_t));
    FIELD(str_align, _Alignof(keel_str_t));
    FIELD(str_owner_offset, offsetof(keel_str_t, u.view.owner_island));
    FIELD(str_len_offset, offsetof(keel_str_t, u.view.len));
    FIELD(str_meta_offset, offsetof(keel_str_t, u.sso.meta));
    FIELD(layout_size, sizeof(keel_layout_t));
    FIELD(layout_align, _Alignof(keel_layout_t));
    FIELD(allocator_size, sizeof(keel_allocator_t));
    FIELD(allocator_align, _Alignof(keel_allocator_t));
    FIELD(managed_ref_size, sizeof(keel_managed_ref_t));
    FIELD(managed_ref_generation_offset, offsetof(keel_managed_ref_t, generation));
    FIELD(vec_i64_size, sizeof(keel_vec_i64_t));
    FIELD(vec_i64_len_offset, offsetof(keel_vec_i64_t, len));
    FIELD(map_i64_size, sizeof(keel_map_i64_t));
    FIELD(map_i64_seed_offset, offsetof(keel_map_i64_t, seed));
#undef FIELD
    return 0;
}

static int check_ownership(void) {
    const int64_t live_bytes = keel_rt_audit_live_bytes();
    const int64_t live_handles = keel_rt_audit_live_handles();
    keel_allocator_t allocator = keel_system_allocator();
    keel_alloc_err_t err = KEEL_ALLOC_OOM;
    const keel_layout_t layout = {64, 16};
    void* allocation = allocator.alloc(allocator.ctx, layout, &err);
    CHECK(allocation != NULL && err == KEEL_ALLOC_OK);
    CHECK((uintptr_t)allocation % layout.align == 0);
    memset(allocation, 0x5a, layout.size);
    allocator.free(allocator.ctx, allocation, layout.size, layout.align);

    int64_t bytes = keel_bytes_create_owned(1);
    CHECK(bytes != 0 && !keel_bytes_is_arena_backed(bytes));
    for (int64_t i = 0; i < 256; ++i) CHECK(keel_bytes_push(bytes, i));
    CHECK(keel_bytes_len(bytes) == 256);
    const unsigned char* borrowed = (const unsigned char*)keel_bytes_data(bytes);
    CHECK(borrowed != NULL && borrowed[0] == 0 && borrowed[255] == 255);
    int64_t copy = keel_bytes_slice_owned(bytes, 0, 256);
    CHECK(copy != 0 && keel_bytes_eq(bytes, copy));
    keel_bytes_destroy(bytes);
    /* The owned copy survives destruction of the owner of the borrowed span. */
    for (int64_t i = 0; i < 256; ++i) CHECK(keel_bytes_at(copy, i) == i);
    keel_bytes_destroy(copy);

    static const char text[] = "a string longer than the inline storage capacity";
    keel_chunk_mgr_t* source = keel_chunk_mgr_create(65536);
    keel_chunk_mgr_t* destination = keel_chunk_mgr_create(65536);
    CHECK(source != NULL && destination != NULL);
    bool ok = false;
    keel_mem_push(source);
    keel_str_t original = keel_str_from_utf8((const uint8_t*)text, sizeof(text) - 1, &ok);
    keel_mem_pop();
    CHECK(ok && keel_str_is_island(original));
    CHECK(original.u.view.owner_island == source);
    keel_str_t evacuated = keel_str_evacuate(original, destination);
    CHECK(evacuated.u.view.owner_island == destination);
    CHECK(keel_str_eq(original, evacuated));
    keel_chunk_mgr_dispose(source);
    CHECK(keel_str_len(evacuated) == sizeof(text) - 1);
    CHECK(memcmp(keel_str_data(&evacuated), text, sizeof(text) - 1) == 0);
    /* String values borrow their arena; release is not an owning free. */
    keel_str_release(evacuated);
    keel_chunk_mgr_dispose(destination);

    keel_str_t small = keel_str_from_utf8((const uint8_t*)"C ABI", 5, &ok);
    CHECK(ok && keel_str_is_sso(small) && keel_str_len(small) == 5);
    CHECK(memcmp(keel_str_data(&small), "C ABI", 5) == 0);
    CHECK(keel_rt_audit_live_bytes() == live_bytes);
    CHECK(keel_rt_audit_live_handles() == live_handles);
    return 0;
}

int main(void) {
    if (check_abi() || check_ownership()) return 1;
    puts("installed C runtime SDK: ABI, layouts, ownership OK");
    return 0;
}
