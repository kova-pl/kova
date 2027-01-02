#pragma once
#include <stdint.h>
#include <stdbool.h>

typedef struct KovaExecutionFactsViewV1 {
    uint64_t task_id, cpu_ns, parked_ns, ready_ns, cleanup_ns, cascade_drop_ns;
    uint64_t fuel;
    uint32_t unknown_flags, capabilities;
} KovaExecutionFactsViewV1;

enum {
    KOVA_FACT_CPU = 1, KOVA_FACT_PARKED = 2, KOVA_FACT_READY = 4,
    KOVA_FACT_CLEANUP = 8, KOVA_FACT_DROP = 16, KOVA_FACT_ALL = 31,
    KOVA_CAP_POLL = 1, KOVA_CAP_YIELD = 2, KOVA_CAP_MIGRATE = 4, KOVA_CAP_CANCEL = 8
};

typedef enum {
    KOVA_FINISHED, KOVA_READY, KOVA_RUNNING, KOVA_PARKED, KOVA_CLEANUP, KOVA_DROP, KOVA_PAUSED
} KovaExecutionPhase;

/* One exclusive owner, handed off with the task. CPU is inclusive of cleanup,
 * which includes cascade Drop. No CPU interval crosses a worker handoff.
 * UINT64_MAX denotes a missing sample. Unknown bits are sticky. */
typedef struct {
    KovaExecutionFactsViewV1 view;
    uint64_t quantum, epoch_limit, start;
    KovaExecutionPhase phase;
} KovaExecutionMeter;

void kova_meter_init(KovaExecutionMeter* meter, uint64_t id, uint64_t quantum,
                     uint64_t epoch_limit);
void kova_meter_transition(KovaExecutionMeter* meter, KovaExecutionPhase next,
                           uint64_t monotonic_ns, uint64_t thread_ns);
bool kova_meter_checkpoint(KovaExecutionMeter* meter, uint64_t cost, uint64_t epoch,
                           uint32_t capabilities);

struct sl_task_view;
void kova_sl_task_release(struct sl_task_view* task);
void kova_sl_task_recycle(struct sl_task_view* task);

typedef void (*KovaCleanupHook)(uintptr_t task, bool entering);
void kova_sl_install_cleanup_hook(KovaCleanupHook hook);

/* Link the metered stackless object to enable this entry. Like the ordinary
 * stackless ABI, entry is either a legacy entry or (frame=true) an M23 init.
 * Supply a fresh initialized meter per spawn. Transfer exclusive access until
 * scheduler quiescence. Only the running task may read a snapshot meanwhile. */
int32_t kova_sl_spawn_metered(void* sched, uintptr_t entry, void* arg, void* out,
                              bool frame, KovaExecutionMeter* meter);
int32_t kova_sl_meter_checkpoint(uint64_t cost, uint64_t epoch, uint32_t caps);
bool kova_execution_attach(uintptr_t task, KovaExecutionMeter* meter);
void kova_execution_phase(uintptr_t task, KovaExecutionPhase next);
uint32_t kova_execution_pause(uintptr_t task);
bool kova_execution_due(uint64_t cost, uint64_t epoch, uint32_t caps);
bool kova_execution_ready_snapshot(uintptr_t task, KovaExecutionFactsViewV1* out);
bool kova_execution_read(KovaExecutionFactsViewV1* out);

/* Stack owned so a nested driver cannot overwrite the outer Drop phase. */
typedef struct {
    struct keel_task_ctx* ctx;
    KovaExecutionMeter* meter;
    KovaExecutionPhase saved;
} KovaDriveMeter;
KovaExecutionMeter* kova_execution_meter(struct keel_task_ctx* ctx);

/* Owner resolution must remain stable until the last frame is released.
 * Install during runtime initialization. A zero limit means unlimited. */
typedef struct {
    uint64_t live, peak, inline_live, heap_live;
} KovaFrameUsage;
typedef struct keel_task_ctx KovaFrameContext;
typedef void* (*KovaFrameOwner)(KovaFrameContext* ctx, uint64_t* limit);
void kova_frame_install_owner(KovaFrameOwner resolve);
KovaFrameUsage kova_frame_usage(KovaFrameContext* ctx);

uint64_t kova_execution_clock(bool thread);
enum {
    KOVA_RUN_L0, KOVA_RUN_L1, KOVA_RUN_L2
};
enum {
    KOVA_RUN_LATCHED = 1,
    KOVA_RUN_CONSERVATIVE_WALL = 2,
    KOVA_RUN_UNSAFE = 4
};

typedef enum {
    KOVA_METER_NONE, KOVA_METER_POLICY, KOVA_METER_DIAGNOSTIC, KOVA_METER_BOTH
} kova_meter_mode_t;
typedef enum {
    KOVA_METER_ATTACHED, KOVA_METER_MISSING, KOVA_METER_POLICY_UNAVAILABLE, KOVA_METER_INVALID
} kova_meter_attach_result_t;
typedef struct {
    uint64_t task_id, incarnation, quantum, fuel, epoch_limit;
    uint32_t capabilities, flags;
} kova_policy_meter_v1_t;
typedef struct {
    uint64_t cpu_ns, parked_ns, ready_ns, cleanup_ns, cascade_drop_ns, start_ns;
    uint32_t phase, unknown_flags;
    uint64_t sample_generation;
} kova_diag_meter_v1_t;
_Static_assert(sizeof(kova_policy_meter_v1_t) == 48, "policy ABI");
_Static_assert(sizeof(kova_diag_meter_v1_t) == 64, "diagnostic ABI");

kova_meter_attach_result_t kova_execution_attach_v2(uintptr_t task, KovaExecutionMeter* policy,
    uint64_t task_id, uint64_t incarnation, uint32_t mode);
void kova_execution_set_diagnostic_capacity(uint32_t capacity);
uint64_t kova_execution_missing_count(void);
bool kova_execution_attached(uintptr_t task, uint64_t incarnation);
void kova_execution_free(struct sl_task_view* task);
void kova_execution_phase_v2(uintptr_t task, uint64_t incarnation, KovaExecutionPhase next);
