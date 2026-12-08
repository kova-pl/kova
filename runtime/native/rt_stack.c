#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include "keel/runtime/rt_internal.h"

#include <stdlib.h>
#include <string.h>

#if defined(_MSC_VER)
#include <intrin.h>
#endif

#if !defined(_WIN32)
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <sys/mman.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <sys/ucontext.h>
extern int __sigreturn(void*, int, uintptr_t);
/* Darwin records alternate-stack use in the kernel instead of deriving it from SP. */
#define KEEL_UC_RESET_ALT_STACK 0x80000000u
#else
#include <ucontext.h>
#endif
#if defined(__linux__)
#include <sys/syscall.h>
#include <sys/uio.h>
#if defined(__aarch64__) && !defined(EXTRA_MAGIC)
/* musl exposes these kernel record declarations through signal.h. */
#include <asm/sigcontext.h>
#endif
#endif
#endif

#if defined(__has_feature)
#if __has_feature(address_sanitizer) && !defined(_WIN32)
#define KEEL_ASAN_FIBERS 1
#endif
#endif
#if defined(__SANITIZE_ADDRESS__) && !defined(_WIN32)
#define KEEL_ASAN_FIBERS 1
#endif
#if defined(KEEL_ASAN_FIBERS)
#include <sanitizer/common_interface_defs.h>
#endif

_Static_assert(sizeof(void*) == 8, "the coroutine stack ABI requires a 64-bit target");

typedef struct keel_stack_slab keel_stack_slab_t;

struct keel_stack {
    keel_stack_t* next;
    void* base;
    size_t bytes;
    size_t guard;
    keel_stack_slab_t* slab;
    bool used;
};

static _Atomic size_t slab_size_override;
static KEEL_THREAD_LOCAL uintptr_t current_stack_limit;

#if !defined(_WIN32)
typedef struct stack_guard_carrier {
    struct stack_guard_carrier* next;
    _Atomic uintptr_t thread;
    _Atomic uintptr_t guard;
    void* altstack;
} stack_guard_carrier_t;

typedef struct {
    struct sigaction previous;
    atomic_flag reset;
} stack_guard_action_t;

_Static_assert(ATOMIC_POINTER_LOCK_FREE == 2 && ATOMIC_LONG_LOCK_FREE == 2 &&
               ATOMIC_LLONG_LOCK_FREE == 2, "stack guard signal atomics must be lock-free");

static _Atomic(stack_guard_carrier_t*) guard_carriers;
static KEEL_THREAD_LOCAL stack_guard_carrier_t* guard_carrier;
static pthread_once_t guard_once = PTHREAD_ONCE_INIT;
static pthread_key_t guard_key;
static size_t guard_page_size;
static size_t guard_altstack_size;
static bool guard_ready;
static stack_guard_action_t guard_segv = {.reset = ATOMIC_FLAG_INIT};
static stack_guard_action_t guard_bus = {.reset = ATOMIC_FLAG_INIT};

typedef struct {
    const struct sigaction* action;
    int sig;
    siginfo_t* info;
    ucontext_t* context;
    uintptr_t altstack_top;
    sigset_t mask;
    int saved_errno;
} stack_guard_forward_t;

static uintptr_t guard_interrupted_sp(const ucontext_t* context) {
#if defined(__APPLE__) && defined(__x86_64__)
    return context->uc_mcontext->__ss.__rsp;
#elif defined(__APPLE__)
    return __darwin_arm_thread_state64_get_sp(context->uc_mcontext->__ss);
#elif defined(__x86_64__)
    return (uintptr_t)context->uc_mcontext.gregs[REG_RSP];
#else
    return context->uc_mcontext.sp;
#endif
}

/* Start below the interrupted stack's red zone and pass the bottom of the
 * live alternate stack frames, including the registers saved here. */
__attribute__((noinline, naked))
static void call_on_interrupted_stack(uintptr_t sp __attribute__((unused)),
                                      void (*fn)(void*, uintptr_t) __attribute__((unused)),
                                      void* arg __attribute__((unused))) {
#if defined(__x86_64__)
    __asm__ volatile(
        "pushq %r12\n\t"
        "movq %rsp, %r12\n\t"
        "leaq -128(%rdi), %rsp\n\t"
        "andq $-16, %rsp\n\t"
        "movq %rdx, %rdi\n\t"
        "movq %rsi, %rax\n\t"
        "movq %r12, %rsi\n\t"
        "callq *%rax\n\t"
        "movq %r12, %rsp\n\t"
        "popq %r12\n\t"
        "retq\n\t");
#else
    __asm__ volatile(
        "stp x19, x30, [sp, #-16]!\n\t"
        "mov x19, sp\n\t"
        "sub x9, x0, #128\n\t"
        "and x9, x9, #-16\n\t"
        "mov sp, x9\n\t"
        "mov x9, x1\n\t"
        "mov x0, x2\n\t"
        "mov x1, x19\n\t"
#if defined(__arm64e__)
        "blraaz x9\n\t"
#else
        "blr x9\n\t"
#endif
        "mov sp, x19\n\t"
        "ldp x19, x30, [sp], #16\n\t"
        "ret\n\t");
#endif
}

static void* relocate_frame_pointer(const void* pointer, uintptr_t from, uintptr_t to, size_t bytes) {
    uintptr_t offset = (uintptr_t)pointer - from;
    return offset < bytes ? (void*)(to + offset) : (void*)pointer;
}

static void relocate_signal_context(ucontext_t* context, uintptr_t from, uintptr_t to, size_t bytes) {
#if defined(__APPLE__)
    context->uc_mcontext = relocate_frame_pointer(context->uc_mcontext, from, to, bytes);
#elif defined(__x86_64__)
    context->uc_mcontext.fpregs = relocate_frame_pointer(context->uc_mcontext.fpregs, from, to, bytes);
#elif defined(__linux__) && defined(__aarch64__)
    /* The kernel may put extended register state after the inline records. */
    unsigned char* records = (unsigned char*)context->uc_mcontext.__reserved;
    size_t remaining = sizeof(context->uc_mcontext.__reserved);
    while (remaining >= sizeof(struct _aarch64_ctx)) {
        struct _aarch64_ctx* record = (void*)records;
        if (record->size < sizeof(*record) || record->size > remaining) break;
        if (record->magic == EXTRA_MAGIC && record->size >= sizeof(struct extra_context)) {
            struct extra_context* extra = (void*)record;
            extra->datap = (uintptr_t)relocate_frame_pointer((void*)(uintptr_t)extra->datap, from, to, bytes);
            break;
        }
        records += record->size;
        remaining -= record->size;
    }
#endif
}

