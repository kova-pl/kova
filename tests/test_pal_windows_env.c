#include "kova_pal_windows_env.h"

#include <stdio.h>

static wchar_t* widen_ascii(const char* text) {
    size_t length = strlen(text) + 1;
    wchar_t* pair = malloc(length * sizeof(*pair));
    if (!pair) return NULL;
    for (size_t i = 0; i < length; ++i) pair[i] = (unsigned char)text[i];
    return pair;
}

static int check_block(wchar_t* parent, const char* const edits[], const wchar_t* expected,
                       size_t units) {
    wchar_t* block = build_windows_environment(parent, edits, widen_ascii);
    int ok = block && wmemcmp(block, expected, units) == 0;
    free(block);
    return ok;
}

// Include the implicit final NUL in each expected array.
#define CHECK_BLOCK(parent, edits, expected) do { \
    if (!check_block(parent, edits, expected, sizeof(expected) / sizeof(wchar_t))) { \
        fprintf(stderr, "Unexpected environment block at line %d\n", __LINE__); \
        return 1; \
    } \
} while (0)

int main(void) {
    wchar_t unsorted[] = L"Z_VAR=1\0_NT_SYMBOL_PATH=x\0path=old\0Path=old2\0";
    const char* override_path[] = {"PATH=new", NULL};
    CHECK_BLOCK(unsorted, override_path, L"PATH=new\0Z_VAR=1\0_NT_SYMBOL_PATH=x\0");

    wchar_t empty[] = L"\0";
    const char* no_edits[] = {NULL};
    CHECK_BLOCK(empty, no_edits, L"\0");

    wchar_t drives[] = L"PathExt=.EXE\0=D:=D:\\work\0=C:=C:\\src\0";
    const char* repeated[] = {"Path=first", "PATH=last", NULL};
    CHECK_BLOCK(drives, repeated, L"=C:=C:\\src\0=D:=D:\\work\0PATH=last\0PathExt=.EXE\0");
    return 0;
}
