/*
 * Ultra-thin x86_64 System V AMD64 raw Linux syscall leaf (KOV-526).
 * Zero C runtime state, zero heap allocation, zero libc errno/TLS access.
 */

#if defined(__APPLE__)
#define KOVAR_SYM(name) _##name
#else
#define KOVAR_SYM(name) name
#endif

    .text
    .p2align 4
    .globl KOVAR_SYM(kovar_posix_syscall7)
KOVAR_SYM(kovar_posix_syscall7):
#if defined(__linux__)
    cmpq    $1, %rdi
    jne     1f
    movq    %rsi, %rax
    movq    %rdx, %rdi
    movq    %rcx, %rsi
    movq    %r8,  %rdx
    movq    %r9,  %r10
    movq    8(%rsp), %r8
    movq    16(%rsp), %r9
    syscall
    retq
1:
#endif
    movq    $-38, %rax
    retq

#if !defined(__APPLE__)
    .section .note.GNU-stack,"",@progbits
#endif
