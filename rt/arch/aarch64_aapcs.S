/*
 * Ultra-thin AArch64 AAPCS64 stackful coroutine switch & Linux/Darwin raw syscall leaves (KOV-526).
 * Zero C runtime state, zero heap allocation, zero libc errno/TLS access.
 *
 * CoroContextAapcs layout (176 bytes, 16-byte aligned):
 *   0x00..0x48: x19..x28
 *   0x50..0x58: x29 (fp), x30 (lr)
 *   0x60..0x98: d8..d15 (callee-saved SIMD/FP lower 64-bit lanes)
 *   0xa0:       sp
 *   0xa8:       fpcr (u32) | fpsr (u32)
 */

#if defined(__APPLE__)
#define KOVAR_SYM(name) _##name
#else
#define KOVAR_SYM(name) name
#endif

    .text
    .p2align 2
    .globl KOVAR_SYM(kovar_coro_switch_aapcs)
KOVAR_SYM(kovar_coro_switch_aapcs):
    stp     x19, x20, [x0, #0x00]
    stp     x21, x22, [x0, #0x10]
    stp     x23, x24, [x0, #0x20]
    stp     x25, x26, [x0, #0x30]
    stp     x27, x28, [x0, #0x40]
    stp     x29, x30, [x0, #0x50]
    stp     d8,  d9,  [x0, #0x60]
    stp     d10, d11, [x0, #0x70]
    stp     d12, d13, [x0, #0x80]
    stp     d14, d15, [x0, #0x90]
    mov     x9,  sp
    str     x9,  [x0, #0xa0]
    mrs     x10, fpcr
    mrs     x11, fpsr
    orr     x10, x10, x11, lsl #32
    str     x10, [x0, #0xa8]

    ldr     x10, [x1, #0xa8]
    and     x11, x10, #0xffffffff
    lsr     x12, x10, #32
    msr     fpcr, x11
    msr     fpsr, x12
    ldr     x9,  [x1, #0xa0]
    mov     sp,  x9
    ldp     d14, d15, [x1, #0x90]
    ldp     d12, d13, [x1, #0x80]
    ldp     d10, d11, [x1, #0x70]
    ldp     d8,  d9,  [x1, #0x60]
    ldp     x29, x30, [x1, #0x50]
    ldp     x27, x28, [x1, #0x40]
    ldp     x25, x26, [x1, #0x30]
    ldp     x23, x24, [x1, #0x20]
    ldp     x21, x22, [x1, #0x10]
    ldp     x19, x20, [x1, #0x00]
    ret

    .p2align 2
    .globl KOVAR_SYM(kovar_coro_entry_aapcs)
KOVAR_SYM(kovar_coro_entry_aapcs):
    mov     x0, x20
    blr     x19
    blr     x21
    brk     #0x1

    .p2align 2
    .globl KOVAR_SYM(kovar_syscall6_linux_aarch64)
KOVAR_SYM(kovar_syscall6_linux_aarch64):
    mov     x8, x0
    mov     x0, x1
    mov     x1, x2
    mov     x2, x3
    mov     x3, x4
    mov     x4, x5
    mov     x5, x6
    svc     #0
    ret

    .p2align 2
    .globl KOVAR_SYM(kovar_syscall6_darwin_aarch64)
KOVAR_SYM(kovar_syscall6_darwin_aarch64):
    mov     x16, x0
    mov     x0,  x1
    mov     x1,  x2
    mov     x2,  x3
    mov     x3,  x4
    mov     x4,  x5
    mov     x5,  x6
    svc     #0x80
    b.cc    1f
    neg     x0,  x0
1:
    ret

#if !defined(__APPLE__)
    .section .note.GNU-stack,"",@progbits
#endif