#if defined(__clang__)
__attribute__((disable_sanitizer_instrumentation))
#elif defined(__GNUC__)
__attribute__((no_sanitize("address", "thread", "undefined")))
#endif
static void invoke_prior_on_interrupted_stack(void* arg, uintptr_t frame_bottom) {
    stack_guard_forward_t forward = *(stack_guard_forward_t*)arg;
    size_t bytes = forward.altstack_top - frame_bottom;
    /* Back up the live alternate stack frames before nested signals can reuse
     * them. Keep the alignment of any extended register state in the copy. */
    uintptr_t storage = (uintptr_t)__builtin_alloca(bytes + 63);
    uintptr_t copy = storage + ((frame_bottom - storage) & 63);
    memcpy((void*)copy, (void*)frame_bottom, bytes);
    ucontext_t* context = relocate_frame_pointer(forward.context, frame_bottom, copy, bytes);
    siginfo_t* info = relocate_frame_pointer(forward.info, frame_bottom, copy, bytes);
    relocate_signal_context(context, frame_bottom, copy, bytes);
#if defined(__APPLE__)
    (void)__sigreturn(NULL, (int)KEEL_UC_RESET_ALT_STACK, 0);
#endif

    (void)pthread_sigmask(SIG_SETMASK, &forward.mask, NULL);
    errno = forward.saved_errno;
    const struct sigaction* previous = forward.action;
    if (previous->sa_flags & SA_SIGINFO) previous->sa_sigaction(forward.sig, info, context);
    else previous->sa_handler(forward.sig);
    int saved_errno = errno;

    sigset_t all;
    sigfillset(&all);
    (void)pthread_sigmask(SIG_BLOCK, &all, NULL);
    relocate_signal_context(context, copy, frame_bottom, bytes);
    memcpy((void*)frame_bottom, (void*)copy, bytes);
    errno = saved_errno;
}

/* The handler uses lock-free lookups, including on threads that have never
 * touched Keel TLS. Entries stay linked and are reused after thread exit. */
#if defined(__clang__)
__attribute__((disable_sanitizer_instrumentation))
#elif defined(__GNUC__)
__attribute__((no_sanitize("address", "thread", "undefined")))
#endif
static void handle_stack_guard(int sig, siginfo_t* info, void* context) {
    int saved_errno = errno;
    int code = info->si_code;
    bool repeatable_fault = sig == SIGSEGV ? code == SEGV_ACCERR || code == SEGV_MAPERR
                                         : code == BUS_ADRALN || code == BUS_ADRERR;
    bool memory_fault = repeatable_fault || (sig == SIGBUS && code == BUS_OBJERR);
    if (memory_fault) {
        uintptr_t thread = (uintptr_t)pthread_self();
        stack_guard_carrier_t* carrier = atomic_load_explicit(&guard_carriers, memory_order_acquire);
        for (; carrier; carrier = carrier->next) {
            if (atomic_load_explicit(&carrier->thread, memory_order_relaxed) != thread) continue;
            uintptr_t guard = atomic_load_explicit(&carrier->guard, memory_order_relaxed);
            if (guard && (uintptr_t)info->si_addr - guard < guard_page_size) {
                static const char message[] = "keel: E9010: coroutine stack overflow\n";
                sigset_t pipe_signal;
                sigemptyset(&pipe_signal);
                sigaddset(&pipe_signal, SIGPIPE);
                if (pthread_sigmask(SIG_BLOCK, &pipe_signal, NULL) != 0) _Exit(134);
                /* A full pipe must not delay termination. Restore the flags
                 * because stderr may share its open file description. */
                int flags = fcntl(STDERR_FILENO, F_GETFL);
                if (flags >= 0 && ((flags & O_NONBLOCK) ||
                                  fcntl(STDERR_FILENO, F_SETFL, flags | O_NONBLOCK) == 0)) {
                    (void)write(STDERR_FILENO, message, sizeof(message) - 1);
                    if (!(flags & O_NONBLOCK)) (void)fcntl(STDERR_FILENO, F_SETFL, flags);
                }
                _Exit(134);
            }
            break;
        }
    }

    stack_guard_action_t* action = sig == SIGSEGV ? &guard_segv : &guard_bus;
    const struct sigaction* previous = &action->previous;
    errno = saved_errno;
    if (previous->sa_handler == SIG_IGN) {
#if defined(__linux__)
        /* Linux forces the default action for ignored hardware faults. */
        if (code <= 0) return;
#else
        return;
#endif
    } else if (previous->sa_handler != SIG_DFL &&
               (!(previous->sa_flags & SA_RESETHAND) ||
                !atomic_flag_test_and_set_explicit(&action->reset, memory_order_relaxed))) {
        if (!(previous->sa_flags & SA_ONSTACK)) {
            stack_guard_forward_t forward = {
                .action = previous, .sig = sig, .info = info, .context = context, .saved_errno = saved_errno,
            };
            stack_t delivery;
            if (sigaltstack(NULL, &delivery) == 0) {
#if defined(__linux__)
                /* An SS_AUTODISARM stack is disabled for the duration of delivery. */
                if (delivery.ss_flags & SS_DISABLE) delivery = forward.context->uc_stack;
#endif
                uintptr_t base = (uintptr_t)delivery.ss_sp;
                uintptr_t sp = guard_interrupted_sp(forward.context);
                if ((uintptr_t)&forward - base < delivery.ss_size && sp - base >= delivery.ss_size) {
                    sigset_t all;
                    sigfillset(&all);
                    forward.altstack_top = base + delivery.ss_size;
                    if (pthread_sigmask(SIG_BLOCK, &all, &forward.mask) == 0) {
                        call_on_interrupted_stack(sp, invoke_prior_on_interrupted_stack, &forward);
                        return;
                    }
                }
            }
        }
        errno = saved_errno;
        if (previous->sa_flags & SA_SIGINFO) previous->sa_sigaction(sig, info, context);
        else previous->sa_handler(sig);
        return;
    }

    struct sigaction default_action = {.sa_handler = SIG_DFL};
    sigemptyset(&default_action.sa_mask);
    if (sigaction(sig, &default_action, NULL) != 0) _Exit(128 + sig);
#if defined(__linux__)
    /* Linux distinguishes raised signals from these repeatable hardware faults. */
    if (repeatable_fault) return;
#endif
    if (raise(sig) != 0) _Exit(128 + sig);
}

static bool install_guard_action(int sig, stack_guard_action_t* action) {
    if (sigaction(sig, NULL, &action->previous) != 0) return false;
    struct sigaction handler = {
        .sa_sigaction = handle_stack_guard,
        .sa_mask = action->previous.sa_mask,
        .sa_flags = SA_SIGINFO | SA_ONSTACK | (action->previous.sa_flags & (SA_RESTART | SA_NODEFER)),
    };
    return sigaction(sig, &handler, NULL) == 0;
}

static void release_guard_carrier(void* value) {
    stack_guard_carrier_t* carrier = value;
    if (carrier->altstack) {
        stack_t current;
        if (sigaltstack(NULL, &current) == 0) {
            stack_t disabled = {.ss_flags = SS_DISABLE};
            if ((current.ss_flags & SS_DISABLE) || current.ss_sp != carrier->altstack ||
                sigaltstack(&disabled, NULL) == 0) {
                (void)munmap(carrier->altstack, guard_altstack_size);
            }
        }
        carrier->altstack = NULL;
    }
    atomic_store_explicit(&carrier->guard, 0, memory_order_relaxed);
    /* A later pthread key destructor may enter the scheduler again. */
    guard_carrier = NULL;
    atomic_store_explicit(&carrier->thread, 0, memory_order_release);
}

