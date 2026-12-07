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

static inline int host_utf8_size(const wchar_t* wide) {
    return WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, wide, -1, NULL, 0, NULL, NULL);
}

static inline int host_utf8_write(const wchar_t* wide, char* text, int size) {
    return WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, wide, -1, text, size, NULL, NULL);
}

/* Return an owned UTF-16 snapshot. Retry if the variable grows during the read. */
static inline wchar_t* host_wide_env(const char* name) {
    if (!name || !*name) return NULL;
    wchar_t* key = host_wide(name);
    if (!key) return NULL;
    wchar_t* value = NULL;
    DWORD size = GetEnvironmentVariableW(key, NULL, 0);
    while (size) {
        wchar_t* grown = realloc(value, (size_t)size * sizeof(*value));
        if (!grown) break;
        value = grown;
        SetLastError(ERROR_SUCCESS);
        const DWORD length = GetEnvironmentVariableW(key, value, size);
        if (length < size && (length || GetLastError() == ERROR_SUCCESS)) {
            value[length] = L'\0';
            free(key);
            return value;
        }
        size = length;
    }
    free(value);
    free(key);
    return NULL;
}
