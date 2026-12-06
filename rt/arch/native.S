/* Build the architecture leaves for this native runtime archive. */

#if defined(_WIN32)
#include "x86_64_windows.S"
    .globl kovar_coro_switch_native
kovar_coro_switch_native:
    cmpq    $4, %rcx
    jne     1f
    movq    %rdx, %rcx
    movq    %r8, %rdx
    jmp     kovar_coro_switch_win64
1:
    retq
#elif defined(__aarch64__)
#include "aarch64_aapcs.S"
    .text
    .globl KOVAR_SYM(kovar_coro_switch_native)
KOVAR_SYM(kovar_coro_switch_native):
#if defined(__APPLE__)
    cmp     x0, #3
#else
    cmp     x0, #2
#endif
    b.ne    1f
    mov     x0, x1
    mov     x1, x2
    b       KOVAR_SYM(kovar_coro_switch_aapcs)
1:
    ret
#elif defined(__x86_64__)
#include "x86_64_sysv.S"
    .text
    .globl KOVAR_SYM(kovar_coro_switch_native)
KOVAR_SYM(kovar_coro_switch_native):
#if defined(__linux__)
    cmpq    $1, %rdi
    jne     1f
    movq    %rsi, %rdi
    movq    %rdx, %rsi
    jmp     KOVAR_SYM(kovar_coro_switch_sysv)
1:
#endif
    retq
#endif
