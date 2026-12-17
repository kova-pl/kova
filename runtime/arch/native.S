/* Build the architecture syscall leaves for this native runtime archive. */

#if defined(_WIN32)
#include "x86_64_windows.S"
#elif defined(__aarch64__)
#include "aarch64_aapcs.S"
#elif defined(__x86_64__)
#include "x86_64_sysv.S"
#endif
