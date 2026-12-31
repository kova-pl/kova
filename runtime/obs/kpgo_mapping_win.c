#ifdef _WIN32
#include "kpgo_internal.h"
#include <stdio.h>
#include <windows.h>
#include <sddl.h>

int32_t kpgo_absolute_path(const char *name, char *out, int32_t capacity) {
    WCHAR input[KPGO_PATH], full[KPGO_PATH], root[KPGO_PATH], *leaf;
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, name, -1, input, KPGO_PATH)) return 0;
    DWORD n = GetFullPathNameW(input, KPGO_PATH, full, &leaf);
    if (!n || n >= KPGO_PATH || !leaf || !*leaf) return 0;
    wcscpy(input, leaf);
    *leaf = 0;
    HANDLE dir = CreateFileW(full, FILE_READ_ATTRIBUTES,
                             FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                             NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
    if (dir == INVALID_HANDLE_VALUE) return 0;
    n = GetFinalPathNameByHandleW(dir, root, KPGO_PATH, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    CloseHandle(dir);
    if (!n || n + 1 + wcslen(input) >= KPGO_PATH) return 0;
    if (root[n - 1] != L'\\') root[n++] = L'\\';
    wcscpy(root + n, input);
    // Use ordinary DOS/UNC spelling for the rooted filesystem API.
    WCHAR *path = root;
    if (!wcsncmp(root, L"\\\\?\\UNC\\", 8)) {
        path += 6;
        *path = L'\\';
    } else if (!wcsncmp(root, L"\\\\?\\", 4)) path += 4;
    int bytes = WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, path, -1, out, capacity, NULL, NULL);
    return bytes ? bytes - 1 : 0;
}

static HANDLE attributes(const char *name) {
    WCHAR path[KPGO_PATH];
    if (!MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, name, -1, path, KPGO_PATH))
        return INVALID_HANDLE_VALUE;
    return CreateFileW(path, FILE_READ_ATTRIBUTES,
                       FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                       NULL, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, NULL);
}

int32_t kpgo_distinct_files(const char *input, const char *output) {
    BY_HANDLE_FILE_INFORMATION raw, dst;
    HANDLE a = attributes(input);
    if (a == INVALID_HANDLE_VALUE) return 0;
    HANDLE b = attributes(output);
    bool distinct = false;
    if (b == INVALID_HANDLE_VALUE) {
        distinct = GetLastError() == ERROR_FILE_NOT_FOUND;
    } else {
        distinct = GetFileInformationByHandle(a, &raw) && GetFileInformationByHandle(b, &dst) &&
            (raw.dwVolumeSerialNumber != dst.dwVolumeSerialNumber ||
             raw.nFileIndexHigh != dst.nFileIndexHigh || raw.nFileIndexLow != dst.nFileIndexLow);
        CloseHandle(b);
    }
    CloseHandle(a);
    return distinct;
}

#ifndef KPGO_PATHS_ONLY
bool kpgo_map(kpgo_mapping *m, const char *output, uint64_t *id) {
    FILETIME t;
    GetSystemTimeAsFileTime(&t);
    *id = ((uint64_t)(t.dwHighDateTime ^ GetCurrentProcessId()) << 32) | t.dwLowDateTime;
    int n = snprintf(m->path, sizeof m->path, "%s.raw.%016llx", output, (unsigned long long)*id);
    WCHAR path[KPGO_PATH];
    if (n < 0 || (size_t)n >= sizeof m->path ||
        !MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, m->path, -1, path, KPGO_PATH)) return false;
    SECURITY_ATTRIBUTES sa = {sizeof sa, NULL, FALSE};
    if (!ConvertStringSecurityDescriptorToSecurityDescriptorW(
            L"D:P(A;;FA;;;OW)", SDDL_REVISION_1, &sa.lpSecurityDescriptor, NULL)) return false;
    HANDLE file = CreateFileW(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ,
                              &sa, CREATE_NEW, FILE_ATTRIBUTE_NORMAL, NULL);
    LocalFree(sa.lpSecurityDescriptor);
    if (file == INVALID_HANDLE_VALUE) return false;
    HANDLE view = CreateFileMappingW(file, NULL, PAGE_READWRITE, 0, m->bytes, NULL);
    if (view) {
        m->header = MapViewOfFile(view, FILE_MAP_ALL_ACCESS, 0, 0, m->bytes);
        CloseHandle(view);
        if (m->header) {
            m->file = (intptr_t)file;
            return true;
        }
    }
    CloseHandle(file);
    DeleteFileW(path);
    return false;
}

bool kpgo_sync(kpgo_mapping *m, bool final) {
    return FlushViewOfFile(m->header, m->bytes) && (!final || FlushFileBuffers((HANDLE)m->file));
}

void kpgo_unmap(kpgo_mapping *m) {
    UnmapViewOfFile(m->header);
    CloseHandle((HANDLE)m->file);
    m->header = NULL;
}
#endif
#endif