static void install_stack_guard(void) {
    long page_size = sysconf(_SC_PAGESIZE);
    if (page_size <= 0) return;
    guard_page_size = (size_t)page_size;
    long recommended = SIGSTKSZ;
    guard_altstack_size = recommended > 64 * 1024 ? (size_t)recommended : 64 * 1024;
    if (pthread_key_create(&guard_key, release_guard_carrier) != 0) return;
    if (install_guard_action(SIGSEGV, &guard_segv)) {
        if (install_guard_action(SIGBUS, &guard_bus)) {
            guard_ready = true;
            return;
        }
        (void)sigaction(SIGSEGV, &guard_segv.previous, NULL);
    }
    (void)pthread_key_delete(guard_key);
}

static stack_guard_carrier_t* acquire_guard_carrier(void) {
    uintptr_t thread = (uintptr_t)pthread_self();
    stack_guard_carrier_t* head = atomic_load_explicit(&guard_carriers, memory_order_acquire);
    for (stack_guard_carrier_t* carrier = head; carrier; carrier = carrier->next) {
        uintptr_t unused = 0;
        if (atomic_compare_exchange_strong_explicit(&carrier->thread, &unused, thread,
                                                    memory_order_acquire, memory_order_relaxed)) {
            return carrier;
        }
    }
    stack_guard_carrier_t* carrier = calloc(1, sizeof(*carrier));
    if (!carrier) return NULL;
    atomic_init(&carrier->thread, thread);
    atomic_init(&carrier->guard, 0);
    do {
        carrier->next = head;
    } while (!atomic_compare_exchange_weak_explicit(&guard_carriers, &head, carrier,
                                                    memory_order_acq_rel, memory_order_acquire));
    return carrier;
}

