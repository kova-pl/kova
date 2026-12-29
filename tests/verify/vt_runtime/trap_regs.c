#include "kova/runtime/rt_internal.h"
#include <assert.h>
#include <stddef.h>

// Exercise the actual trap save area, independent of scheduler task layouts.
#define CHECK_OFFSET(field, bytes) \
    _Static_assert(offsetof(keel_trap_regs_t, field) == (bytes), #field " offset")

#if defined(_WIN32)
_Static_assert(sizeof(keel_trap_regs_t) == sizeof(CONTEXT), "native exception context");
#if defined(_M_X64) || defined(__x86_64__)
CHECK_OFFSET(Rsp, 152);
CHECK_OFFSET(Rip, 248);
#endif
#elif defined(__x86_64__)
CHECK_OFFSET(rsp, 0);
CHECK_OFFSET(pc, 56);
CHECK_OFFSET(mxcsr, 64);
CHECK_OFFSET(x87_control, 68);
_Static_assert(sizeof(keel_trap_regs_t) == 72, "SysV trap registers");
#elif defined(__aarch64__) || defined(__arm64__)
CHECK_OFFSET(lr, 88);
CHECK_OFFSET(sp, 96);
CHECK_OFFSET(d8, 104);
CHECK_OFFSET(fpcr, 168);
CHECK_OFFSET(fpsr, 176);
_Static_assert(sizeof(keel_trap_regs_t) == 184, "AAPCS64 trap registers");
#endif

int main(void) {
    keel_trap_regs_t regs = {0};
    keel_trap_save_regs(&regs);
#if defined(_WIN32)
    assert(regs.ContextFlags != 0);
#elif defined(__x86_64__)
    assert(regs.rsp && regs.pc);
#elif defined(__aarch64__) || defined(__arm64__)
    assert(regs.sp && regs.lr && ((uintptr_t)regs.sp & 15) == 0);
#endif
    return 0;
}
