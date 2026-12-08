/*
 * Ultra-thin Windows x86_64 (Microsoft x64 ABI) stackful coroutine switch (KOV-527).
 * Zero C runtime glue, zero UCRT/MSVC CRT dependency, zero Windows SDK headers.
 *
 * Saves and restores:
 *   - Win64 non-volatile GPRs: rsp, rbx, rbp, rdi, rsi, r12, r13, r14, r15
 *   - Thread Information Block (NT_TIB / TEB) stack bounds via %gs segment:
 *       %gs:0x08   StackBase
 *       %gs:0x10   StackLimit
 *       %gs:0x1478 DeallocationStack
 *   - Floating-point control registers: MXCSR + x87 FCW
 *   - Win64 non-volatile 128-bit XMM registers: xmm6 .. xmm15
 *
 * CoroContextWin64 layout (272 bytes = 0x110, 8/16-byte compatible via movups):
 *   0x00: rsp               0x38: r14
 *   0x08: rbx               0x40: r15
 *   0x10: rbp               0x48: tib_stack_base    (%gs:0x08)
 *   0x18: rdi               0x50: tib_stack_limit   (%gs:0x10)
 *   0x20: rsi               0x58: tib_dealloc_stack (%gs:0x1478)
 *   0x28: r12               0x60: mxcsr (u32 @ 0x60) | x87_fcw (u16 @ 0x64)
 *   0x30: r13               0x68: reserved_pad
 *   0x70..0x10f: xmm6 .. xmm15 (10 * 16 bytes)
 *
 * Calling convention (Microsoft x64):
 *   %rcx = from_ctx_addr
 *   %rdx = to_ctx_addr
 */

    .text
    .p2align 4
    .globl kovar_coro_switch_win64
kovar_coro_switch_win64:
    movq    %rsp, 0x00(%rcx)
    movq    %rbx, 0x08(%rcx)
    movq    %rbp, 0x10(%rcx)
    movq    %rdi, 0x18(%rcx)
    movq    %rsi, 0x20(%rcx)
    movq    %r12, 0x28(%rcx)
    movq    %r13, 0x30(%rcx)
    movq    %r14, 0x38(%rcx)
    movq    %r15, 0x40(%rcx)

    movq    %gs:0x08, %rax
    movq    %rax, 0x48(%rcx)
    movq    %gs:0x10, %rax
    movq    %rax, 0x50(%rcx)
    movq    %gs:0x1478, %rax
    movq    %rax, 0x58(%rcx)

    stmxcsr 0x60(%rcx)
    fnstcw  0x64(%rcx)

    movups  %xmm6,  0x70(%rcx)
    movups  %xmm7,  0x80(%rcx)
    movups  %xmm8,  0x90(%rcx)
    movups  %xmm9,  0xa0(%rcx)
    movups  %xmm10, 0xb0(%rcx)
    movups  %xmm11, 0xc0(%rcx)
    movups  %xmm12, 0xd0(%rcx)
    movups  %xmm13, 0xe0(%rcx)
    movups  %xmm14, 0xf0(%rcx)
    movups  %xmm15, 0x100(%rcx)

    movups  0x70(%rdx),  %xmm6
    movups  0x80(%rdx),  %xmm7
    movups  0x90(%rdx),  %xmm8
    movups  0xa0(%rdx),  %xmm9
    movups  0xb0(%rdx),  %xmm10
    movups  0xc0(%rdx),  %xmm11
    movups  0xd0(%rdx),  %xmm12
    movups  0xe0(%rdx),  %xmm13
    movups  0xf0(%rdx),  %xmm14
    movups  0x100(%rdx), %xmm15

    ldmxcsr 0x60(%rdx)
    fldcw   0x64(%rdx)

    movq    0x48(%rdx), %rax
    movq    %rax, %gs:0x08
    movq    0x50(%rdx), %rax
    movq    %rax, %gs:0x10
    movq    0x58(%rdx), %rax
    movq    %rax, %gs:0x1478

    movq    0x40(%rdx), %r15
    movq    0x38(%rdx), %r14
    movq    0x30(%rdx), %r13
    movq    0x28(%rdx), %r12
    movq    0x20(%rdx), %rsi
    movq    0x18(%rdx), %rdi
    movq    0x10(%rdx), %rbp
    movq    0x08(%rdx), %rbx
    movq    0x00(%rdx), %rsp
    retq

    .p2align 4
    .globl kovar_coro_entry_win64
kovar_coro_entry_win64:
    andq    $-16, %rsp
    subq    $32, %rsp
    movq    %r13, %rcx
    callq   *%r12
    movq    %rax, %rcx
    callq   *%r14
    ud2

    .globl kovar_posix_syscall7
kovar_posix_syscall7:
    movq    $-38, %rax
    retq

#if !defined(_WIN32) && !defined(__APPLE__)
    .section .note.GNU-stack,"",@progbits
#endif