static bool prepare_guard_carrier(void) {
    if (pthread_once(&guard_once, install_stack_guard) != 0 || !guard_ready) return false;
    if (!guard_carrier) {
        stack_guard_carrier_t* carrier = acquire_guard_carrier();
        if (!carrier) return false;
        if (pthread_setspecific(guard_key, carrier) != 0) {
            release_guard_carrier(carrier);
            return false;
        }
        guard_carrier = carrier;
    }

    stack_t current;
    if (sigaltstack(NULL, &current) != 0) return false;
    if (!(current.ss_flags & SS_DISABLE)) return true;
    if (!guard_carrier->altstack) {
        void* mem = mmap(NULL, guard_altstack_size, PROT_READ | PROT_WRITE,
                         MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
        if (mem == MAP_FAILED) return false;
        guard_carrier->altstack = mem;
    }
    stack_t stack = {.ss_sp = guard_carrier->altstack, .ss_size = guard_altstack_size};
    return sigaltstack(&stack, NULL) == 0;
}
#endif

uintptr_t keel_coro_current_stack_limit(void) { return current_stack_limit; }

void keel_coro_stack_check(size_t frame_bytes) {
    const uintptr_t limit = current_stack_limit;
    if (!limit) return;
    uintptr_t sp;
#if defined(_WIN32) && defined(_MSC_VER)
    sp = (uintptr_t)_AddressOfReturnAddress();
#elif defined(__x86_64__)
    __asm__ volatile("mov %%rsp, %0" : "=r"(sp));
#elif defined(__aarch64__) || defined(__arm64__)
    __asm__ volatile("mov %0, sp" : "=r"(sp));
#else
    sp = (uintptr_t)__builtin_frame_address(0);
#endif
    if (sp < limit || frame_bytes > sp - limit) {
        keel_trap_with_kind(KEEL_TRAP_KIND_QUOTA_EXCEEDED, "coroutine stack overflow");
    }
}

void* keel_systemstack_call(void* (*fn)(void*), void* arg) {
    return keel_carrier_call_on_native_stack(fn, arg);
}

bool keel_coro_set_slab_stack_size(size_t bytes) {
    if (bytes && bytes != KEEL_CORO_SLAB_SMALL_STACK_SIZE &&
        bytes != KEEL_CORO_SLAB_DEFAULT_STACK_SIZE) return false;
#if defined(_WIN32)
    if (bytes) return false; /* CreateFiberEx owns its stack allocation. */
#endif
    atomic_store_explicit(&slab_size_override, bytes, memory_order_relaxed);
    return true;
}

size_t keel_stack_slab_size(void) {
#if defined(_WIN32)
    return 0;
#else
    size_t bytes = atomic_load_explicit(&slab_size_override, memory_order_relaxed);
    if (bytes) return bytes;
    const char* enabled = getenv("KEEL_STACK_SLAB");
    if (!enabled) enabled = getenv("KEEL_CORO_SLAB_STACKS");
    return enabled && strcmp(enabled, "1") == 0 ? KEEL_CORO_SLAB_DEFAULT_STACK_SIZE : 0;
#endif
}

#if !defined(_WIN32)
enum { SLAB_SHARDS = 8 };

typedef struct {
    keel_os_mutex_t gate;
    keel_stack_slab_t* all;
    keel_stack_slab_t* available;
    size_t count;
    size_t live;
    size_t idle;
    uint64_t reused;
    uint64_t reclaimed;
} keel_slab_shard_t;

struct keel_coro_slab_pool {
    size_t stack_size;
    size_t slot_count;
    atomic_uint next_shard;
    keel_slab_shard_t shards[SLAB_SHARDS];
};

struct keel_stack_slab {
    keel_slab_shard_t* shard;
    keel_stack_slab_t* next;
    keel_stack_slab_t* next_available;
    keel_stack_t* free_slots;
    void* base;
    size_t live;
    bool reclaimed;
    keel_stack_t slots[];
};

static keel_coro_slab_pool_t* slab_pool_create(size_t stack_size) {
    keel_coro_slab_pool_t* pool = calloc(1, sizeof(*pool));
    if (!pool) return NULL;
    pool->stack_size = stack_size;
    pool->slot_count = KEEL_CORO_SLAB_SIZE / stack_size;
    atomic_init(&pool->next_shard, 0);
    for (size_t i = 0; i < SLAB_SHARDS; ++i) {
        if (keel_os_mutex_init(&pool->shards[i].gate)) continue;
        while (i) keel_os_mutex_destroy(&pool->shards[--i].gate);
        free(pool);
        return NULL;
    }
    return pool;
}

static bool slab_grow(keel_coro_slab_pool_t* pool, keel_slab_shard_t* shard) {
    keel_stack_slab_t* slab = calloc(1, sizeof(*slab) + pool->slot_count * sizeof(keel_stack_t));
    if (!slab) return false;
    void* base = mmap(NULL, KEEL_CORO_SLAB_SIZE, PROT_READ | PROT_WRITE,
                      MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (base == MAP_FAILED) {
        free(slab);
        return false;
    }
    slab->base = base;
    slab->shard = shard;
    for (size_t i = pool->slot_count; i-- > 0;) {
        keel_stack_t* slot = &slab->slots[i];
        slot->base = (char*)base + i * pool->stack_size;
        slot->bytes = pool->stack_size;
        slot->slab = slab;
        slot->next = slab->free_slots;
        slab->free_slots = slot;
    }
    slab->next = shard->all;
    slab->next_available = shard->available;
    shard->all = shard->available = slab;
    ++shard->count;
    ++shard->idle;
    return true;
}

static keel_stack_t* slab_acquire(keel_coro_slab_pool_t* pool) {
    unsigned index = atomic_fetch_add_explicit(&pool->next_shard, 1, memory_order_relaxed);
    keel_slab_shard_t* shard = &pool->shards[index % SLAB_SHARDS];
    keel_os_mutex_lock(&shard->gate);
    keel_stack_t* slot = NULL;
    if (shard->available || slab_grow(pool, shard)) {
        keel_stack_slab_t* slab = shard->available;
        slot = slab->free_slots;
        slab->free_slots = slot->next;
        if (!slab->free_slots) shard->available = slab->next_available;
        if (slab->live++ == 0) --shard->idle;
        ++shard->live;
        shard->reused += slot->used;
        slot->used = true;
        slab->reclaimed = false;
    }
    keel_os_mutex_unlock(&shard->gate);
    return slot;
}

static void slab_release(keel_stack_t* slot) {
    keel_stack_slab_t* slab = slot->slab;
    keel_slab_shard_t* shard = slab->shard;
    keel_os_mutex_lock(&shard->gate);
    if (!slab->free_slots) {
        slab->next_available = shard->available;
        shard->available = slab;
    }
    slot->next = slab->free_slots;
    slab->free_slots = slot;
    if (--slab->live == 0) ++shard->idle;
    --shard->live;
    keel_os_mutex_unlock(&shard->gate);
}

static void slab_pool_destroy(keel_coro_slab_pool_t* pool) {
    for (size_t i = 0; i < SLAB_SHARDS; ++i) {
        keel_slab_shard_t* shard = &pool->shards[i];
        if (shard->live) abort();
        while (shard->all) {
            keel_stack_slab_t* slab = shard->all;
            shard->all = slab->next;
            if (munmap(slab->base, KEEL_CORO_SLAB_SIZE)) abort();
            free(slab);
        }
        keel_os_mutex_destroy(&shard->gate);
    }
    free(pool);
}

static bool discard_stack_pages(void* base, size_t bytes) {
#ifdef MADV_FREE
    if (madvise(base, bytes, MADV_FREE) == 0) return true;
#endif
    return madvise(base, bytes, MADV_DONTNEED) == 0;
}

static size_t slab_pool_reclaim(keel_coro_slab_pool_t* pool) {
    size_t count = 0;
    for (size_t i = 0; i < SLAB_SHARDS; ++i) {
        keel_slab_shard_t* shard = &pool->shards[i];
        keel_os_mutex_lock(&shard->gate);
        for (keel_stack_slab_t* slab = shard->available; slab; slab = slab->next_available) {
            if (!slab->live && !slab->reclaimed && discard_stack_pages(slab->base, KEEL_CORO_SLAB_SIZE)) {
                slab->reclaimed = true;
                ++shard->reclaimed;
                ++count;
            }
        }
        keel_os_mutex_unlock(&shard->gate);
    }
    return count;
}

static keel_coro_slab_stats_t slab_pool_stats(keel_coro_slab_pool_t* pool, uint64_t* reused) {
    keel_coro_slab_stats_t stats = {.stack_size = pool->stack_size};
    for (size_t i = 0; i < SLAB_SHARDS; ++i) keel_os_mutex_lock(&pool->shards[i].gate);
    for (size_t i = 0; i < SLAB_SHARDS; ++i) {
        const keel_slab_shard_t* shard = &pool->shards[i];
        stats.slab_count += shard->count;
        stats.active_stacks += shard->live;
        stats.idle_slabs += shard->idle;
        stats.reclaimed_slabs += shard->reclaimed;
        if (reused) *reused += shard->reused;
    }
    for (size_t i = SLAB_SHARDS; i-- > 0;) keel_os_mutex_unlock(&pool->shards[i].gate);
    stats.vma_count = stats.slab_count;
    return stats;
}
#endif

#if defined(_WIN32)
static void CALLBACK fiber_entry(void* arg) {
    (void)arg;
    for (;;) keel_exec_entry();
}
#else
static void stack_entry(void) {
    keel_exec_entry();
    abort();
}
#endif

#if !defined(_WIN32)
#if defined(__x86_64__)
_Static_assert(offsetof(keel_coro_ctx_t, r15) == 48, "SysV context layout");

__attribute__((noinline, naked))
static void keel_ctx_switch(keel_coro_ctx_t* from __attribute__((unused)),
                            keel_coro_ctx_t* to __attribute__((unused)),
                            void (*entry)(void) __attribute__((unused))) {
    __asm__ volatile(
        "movq %rsp, 0(%rdi)\n\t"
        "movq %rbx, 8(%rdi)\n\t"
        "movq %rbp, 16(%rdi)\n\t"
        "movq %r12, 24(%rdi)\n\t"
        "movq %r13, 32(%rdi)\n\t"
        "movq %r14, 40(%rdi)\n\t"
        "movq %r15, 48(%rdi)\n\t"
        "movq 0(%rsi), %rsp\n\t"
        "movq 8(%rsi), %rbx\n\t"
        "movq 16(%rsi), %rbp\n\t"
        "movq 24(%rsi), %r12\n\t"
        "movq 32(%rsi), %r13\n\t"
        "movq 40(%rsi), %r14\n\t"
        "movq 48(%rsi), %r15\n\t"
        /* A saved RSP points at the switch call's return address (8 mod
         * 16). A new stack starts at its aligned, untouched top. */
        "testb $8, %spl\n\t"
        "jnz 1f\n\t"
        "pushq $0\n\t"
        "jmpq *%rdx\n\t"
        "1:\n\t"
        "ret\n\t");
}

#elif defined(__aarch64__) || defined(__arm64__)
_Static_assert(offsetof(keel_coro_ctx_t, sp) == 96, "AAPCS64 stack pointer offset");
_Static_assert(offsetof(keel_coro_ctx_t, d15) == 160, "AAPCS64 context layout");

__attribute__((noinline, naked))
static void keel_ctx_switch(keel_coro_ctx_t* from __attribute__((unused)),
                            keel_coro_ctx_t* to __attribute__((unused))) {
    __asm__ volatile(
        "stp x19, x20, [x0, #0]\n\t"
        "stp x21, x22, [x0, #16]\n\t"
        "stp x23, x24, [x0, #32]\n\t"
        "stp x25, x26, [x0, #48]\n\t"
        "stp x27, x28, [x0, #64]\n\t"
        "stp x29, x30, [x0, #80]\n\t"
        "mov x9, sp\n\t"
        "str x9, [x0, #96]\n\t"
        "stp d8, d9, [x0, #104]\n\t"
        "stp d10, d11, [x0, #120]\n\t"
        "stp d12, d13, [x0, #136]\n\t"
        "stp d14, d15, [x0, #152]\n\t"
        "ldp x19, x20, [x1, #0]\n\t"
        "ldp x21, x22, [x1, #16]\n\t"
        "ldp x23, x24, [x1, #32]\n\t"
        "ldp x25, x26, [x1, #48]\n\t"
        "ldp x27, x28, [x1, #64]\n\t"
        "ldp x29, x30, [x1, #80]\n\t"
        "ldr x9, [x1, #96]\n\t"
        "mov sp, x9\n\t"
        "ldp d8, d9, [x1, #104]\n\t"
        "ldp d10, d11, [x1, #120]\n\t"
        "ldp d12, d13, [x1, #136]\n\t"
        "ldp d14, d15, [x1, #152]\n\t"
        "ret\n\t");
}

#else
#error Unsupported coroutine context architecture
#endif
#endif

#if !defined(_WIN32)
enum { GUARDED_STACK_BATCH = 8 };

static keel_stack_t* stack_create_guarded(size_t count) {
    long page_size = sysconf(_SC_PAGESIZE);
    if (page_size <= 0 || (uint64_t)page_size > (SIZE_MAX - KEEL_CORO_STACK_SIZE) / 2) return NULL;
    size_t guard = (size_t)page_size;
    size_t usable = ((KEEL_CORO_STACK_SIZE + guard - 1) / guard) * guard;
    size_t stride = usable + guard;
    if (stride > SIZE_MAX / count) return NULL;
    size_t bytes = stride * count;
    char* base = mmap(NULL, bytes, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (base == MAP_FAILED) return NULL;

    /* Every slot starts inaccessible. Enable each usable range separately
     * so even neighboring stacks have an OS-enforced guard between them. */
    keel_stack_t* head = NULL;
    for (size_t i = 0; i < count; ++i) {
        char* slot = base + i * stride;
        if (mprotect(slot + guard, usable, PROT_READ | PROT_WRITE)) goto fail;
        keel_stack_t* stack = calloc(1, sizeof(*stack));
        if (!stack) goto fail;
        stack->base = slot;
        stack->bytes = stride;
        stack->guard = guard;
        stack->next = head;
        head = stack;
    }
    return head;

fail:
    while (head) {
        keel_stack_t* stack = head;
        head = stack->next;
        free(stack);
    }
    if (munmap(base, bytes)) abort();
    return NULL;
}
#endif

static keel_stack_t* stack_create(void) {
#if defined(_WIN32)
    keel_stack_t* stack = calloc(1, sizeof(*stack));
    if (!stack) return NULL;
    stack->bytes = KEEL_CORO_STACK_SIZE;
    /* Start with a page of commit. The OS owns the growth guard and
     * rounds the commit up to the system page size. */
    stack->base = CreateFiberEx(4096, stack->bytes, FIBER_FLAG_FLOAT_SWITCH, fiber_entry, NULL);
    if (!stack->base) {
        free(stack);
        return NULL;
    }
    return stack;
#else
    return stack_create_guarded(1);
#endif
}

static void stack_destroy(keel_stack_t* stack) {
#if defined(_WIN32)
    DeleteFiber(stack->base);
#else
    if (munmap(stack->base, stack->bytes)) abort();
#endif
    free(stack);
}

static void stack_reclaim(keel_stack_t* stack) {
#if !defined(_WIN32)
    (void)discard_stack_pages(keel_stack_usable_low(stack), stack->bytes - stack->guard);
#else
    (void)stack; /* Fibers own their stack memory. Eviction uses DeleteFiber. */
#endif
}

void* keel_stack_usable_low(const keel_stack_t* stack) {
    return (char*)stack->base + stack->guard;
}

void* keel_stack_usable_top(const keel_stack_t* stack) {
    return (char*)stack->base + stack->bytes;
}

void* keel_stack_sp(const keel_machine_ctx_t* ctx) {
#if defined(_WIN32)
    (void)ctx;
    return NULL;
#elif defined(__aarch64__) || defined(__arm64__)
    return ctx->coro.ctx.sp;
#else
    return ctx->coro.ctx.rsp;
#endif
}

size_t keel_stack_reclaim_below_sp(keel_stack_t* stack, void* current_sp) {
#if KEEL_CORO_FREEZE_SUPPORTED == 0
    (void)stack;
    (void)current_sp;
    return 0;
#else
    if (!stack || !current_sp || stack->guard < 4096) return 0;
    uintptr_t low = (uintptr_t)keel_stack_usable_low(stack);
    uintptr_t top = (uintptr_t)keel_stack_usable_top(stack);
    uintptr_t sp = (uintptr_t)current_sp;
    if (sp <= low) return 0;
    if (sp > top) sp = top;
    /* The switch saves the unadjusted RSP/SP. Preserve the SysV x86-64
     * and Darwin arm64 red zone, using the same margin on other arm64. */
    const uintptr_t redzone = 128;
    if (sp - low <= redzone) return 0;
    uintptr_t reclaim_end = (sp - redzone) & ~(uintptr_t)(stack->guard - 1);
    size_t bytes = (size_t)(reclaim_end - low);
    size_t pages = bytes / stack->guard;
    return pages && discard_stack_pages((void*)low, bytes) ? pages : 0;
#endif
}

size_t keel_stack_pool_reclaim_all(keel_stack_pool_t* pool) {
    if (!pool) return 0;
#if !defined(_WIN32)
    if (pool->slab) return slab_pool_reclaim(pool->slab) * pool->slab->slot_count;
#endif
    keel_os_mutex_lock(&pool->gate);
    size_t reclaimed = 0;
    for (keel_stack_t* stack = pool->head; stack; stack = stack->next) {
        stack_reclaim(stack);
#if !defined(_WIN32)
        if (stack->guard) pool->stats.reclaimed_pages += (stack->bytes - stack->guard) / stack->guard;
#endif
        ++reclaimed;
    }
    keel_os_mutex_unlock(&pool->gate);
    return reclaimed;
}

void keel_stack_pool_note_freeze(keel_stack_pool_t* pool, size_t bytes) {
    if (!pool) return;
    keel_os_mutex_lock(&pool->gate);
    ++pool->stats.freeze_count;
    ++pool->stats.frozen_live;
    pool->stats.frozen_bytes_live += bytes;
    if (pool->stats.frozen_bytes_live > pool->stats.frozen_bytes_peak) {
        pool->stats.frozen_bytes_peak = pool->stats.frozen_bytes_live;
    }
    keel_os_mutex_unlock(&pool->gate);
}

void keel_stack_pool_note_thaw(keel_stack_pool_t* pool, size_t bytes) {
    if (!pool) return;
    keel_os_mutex_lock(&pool->gate);
    ++pool->stats.thaw_count;
    if (pool->stats.frozen_live) --pool->stats.frozen_live;
    pool->stats.frozen_bytes_live =
        pool->stats.frozen_bytes_live > bytes ? pool->stats.frozen_bytes_live - bytes : 0;
    keel_os_mutex_unlock(&pool->gate);
}

void keel_stack_pool_note_pin_promotion(keel_stack_pool_t* pool) {
    if (!pool) return;
    keel_os_mutex_lock(&pool->gate);
    ++pool->stats.pin_promotions;
    keel_os_mutex_unlock(&pool->gate);
}

void keel_stack_pool_note_reclaim(keel_stack_pool_t* pool, size_t pages) {
    if (!pool || !pages) return;
    keel_os_mutex_lock(&pool->gate);
    pool->stats.reclaimed_pages += pages;
    keel_os_mutex_unlock(&pool->gate);
}

bool keel_stack_pool_init(keel_stack_pool_t* pool, size_t capacity, size_t reclaim_watermark) {
    memset(pool, 0, sizeof(*pool));
    atomic_init(&pool->carrier_cached, 0);
    atomic_init(&pool->carrier_reused, 0);
    pool->capacity = capacity;
    pool->reclaim_watermark = reclaim_watermark;
    if (!keel_os_mutex_init(&pool->gate)) return false;
#if !defined(_WIN32)
    size_t bytes = keel_stack_slab_size();
    if (bytes && !(pool->slab = slab_pool_create(bytes))) {
        keel_os_mutex_destroy(&pool->gate);
        return false;
    }
#endif
    return true;
}

void keel_stack_pool_destroy(keel_stack_pool_t* pool) {
#if !defined(_WIN32)
    if (pool->slab) {
        slab_pool_destroy(pool->slab);
        pool->slab = NULL;
    }
#endif
    if (pool->stats.live_stacks != 0) abort();
    while (pool->head) {
        keel_stack_t* stack = pool->head;
        pool->head = stack->next;
        stack_destroy(stack);
    }
    pool->cached = 0;
    pool->stats.cached_stacks = 0;
    keel_os_mutex_destroy(&pool->gate);
}

keel_stack_stats_t keel_stack_pool_stats(keel_stack_pool_t* pool) {
#if !defined(_WIN32)
    if (pool->slab) {
        uint64_t reused = 0;
        keel_coro_slab_stats_t slab = slab_pool_stats(pool->slab, &reused);
        return (keel_stack_stats_t){
            .total_allocated = slab.slab_count,
            .pool_reused = reused,
            .live_stacks = slab.active_stacks,
            .cached_stacks = slab.slab_count * pool->slab->slot_count - slab.active_stacks,
        };
    }
#endif
    keel_os_mutex_lock(&pool->gate);
    keel_stack_stats_t stats = pool->stats;
    size_t cached = atomic_load_explicit(&pool->carrier_cached, memory_order_relaxed);
    if (cached > stats.live_stacks) cached = stats.live_stacks;
    stats.live_stacks -= cached;
    stats.cached_stacks += cached;
    stats.pool_reused += atomic_load_explicit(&pool->carrier_reused, memory_order_relaxed);
    keel_os_mutex_unlock(&pool->gate);
    return stats;
}

keel_coro_slab_stats_t keel_stack_pool_slab_stats(keel_stack_pool_t* pool) {
#if !defined(_WIN32)
    if (pool && pool->slab) return slab_pool_stats(pool->slab, NULL);
#else
    (void)pool;
#endif
    return (keel_coro_slab_stats_t){0};
}

keel_stack_t* keel_stack_acquire(keel_stack_pool_t* pool) {
    if (!pool) return stack_create();
#if !defined(_WIN32)
    if (pool->slab) return slab_acquire(pool->slab);
#endif
    keel_os_mutex_lock(&pool->gate);
    keel_stack_t* stack = pool->head;
#if !defined(_WIN32)
    /* Wait for a burst before reserving extra stacks. Unused slots count
     * against the same idle limit as returned stacks. Each can be unmapped
     * independently if the pool is full when a task returns it. */
    if (!stack && pool->capacity >= GUARDED_STACK_BATCH &&
        pool->stats.live_stacks >= pool->capacity) {
        stack = stack_create_guarded(GUARDED_STACK_BATCH);
        if (stack) {
            pool->cached = GUARDED_STACK_BATCH;
            pool->stats.total_allocated += GUARDED_STACK_BATCH;
        }
    }
#endif
    if (stack) {
        pool->head = stack->next;
        --pool->cached;
        pool->stats.cached_stacks = pool->cached;
        pool->stats.pool_reused += stack->used;
        stack->used = true;
        ++pool->stats.live_stacks;
        keel_os_mutex_unlock(&pool->gate);
        return stack;
    }
    keel_os_mutex_unlock(&pool->gate);

    stack = stack_create();
    if (stack) {
        stack->used = true;
        keel_os_mutex_lock(&pool->gate);
        ++pool->stats.total_allocated;
        ++pool->stats.live_stacks;
        keel_os_mutex_unlock(&pool->gate);
    }
    return stack;
}

bool keel_stack_can_cache_locally(const keel_stack_pool_t* pool) {
#if KEEL_CORO_FREEZE_SUPPORTED
    return !pool || (!pool->slab && pool->reclaim_watermark == KEEL_STACK_RECLAIM_DISABLED);
#else
    (void)pool;
    return false;
#endif
}

static void stack_release_regular(keel_stack_pool_t* pool, keel_stack_t* stack, bool cache) {
    if (pool) {
        keel_os_mutex_lock(&pool->gate);
        --pool->stats.live_stacks;
        if (cache && pool->cached < pool->capacity) {
            if (pool->cached >= pool->reclaim_watermark) stack_reclaim(stack);
            stack->next = pool->head;
            pool->head = stack;
            ++pool->cached;
            pool->stats.cached_stacks = pool->cached;
            keel_os_mutex_unlock(&pool->gate);
            return;
        }
        keel_os_mutex_unlock(&pool->gate);
    }
    stack_destroy(stack);
}

void keel_stack_release_uncached(keel_stack_pool_t* pool, keel_stack_t* stack) {
    stack_release_regular(pool, stack, false);
}

void keel_stack_release(keel_stack_pool_t* pool, keel_stack_t* stack) {
#if !defined(_WIN32)
    if (stack->slab) {
        slab_release(stack);
        return;
    }
#endif
    stack_release_regular(pool, stack, true);
}

#if !defined(_WIN32)
static void save_fp_env(keel_machine_ctx_t* ctx) {
#if defined(__x86_64__)
    uint16_t control;
    __asm__ volatile("fnstcw %0" : "=m"(control));
    ctx->fp_control = control;
    __asm__ volatile("stmxcsr %0" : "=m"(ctx->fp_status));
#else
    uint64_t status;
    __asm__ volatile("mrs %0, fpcr" : "=r"(ctx->fp_control));
    __asm__ volatile("mrs %0, fpsr" : "=r"(status));
    ctx->fp_status = (uint32_t)status;
#endif
}

static void load_fp_env(const keel_machine_ctx_t* ctx) {
#if defined(__x86_64__)
    uint16_t control = (uint16_t)ctx->fp_control;
    __asm__ volatile("fldcw %0" : : "m"(control));
    __asm__ volatile("ldmxcsr %0" : : "m"(ctx->fp_status));
#else
    uint64_t current_fpcr;
    __asm__ volatile("mrs %0, fpcr" : "=r"(current_fpcr));
    if (current_fpcr != ctx->fp_control) {
        __asm__ volatile("msr fpcr, %0" : : "r"(ctx->fp_control));
    }
    uint64_t current_fpsr;
    __asm__ volatile("mrs %0, fpsr" : "=r"(current_fpsr));
    if ((uint32_t)current_fpsr != ctx->fp_status) {
        __asm__ volatile("msr fpsr, %0" : : "r"((uint64_t)ctx->fp_status));
    }
#endif
}
#endif

void keel_stack_prepare(keel_stack_t* stack, keel_machine_ctx_t* ctx) {
    keel_stack_attach(stack, ctx);
#if defined(_WIN32)
    if (fegetenv(&ctx->fp_env)) abort();
#else
    uintptr_t top = ((uintptr_t)stack->base + stack->bytes) & ~(uintptr_t)15;
#if defined(__x86_64__)
    ctx->coro.ctx.rsp = (void*)top;
#else
    ctx->coro.ctx.sp = (void*)top;
#if defined(__arm64e__)
    ctx->coro.ctx.lr = __builtin_ptrauth_strip((void*)stack_entry, 0);
#else
    ctx->coro.ctx.lr = (void*)stack_entry;
#endif
#endif
    save_fp_env(ctx);
#endif
}

void keel_stack_attach(keel_stack_t* stack, keel_machine_ctx_t* ctx) {
    ctx->coro.stack_size = stack->bytes;
#if defined(_WIN32)
    ctx->coro.ctx.fiber = stack->base;
#else
    ctx->coro.stack_base = stack->base;
    ctx->stack_bottom = (char*)stack->base + stack->guard;
    ctx->stack_bytes = stack->bytes - stack->guard;
    ctx->stack_limit = (uintptr_t)ctx->stack_bottom + KEEL_CORO_GUARD_SIZE;
#endif
}

bool keel_stack_enter_thread(keel_machine_ctx_t* ctx, bool* converted) {
    *converted = false;
    ctx->native_stack = !keel_carrier_on_coro_stack();
#if defined(_WIN32)
    if (IsThreadAFiber()) {
        ctx->coro.ctx.fiber = GetCurrentFiber();
    } else {
        ctx->coro.ctx.fiber = ConvertThreadToFiberEx(NULL, FIBER_FLAG_FLOAT_SWITCH);
        if (!ctx->coro.ctx.fiber) return false;
        *converted = true;
    }
#else
    if (!prepare_guard_carrier()) return false;
    if (!ctx->native_stack) {
        keel_carrier_copy_stack_bounds(ctx);
        /* A nested drain resumes on its parent coroutine's stack. */
        ctx->coro.stack_base = (void*)atomic_load_explicit(&guard_carrier->guard, memory_order_relaxed);
    } else {
#if defined(__APPLE__)
        pthread_t self = pthread_self();
        ctx->stack_bytes = pthread_get_stacksize_np(self);
        ctx->stack_bottom = (char*)pthread_get_stackaddr_np(self) - ctx->stack_bytes;
#elif defined(__linux__)
        pthread_attr_t attrs;
        if (!pthread_getattr_np(pthread_self(), &attrs)) {
            (void)pthread_attr_getstack(&attrs, &ctx->stack_bottom, &ctx->stack_bytes);
            pthread_attr_destroy(&attrs);
        }
#endif
    }
#endif
    return true;
}

void keel_stack_leave_thread(bool converted) {
#if defined(_WIN32)
    if (converted && !ConvertFiberToThread()) abort();
#else
    (void)converted;
#endif
}

void keel_stack_first_entry(keel_machine_ctx_t* ctx) {
#if defined(_WIN32)
    /* A recycled Fiber starts with the new task's floating-point state. */
    if (fesetenv(&ctx->fp_env)) abort();
#elif defined(KEEL_ASAN_FIBERS)
    __sanitizer_finish_switch_fiber(ctx->sanitizer_fake_stack, NULL, NULL);
#else
    (void)ctx;
#endif
}

void keel_stack_switch(keel_machine_ctx_t* from, keel_machine_ctx_t* to, bool exiting) {
    current_stack_limit = to->stack_limit;
#if defined(_WIN32)
    if (fegetenv(&from->fp_env)) abort();
    SwitchToFiber(to->coro.ctx.fiber);
    /* Preserve the C floating-point environment across every dispatch.
     * A recycled Fiber can resume a terminal switch after its old record
     * has been freed, so only a live context may restore from its record. */
    if (!exiting && fesetenv(&from->fp_env)) abort();
#else
#if defined(KEEL_ASAN_FIBERS)
    __sanitizer_start_switch_fiber(exiting ? NULL : &from->sanitizer_fake_stack,
                                   to->stack_bottom, to->stack_bytes);
#else
    (void)exiting;
#endif
    save_fp_env(from);
    load_fp_env(to);
    /* Slab stacks have equal mapping and usable bases, with no guard page. */
    uintptr_t guard = to->coro.stack_base != to->stack_bottom ? (uintptr_t)to->coro.stack_base : 0;
    atomic_store_explicit(&guard_carrier->guard, guard, memory_order_relaxed);
#if defined(__x86_64__)
    keel_ctx_switch(&from->coro.ctx, &to->coro.ctx, stack_entry);
#else
    keel_ctx_switch(&from->coro.ctx, &to->coro.ctx);
#endif
    keel_stack_first_entry(from);
#endif
}

/* A trap resumes the live isolation caller at the instruction after its save.
 * Keep the return address out of the x86 stack slot that later calls reuse. */
#if defined(_WIN32)
_Noreturn void keel_trap_restore_regs(keel_trap_regs_t* regs) {
    RtlRestoreContext(regs, NULL);
    abort();
}
#elif defined(__x86_64__)
_Static_assert(offsetof(keel_trap_regs_t, pc) == 56, "SysV trap PC offset");
_Static_assert(offsetof(keel_trap_regs_t, mxcsr) == 64, "SysV trap MXCSR offset");
_Static_assert(offsetof(keel_trap_regs_t, x87_control) == 68, "SysV trap x87 offset");

__attribute__((noinline, naked))
int keel_trap_save_regs(keel_trap_regs_t* regs __attribute__((unused))) {
    __asm__ volatile(
        "leaq 8(%rsp), %rax\n\t"
        "movq %rax, 0(%rdi)\n\t"
        "movq %rbx, 8(%rdi)\n\t"
        "movq %rbp, 16(%rdi)\n\t"
        "movq %r12, 24(%rdi)\n\t"
        "movq %r13, 32(%rdi)\n\t"
        "movq %r14, 40(%rdi)\n\t"
        "movq %r15, 48(%rdi)\n\t"
        "movq (%rsp), %rax\n\t"
        "movq %rax, 56(%rdi)\n\t"
        "stmxcsr 64(%rdi)\n\t"
        "fnstcw 68(%rdi)\n\t"
        "xorl %eax, %eax\n\t"
        "ret\n\t");
}

__attribute__((noinline, naked))
_Noreturn void keel_trap_restore_regs(keel_trap_regs_t* regs __attribute__((unused))) {
    __asm__ volatile(
        "ldmxcsr 64(%rdi)\n\t"
        "fldcw 68(%rdi)\n\t"
        "movq 0(%rdi), %rsp\n\t"
        "movq 8(%rdi), %rbx\n\t"
        "movq 16(%rdi), %rbp\n\t"
        "movq 24(%rdi), %r12\n\t"
        "movq 32(%rdi), %r13\n\t"
        "movq 40(%rdi), %r14\n\t"
        "movq 48(%rdi), %r15\n\t"
        "movl $1, %eax\n\t"
        "jmp *56(%rdi)\n\t");
}
#else
_Static_assert(offsetof(keel_trap_regs_t, fpcr) == 168, "AAPCS64 trap FPCR offset");
_Static_assert(offsetof(keel_trap_regs_t, fpsr) == 176, "AAPCS64 trap FPSR offset");

__attribute__((noinline, naked))
int keel_trap_save_regs(keel_trap_regs_t* regs __attribute__((unused))) {
    __asm__ volatile(
        "stp x19, x20, [x0, #0]\n\t"
        "stp x21, x22, [x0, #16]\n\t"
        "stp x23, x24, [x0, #32]\n\t"
        "stp x25, x26, [x0, #48]\n\t"
        "stp x27, x28, [x0, #64]\n\t"
        "stp x29, x30, [x0, #80]\n\t"
        "mov x9, sp\n\t"
        "str x9, [x0, #96]\n\t"
        "stp d8, d9, [x0, #104]\n\t"
        "stp d10, d11, [x0, #120]\n\t"
        "stp d12, d13, [x0, #136]\n\t"
        "stp d14, d15, [x0, #152]\n\t"
        "mrs x9, fpcr\n\t"
        "mrs x10, fpsr\n\t"
        "stp x9, x10, [x0, #168]\n\t"
        "mov w0, #0\n\t"
        "ret\n\t");
}

__attribute__((noinline, naked))
_Noreturn void keel_trap_restore_regs(keel_trap_regs_t* regs __attribute__((unused))) {
    __asm__ volatile(
        "ldp x9, x10, [x0, #168]\n\t"
        "msr fpcr, x9\n\t"
        "msr fpsr, x10\n\t"
        "ldp x19, x20, [x0, #0]\n\t"
        "ldp x21, x22, [x0, #16]\n\t"
        "ldp x23, x24, [x0, #32]\n\t"
        "ldp x25, x26, [x0, #48]\n\t"
        "ldp x27, x28, [x0, #64]\n\t"
        "ldp x29, x30, [x0, #80]\n\t"
        "ldr x9, [x0, #96]\n\t"
        "mov sp, x9\n\t"
        "ldp d8, d9, [x0, #104]\n\t"
        "ldp d10, d11, [x0, #120]\n\t"
        "ldp d12, d13, [x0, #136]\n\t"
        "ldp d14, d15, [x0, #152]\n\t"
        "mov w0, #1\n\t"
        "ret\n\t");
}
#endif

typedef struct {
    uintptr_t prev;
    uintptr_t pc;
} keel_trap_fp_record_t;

static uintptr_t trap_raw_pc(uintptr_t pc) {
#if defined(__arm64e__)
    return (uintptr_t)__builtin_ptrauth_strip((void*)pc, 0);
#else
    return pc;
#endif
}

static bool trap_read_frame(uintptr_t fp, uintptr_t low, uintptr_t high,
                            keel_trap_fp_record_t* record) {
    if (fp < low || fp % _Alignof(keel_trap_fp_record_t)) return false;
    if (high) {
        if (fp > high || high - fp < sizeof(*record)) return false;
        memcpy(record, (const void*)fp, sizeof(*record));
        return true;
    }
#if defined(__linux__)
    /* The raw OS thread may never have registered its stack. A bounded
     * kernel copy validates readability without allocating stack metadata. */
    struct iovec local = {record, sizeof(*record)};
    struct iovec remote = {(void*)fp, sizeof(*record)};
    return syscall(SYS_process_vm_readv, getpid(), &local, 1UL, &remote, 1UL, 0UL) ==
           (ssize_t)sizeof(*record);
#else
    return false;
#endif
}

void keel_trap_capture_pcs(keel_trap_info_t* info, uintptr_t fp, uintptr_t pc) {
    const size_t capacity = sizeof(info->pcs) / sizeof(info->pcs[0]);
    if (info->pc_count >= capacity) return;
    if (pc) info->pcs[info->pc_count++] = trap_raw_pc(pc);
    if (!fp) return;

    keel_trap_fp_record_t record;
    uintptr_t low = 0, high = 0;
#if defined(__GNUC__) || defined(__clang__)
    uintptr_t active_stack = (uintptr_t)__builtin_frame_address(0);
#elif defined(_MSC_VER)
    uintptr_t active_stack = (uintptr_t)_AddressOfReturnAddress();
#else
    uintptr_t active_stack = (uintptr_t)&record;
#endif
#if defined(__APPLE__)
    pthread_t self = pthread_self();
    high = (uintptr_t)pthread_get_stackaddr_np(self);
    low = high - pthread_get_stacksize_np(self);
    /* On a cold native thread this avoids even initializing runtime TLS. */
    if (active_stack < low || active_stack >= high) low = high = 0;
#elif defined(_WIN32)
    const NT_TIB* tib = (const NT_TIB*)NtCurrentTeb();
    low = (uintptr_t)tib->StackLimit;
    high = (uintptr_t)tib->StackBase;
#endif
    if (!high) {
        keel_machine_ctx_t stack = {0};
        keel_carrier_copy_stack_bounds(&stack);
        low = (uintptr_t)stack.stack_bottom;
        high = low + stack.stack_bytes;
    }
    /* Return frames advance toward the high end of the active stack. */
    if (active_stack > low) low = active_stack;
    if (!trap_read_frame(fp, low, high, &record)) return;
    while (info->pc_count < capacity) {
        uintptr_t next = record.prev;
        if (next <= fp || next - fp > KEEL_CORO_STACK_SIZE) break;
        if (!trap_read_frame(next, low, high, &record) || !record.pc) break;
        info->pcs[info->pc_count++] = trap_raw_pc(record.pc);
        fp = next;
    }
}
