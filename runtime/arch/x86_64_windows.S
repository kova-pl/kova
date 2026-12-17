/*
 * Windows x86_64 POSIX syscall stub leaf.
 */

    .text
    .p2align 4
    .globl kovar_posix_syscall7
kovar_posix_syscall7:
    movq    $-38, %rax
    retq

#if !defined(_WIN32) && !defined(__APPLE__)
    .section .note.GNU-stack,"",@progbits
#endif
