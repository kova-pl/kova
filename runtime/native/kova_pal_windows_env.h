#pragma once

#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#if defined(_WIN32)
#include <windows.h>
#else
#include <wctype.h>
#endif

typedef struct {
    wchar_t* pair;
    size_t key_len;
    size_t order;
    bool remove;
} windows_env_entry;

static int compare_env_keys(const windows_env_entry* a, const windows_env_entry* b) {
#if defined(_WIN32)
    return CompareStringOrdinal(a->pair, (int)a->key_len, b->pair, (int)b->key_len, TRUE) - CSTR_EQUAL;
#else
    // Portable test fallback for ASCII fixtures in the C locale.
    for (size_t i = 0; i < a->key_len && i < b->key_len; ++i) {
        wint_t x = towupper(a->pair[i]), y = towupper(b->pair[i]);
        if (x != y) return x < y ? -1 : 1;
    }
    return (a->key_len > b->key_len) - (a->key_len < b->key_len);
#endif
}

static int compare_env_entries(const void* left, const void* right) {
    const windows_env_entry* a = left;
    const windows_env_entry* b = right;
    int cmp = compare_env_keys(a, b);
    // qsort is unstable. Keep later overrides last within each key.
    return cmp ? cmp : (a->order > b->order) - (a->order < b->order);
}

static wchar_t* build_windows_environment(wchar_t* inherited, const char* const overrides[],
                                          wchar_t* (*widen)(const char*)) {
    size_t parent_count = 0, edits = 0;
    for (wchar_t* p = inherited; *p; p += wcslen(p) + 1) ++parent_count;
    while (overrides[edits]) ++edits;
    if (!parent_count && !edits) return calloc(2, sizeof(wchar_t));

    windows_env_entry* entries = calloc(parent_count + edits, sizeof(*entries));
    if (!entries) return NULL;
    wchar_t* block = NULL;
    size_t count = 0;
    for (wchar_t* p = inherited; *p; p += wcslen(p) + 1) {
        // Drive working directories have names like "=C:".
        entries[count] = (windows_env_entry){p, 1 + wcscspn(p + 1, L"="), count, false};
        ++count;
    }
    for (size_t i = 0; i < edits; ++i) {
        wchar_t* pair = widen(overrides[i]);
        if (!pair || !pair[0]) { free(pair); goto done; }
        wchar_t* eq = wcschr(pair, L'=');
        if (!eq) {
            entries[count] = (windows_env_entry){pair, wcslen(pair), count, true};
        } else if (eq == pair) {
            free(pair);
            goto done;
        } else {
            entries[count] = (windows_env_entry){pair, (size_t)(eq - pair), count, false};
        }
        ++count;
    }
    qsort(entries, count, sizeof(*entries), compare_env_entries);

    size_t length = 1;
    for (size_t i = 0; i < count; ++i) {
        size_t len = wcslen(entries[i].pair) + 1;
        if (len > SIZE_MAX / sizeof(*block) - length) goto done;
        length += len;
    }
    block = malloc(length * sizeof(*block));
    if (!block) goto done;
    size_t used = 0;
    for (size_t i = 0; i < count; ++i) {
        if (i + 1 < count && compare_env_keys(&entries[i], &entries[i + 1]) == 0) continue;
        if (entries[i].remove) continue;
        size_t len = wcslen(entries[i].pair) + 1;
        memcpy(block + used, entries[i].pair, len * sizeof(*block));
        used += len;
    }
    block[used] = L'\0';
done:
    for (size_t i = 0; i < count; ++i) {
        if (entries[i].order >= parent_count) free(entries[i].pair);
    }
    free(entries);
    return block;
}
