/*
 * AArch64 Linux syscall leaf and Darwin libSystem adapters for calls with
 * variadic arguments on the stack.
 */

#if defined(__APPLE__)
#define KOVAR_SYM(name) _##name
#else
#define KOVAR_SYM(name) name
#endif

    .text
    .p2align 2
    .globl KOVAR_SYM(kovar_posix_syscall7)
KOVAR_SYM(kovar_posix_syscall7):
#if defined(__APPLE__)
    mov     x0, #-38  // Darwin OS calls go through libSystem.
    ret
#else
    cmp     x0, #2
    mov     x8, x1
    b.ne    2f
    mov     x0, x2
    mov     x1, x3
    mov     x2, x4
    mov     x3, x5
    mov     x4, x6
    mov     x5, x7
    svc     #0
    ret
2:
    mov     x0, #-38
    ret
#endif

#if defined(__APPLE__)
    .macro KOVA_DARWIN_VARIADIC name, callee, argument
    .p2align 2
    .globl \name
\name:
    stp     x29, x30, [sp, #-16]!
    mov     x29, sp
    sub     sp, sp, #16
    str     \argument, [sp]
    bl      \callee
    add     sp, sp, #16
    ldp     x29, x30, [sp], #16
    ret
    .endm

    KOVA_DARWIN_VARIADIC _kova_darwin_fcntl_int, _fcntl, x2
    KOVA_DARWIN_VARIADIC _kova_darwin_openat_mode, _openat, x3

    .p2align 2
    .globl _kova_darwin_enable_nosigpipe
_kova_darwin_enable_nosigpipe:
    stp     x29, x30, [sp, #-16]!
    mov     x29, sp
    sub     sp, sp, #16
    mov     w1, #0xffff  // SOL_SOCKET
    mov     w2, #0x1022  // SO_NOSIGPIPE
    mov     w4, #1
    str     w4, [sp]
    mov     x3, sp
    mov     w4, #4
    bl      _setsockopt
    add     sp, sp, #16
    ldp     x29, x30, [sp], #16
    ret
#else
    .section .note.GNU-stack,"",@progbits
#endif
