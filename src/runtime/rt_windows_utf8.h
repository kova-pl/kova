#pragma once

#include <errno.h>
#include <stdlib.h>
#include <windows.h>

static inline wchar_t* host_wide(const char* text) {
    const int size = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, -1, NULL, 0);
    if (!size) {
        errno = EINVAL;
        return NULL;
    }
    wchar_t* wide = malloc((size_t)size * sizeof(*wide));
    if (!wide) return NULL;
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text, -1, wide, size)) {
        free(wide);
        errno = EINVAL;
        return NULL;
    }
    return wide;
}
