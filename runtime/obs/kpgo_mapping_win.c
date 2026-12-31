#ifdef _WIN32
#include "kpgo_internal.h"
#include <stdio.h>
#include <windows.h>
#include <sddl.h>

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
