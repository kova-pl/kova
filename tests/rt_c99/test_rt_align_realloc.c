#include "../../runtime/native/rt_mem_internal.h"

#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

void* keel_mem_sys_pal_alloc(size_t align, size_t bytes);
void* keel_mem_sys_pal_realloc(void* ptr, size_t old_bytes, size_t align, size_t new_bytes);
void keel_mem_sys_pal_free(void* ptr, size_t align);

#define ARRAY_COUNT(items) (sizeof(items) / sizeof((items)[0]))

static const size_t alignments[] = {1, 2, 4, 8, 16, 32, 64, 4096};

static void check(bool condition, const char* message) {
    if (condition) return;
    fprintf(stderr, "FAIL: %s\n", message);
    abort();
}

static unsigned char pattern_byte(size_t index) {
    return (unsigned char)((index * 197u + 0x5au) & 0xffu);
}

static void fill_pattern(unsigned char* bytes, size_t begin, size_t end) {
    for (size_t index = begin; index < end; ++index) bytes[index] = pattern_byte(index);
}

static bool pattern_matches(const unsigned char* bytes, size_t size) {
    for (size_t index = 0; index < size; ++index) {
        if (bytes[index] != pattern_byte(index)) return false;
    }
    return true;
}

static void check_alignment(const void* ptr, size_t align) {
    check(ptr != NULL, "allocation succeeds");
    check(((uintptr_t)ptr & (align - 1)) == 0, "allocation meets requested alignment");
}

static void test_realloc_grow_shrink(void) {
    for (size_t index = 0; index < ARRAY_COUNT(alignments); ++index) {
        const size_t align = alignments[index];
        const size_t old_size = align > 2 ? align - 1 : 1;
        const size_t grown_size = align == 1 ? 101 : align * 3 + 1;
        const size_t shrunk_size = align < 4 ? 3 : align + align / 2 + 1;

        void* ptr = keel_mem_sys_pal_alloc(align, old_size);
        check_alignment(ptr, align);
        fill_pattern(ptr, 0, old_size);
        check(pattern_matches(ptr, old_size), "initial bytes are readable");

        void* grown = keel_mem_sys_pal_realloc(ptr, old_size, align, grown_size);
        check_alignment(grown, align);
        check(pattern_matches(grown, old_size), "grow preserves existing bytes");
        fill_pattern(grown, old_size, grown_size);
        check(pattern_matches(grown, grown_size), "grown allocation accepts all bytes");

        void* shrunk = keel_mem_sys_pal_realloc(grown, grown_size, align, shrunk_size);
        check_alignment(shrunk, align);
        check(pattern_matches(shrunk, shrunk_size), "shrink preserves retained bytes");
        keel_mem_sys_pal_free(shrunk, align);
    }
}

static void test_odd_sizes(void) {
    const size_t sizes[] = {1, 3, 7, 17, 31, 65, 257, 4097};
    for (size_t align_index = 0; align_index < ARRAY_COUNT(alignments); ++align_index) {
        for (size_t size_index = 0; size_index < ARRAY_COUNT(sizes); ++size_index) {
            const size_t align = alignments[align_index];
            const size_t size = sizes[size_index];
            unsigned char* ptr = keel_mem_sys_pal_alloc(align, size);
            check_alignment(ptr, align);
            fill_pattern(ptr, 0, size);
            check(pattern_matches(ptr, size), "odd-sized allocation preserves its bytes");
            keel_mem_sys_pal_free(ptr, align);
        }
    }
}

static void test_zero_and_null(void) {
    for (size_t index = 0; index < ARRAY_COUNT(alignments); ++index) {
        const size_t align = alignments[index];
        keel_mem_sys_pal_free(NULL, align);
        check(keel_mem_sys_pal_alloc(align, 0) == NULL, "zero-sized allocation returns null");
        check(keel_mem_sys_pal_realloc(NULL, 0, align, 0) == NULL,
              "zero-sized reallocation returns null");

        void* ptr = keel_mem_sys_pal_realloc(NULL, 0, align, 37);
        check_alignment(ptr, align);
        fill_pattern(ptr, 0, 37);
        check(pattern_matches(ptr, 37), "null reallocation delegates to allocation");
        check(keel_mem_sys_pal_realloc(ptr, 37, align, 0) == NULL,
              "zero-sized reallocation releases the allocation");
    }
}

static void test_invalid_alignment_and_failure(void) {
    const size_t invalid_alignments[] = {0, 3, 6, 12, 48, SIZE_MAX};
    for (size_t index = 0; index < ARRAY_COUNT(invalid_alignments); ++index) {
        const size_t align = invalid_alignments[index];
        check(keel_mem_sys_pal_alloc(align, 64) == NULL, "invalid alignment rejects allocation");
        check(keel_mem_sys_pal_realloc(NULL, 0, align, 64) == NULL,
              "invalid alignment rejects null reallocation");
    }

    const size_t ordinary_align = 64;
    const size_t old_size = 37;
    const size_t impossible_bytes = SIZE_MAX / 4 * 3;
    unsigned char* ptr = keel_mem_sys_pal_alloc(ordinary_align, old_size);
    check_alignment(ptr, ordinary_align);
    fill_pattern(ptr, 0, old_size);
    for (size_t index = 0; index < ARRAY_COUNT(invalid_alignments); ++index) {
        check(keel_mem_sys_pal_realloc(ptr, old_size, invalid_alignments[index], 128) == NULL,
              "invalid alignment rejects reallocation");
        check(pattern_matches(ptr, old_size), "invalid alignment preserves original bytes");
    }
    check(keel_mem_sys_pal_realloc(ptr, old_size, ordinary_align, impossible_bytes) == NULL,
          "allocation failure returns null");
    check(pattern_matches(ptr, old_size), "allocation failure preserves original bytes");
    keel_mem_sys_pal_free(ptr, ordinary_align);

    const size_t ordinary_malloc_align = 8;
    ptr = keel_mem_sys_pal_alloc(ordinary_malloc_align, old_size);
    check_alignment(ptr, ordinary_malloc_align);
    fill_pattern(ptr, 0, old_size);
    check(keel_mem_sys_pal_realloc(ptr, old_size, ordinary_malloc_align, SIZE_MAX - 64) == NULL,
          "ordinary-alignment allocation failure returns null");
    check(pattern_matches(ptr, old_size),
          "ordinary-alignment allocation failure preserves original bytes");
    keel_mem_sys_pal_free(ptr, ordinary_malloc_align);

    const size_t over_align = 4096;
    ptr = keel_mem_sys_pal_alloc(over_align, old_size);
    check_alignment(ptr, over_align);
    fill_pattern(ptr, 0, old_size);
    check(keel_mem_sys_pal_realloc(ptr, old_size, over_align, SIZE_MAX) == NULL,
          "over-aligned size rounding rejects overflow");
    check(pattern_matches(ptr, old_size), "rounding overflow preserves original bytes");
    check(keel_mem_sys_pal_realloc(ptr, old_size, over_align, impossible_bytes) == NULL,
          "over-aligned allocation failure returns null");
    check(pattern_matches(ptr, old_size), "over-aligned failure preserves original bytes");
    check(keel_mem_sys_pal_alloc(over_align, SIZE_MAX) == NULL,
          "over-aligned allocation rejects overflow");
    keel_mem_sys_pal_free(ptr, over_align);
}

int main(void) {
    test_realloc_grow_shrink();
    test_odd_sizes();
    test_zero_and_null();
    test_invalid_alignment_and_failure();
    return 0;
}
