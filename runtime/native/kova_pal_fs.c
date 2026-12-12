#include "kova_pal_fs.h"

#if defined(_MSC_VER)
#define FS_THREAD_LOCAL __declspec(thread)
#else
#define FS_THREAD_LOCAL _Thread_local
#endif

/* Function pointers cannot appear in Kova C-ABI aggregate signatures. */
uintptr_t *keel_pal_fs_callback_slot(void) {
    static FS_THREAD_LOCAL uintptr_t slot;
    return &slot;
}
