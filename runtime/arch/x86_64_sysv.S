/*
 * Ultra-thin x86_64 System V AMD64 stackful coroutine switch & raw Linux syscall leaf (KOV-526).
 * Zero C runtime state, zero heap allocation, zero libc errno/TLS access.
 *
 * CoroContextSysV layout (64 bytes, 8-byte aligned):
 *   0x00: rsp
 *   0x08: rbx
 *   0x10: rbp
 *   0x18: r12
 *   0x20: r13
 *   0x28: r14
 *   0x30: r15
 *   0x38: mxcsr (u32 @ 0x38) | x87_fcw (u16 @ 0x3c)
 */

#if defined(__APPLE__)
#define KOVAR_SYM(name) _##name
#else
#define KOVAR_SYM(name) name
#endif

    .text
    .p2align 4
    .globl KOVAR_SYM(kovar_coro_switch_sysv)
KOVAR_SYM(kovar_coro_switch_sysv):
    movq    %rsp, 0x00(%rdi)
    movq    %rbx, 0x08(%rdi)
    movq    %rbp, 0x10(%rdi)
    movq    %r12, 0x18(%rdi)
    movq    %r13, 0x20(%rdi)
    movq    %r14, 0x28(%rdi)
    movq    %r15, 0x30(%rdi)
    stmxcsr 0x38(%rdi)
    fnstcw  0x3c(%rdi)

    ldmxcsr 0x38(%rsi)
    fldcw   0x3c(%rsi)
    movq    0x30(%rsi), %r15
    movq    0x28(%rsi), %r14
    movq    0x20(%rsi), %r13
    movq    0x18(%rsi), %r12
    movq    0x10(%rsi), %rbp
    movq    0x08(%rsi), %rbx
    movq    0x00(%rsi), %rsp
    retq

    .p2align 4
    .globl KOVAR_SYM(kovar_coro_entry_sysv)
KOVAR_SYM(kovar_coro_entry_sysv):
    andq    $-16, %rsp
    movq    %r13, %rdi
    callq   *%r12
    movq    %rax, %rdi
    callq   *%r14
    ud2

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
