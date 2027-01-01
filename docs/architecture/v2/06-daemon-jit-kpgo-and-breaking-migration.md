# SDD-06 — Kova Compiler v2

## Daemon Isolated JIT Execution Services, Self-Hosted KPGO + ThinLTO, Compiler Specialization & Clean-Slate Breaking Execution Playbook

| Property | Specification |
|---|---|
| Document | SDD-06, revision 1 |
| Target release | **0.5.3** |
| Integration branch | `feat/0.5.3-integration` |
| Inspected repository | `/private/tmp/wt-kova-design-ro` |
| Inspected commit | `30b0659ada4e5d5712a3aa9e89b92d16df6f14cb` |
| Upgrade policy | Single breaking release encompassing SDD-01 through SDD-06 |
| Bootstrap checkpoint | `v0.0.0-nightly.20270101HHMM`, pinned to the Wave 9C completion commit |
| Compiler execution model | AOT compiler, isolated CT-JIT and Runner children |
| Verification policy | Native, SHA-bound, parallel cross-platform qualification |
| Status | Proposed implementation specification |

**Scope of this inspection.** I read both architecture blueprints and inspected the requested implementation surfaces, with targeted checks of their bootstrap, runtime, backend and release dependencies. I did not modify the repository, run builds or tests, create commits, or publish artifacts.

The pinned checkout contains the two blueprints but no standalone numbered SDD-01–05 documents or canonical list of 13 named CI ratchets. Accordingly, §1 defines an explicit cross-SDD section map and §11 defines the 13 automated ratchets for this specification. These are proposed integration identifiers. Existing source anchors refer to the inspected commit.

Throughout this specification, **MUST** denotes a release-blocking requirement. New files, targets, commands and protocol versions are implementation deliverables unless identified as existing.

---

# 1. Architectural decision and cross-SDD contract

## 1.1 Release decision

The implementation follows the author's mandate.

> 大爆炸，破坏性更新可以，不背包袱，跳过 0.5.2，全部放在 0.5.3。

The following decisions supersede the release partitioning in the two architecture blueprints.

1. Skip `v0.5.2` entirely.
2. Deliver the complete Compiler v2 architecture in `0.5.3`.
3. Produce exactly one internal bootstrap checkpoint following Wave 9C.
4. Replace the current nightly bootstrap lock and portable seed in one coordinated transition.
5. Remove obsolete bootstrap source transformations, CTJ1, legacy native execution paths and the synthetic persistent test host.
6. Implement the final ownership, query, backend and execution contracts directly.
7. Use differential testing against frozen baseline binaries and fixtures throughout integration. Production compatibility adapters are unnecessary.
8. Require all release gates before tagging `v0.5.3`.

The checkpoint enables parallel implementation immediately. Its publication and seed verification remain mandatory release dependencies.

## 1.2 Blueprint references

The following short references are used throughout.

- **Q** — `docs/architecture/compiler-v2-query-mem-blueprint.md`
- **H** — `docs/architecture/compiler-v2-holistic-dogfooding-blueprint.md`

Their principal normative anchors are Q:57–98, Q:102–108, H:10–45, H:54–107 and H:111–146.

## 1.3 Binding integration section map

| SDD | Section | Binding responsibility | Blueprint anchor |
|---|---|---|---|
| SDD-01 | §1.1 | L0–L9 topology, dependency inversion, logical package map | H:54–72 |
| | §1.2 | `CompilerHost`, immutable session configuration, `RequestScope` | H:74–79,99 |
| | §1.3 | Admission, cancellation, supervision and quiescence | H:76–79,93 |
| | §1.4 | Diagnostics, observability and lifecycle instrumentation | H:89,104 |
| SDD-02 | §2.1 | T0–T4 `MemManager` and ledger budgets | Q:60–68 |
| | §2.2 | Independent immutable publication and snapshot leases | Q:57–74 |
| | §2.3 | Structural interning and stable persistent identities | Q:65,80 |
| | §2.4 | Reusable worker storage and pressure reclamation | Q:67–74 |
| SDD-03 | §3.1 | Query runtime, ordered dependencies and early cutoff | Q:76–81 |
| | §3.2 | Indexed package exports, workspace and sysroot | Q:77–80,90–92 |
| | §3.3 | Thirteen semantic projections and negative dependencies | Q:81–88 |
| | §3.4 | Persistent snapshots, artifact leases and CAS | Q:92,106–108 |
| SDD-04 | §4.1 | Source, syntax, outline and bounded recovery | H:82–83,100 |
| | §4.2 | Definition-level semantics, ownership, effects and monomorphization | H:84–85,101 |
| | §4.3 | Semantic CT requests, expansion and dependency recording | Q:87, H:115–123 |
| | §4.4 | Verification, proof authority and eight pure kernels | H:45,87,103,107 |
| SDD-05 | §5.1 | Immutable `DefPir`, pass contracts and coroutine certificates | H:86,102 |
| | §5.2 | Summary-driven CGU planning and validated backend input | Q:90–95 |
| | §5.3 | Direct Native, ABI planning, checked emitters and `AtomGraph` | Q:94–98 |
| | §5.4 | Persistent LLD, disk incremental linking and fallback | Q:96–98 |
| SDD-06 | §2–§5 | Isolated CT and Runner execution services | H:118–128 |
| | §6–§7 | Self-PGO, ThinLTO and compiler specialization | H:130–132 |
| | §8–§12 | Bootstrap transition, implementation waves and release verification | H:136–146 |

These identifiers establish the prerequisite graph for §10.

## 1.4 Non-negotiable invariants

| ID | Invariant |
|---|---|
| E01 | `kova`, `kova daemon`, compiler CPU workers and the bootstrap compiler never execute user-generated native instructions. |
| E02 | Only `ct_worker` and `runner` contain executable-memory publication machinery and may receive JIT entitlements. |
| E03 | Worker-native addresses, process handles, arena pointers and executable entry addresses never enter QueryDb, portable CAS or IPC payloads. |
| E04 | Every CT result has independently owned semantic output and a validated positive/negative read-set. |
| E05 | Repeated ordinary executions always use fresh, previously unexecuted operating-system processes. |
| E06 | Live state preservation is available exclusively through explicit hot reload. |
| E07 | Multi-function patches publish one complete generation through one atomic root switch. |
| E08 | Cancellation, external termination, quiescence, reclamation and slot reuse are distinct transitions. |
| E09 | AOT, interpreted and native CT evaluation have identical language semantics, fuel accounting, diagnostics and dependency observations. |
| E10 | Worker availability and performance policy never affect semantic identities. |
| E11 | The Stage-1 compiler closure remains restricted to the seven approved `kova_isa` L1 files. |
| E12 | Every release receipt binds to the tested source commit, bootstrap identity, toolchain identity and artifact contents. |

---

# 2. Existing implementation and required replacement

## 2.1 Source-verified baseline

| Surface | Existing evidence | Required change |
|---|---|---|
| Daemon request dispatch | `compiler/driver_daemon.kova:197–225,287–309` | Register typed execution services at the host root. |
| Daemon event loop | `compiler/driver_daemon.kova:374–415` | Integrate child readiness, cancellation, watchdogs and generation preparation. |
| Worker ownership | `compiler/driver_daemon_query.kova:59–96,126–150` | Remove QueryDb dependence on reusable worker arenas. |
| Workspace retirement | `compiler/driver_daemon_query.kova:152–176,1341–1369` | Retire snapshots and execution resources through leases. |
| CT orchestration | `compiler/comptime/execution.kova:26,47–69,79–193` | Replace optional callback routing with a production broker and owned outcomes. |
| Semantic CT cache | `compiler/comptime/result_cache.kova:25–75` | Extend identity and preserve complete outputs. |
| Negative dependencies | `compiler/comptime/read_set.kova:48–110,141–182` | Integrate authoritative broker observations into QueryDb. |
| Native ABI | `compiler/ct_jit/host_abi.kova:16–51,181–195,218–244` | Restrict address-bearing ABI structures to the child. |
| Existing protocol | `compiler/ct_jit/protocol.kova:8–16,27–48,76–103,137–156` | Replace CTJ1 and its fixed-size invocation representation with CTJ2. |
| Bootstrap stub | `compiler/ct_jit/bootstrap_stub.kova:15–37` | Remove it through dependency inversion. |
| Sandbox policy | `packages/kova_sandbox/policy.kova:97–112` | Require verified OS confinement for native CT. |
| Linux sandbox | `packages/kova_sandbox/platform.kova:172–181` | Install real seccomp-BPF and Landlock. |
| Sandbox capability probe | `packages/kova_sandbox/probe.kova:42–64,81–101` | Replace assumed capabilities with execution-tested capabilities. |
| ARM64 Direct lowering | `compiler/direct_aarch64/arm64_lower.kova:636–669` | Export immutable atom graphs immediately after lowering. |
| x64 Direct lowering | `compiler/direct_x86_64/x64_lower.kova:65–86,373–507` | Introduce equivalent typed-unit export. |
| Relocating linker | `packages/kova_isa/x/isa/linker.kova:50–69,106–123` | Keep Text/Rodata immutable and introduce separate writable-image ownership. |
| Executable memory | `packages/kova_isa/x/isa/exec_mem.kova:13–16,365–377,1014–1029` | Separate arena-wide and slab capacity limits. |
| Hotpatch dispatch | `compiler/direct_aarch64/arm64_hotpatch.kova:46–53,63–94` | Replace independently mutable function cells with generation tables. |
| Patch relocation | `compiler/direct_common/direct_hotpatch_reloc.kova:16–29,56–138` | Generalize checked relocation planning and perform final address resolution in the child. |
| Patch compatibility | `compiler/dev_hotpatch_diff.kova:335–413` | Preserve restart checks and add generation certificates. |
| ACK recovery | `compiler/host_hotpatch_uds.kova:187–224` | Retain idempotent replay semantics under the new KHP2 payload contract. |
| Runtime commit | `runtime/native/rt_hotpatch.c:1453–1468,1507–1527` | Replace sequential cell stores with one atomic publication. |
| Test host | `compiler/host_test_runner.kova:517–534` | Delete the synthetic `00` program probe. |
| Self-PGO | `cmake/KovaSelfPGO.cmake:19–42,72–105` | Replace single-input training with weighted workloads and qualification. |
| Bootstrap lock | `bootstrap.lock:2–26` | Replace `202612240824` across all four artifact targets. |
| Portable seed | `bootstrap/SEED_MANIFEST.txt:1–15` | Replace the `0.5.0` seed and associated compatibility assumptions. |

Two line-number clarifications matter for implementation. The CT sandbox preset begins at `policy.kova:97`, and the false confinement flag is at line 111. The actual `ImageSection` enum is at `linker.kova:50–53`.

## 2.2 Target process topology

```text
kova CLI
    │
    │ typed daemon request
    ▼
kova daemon / CompilerHost
    ├── RequestScope + Governor + MemManager
    ├── QueryDb v2 + ArtifactStore
    ├── native_workers
    │     └── finite compiler CPU jobs
    ├── ct_broker
    │     ├── ct_worker #0  [confined, warm, single invocation]
    │     └── ct_worker #1  [confined, warm, single invocation]
    ├── runner_broker
    │     ├── runner G41    [running]
    │     ├── runner G42    [clean, pre-warmed]
    │     └── runner H3     [explicit live reload]
    ├── isolated LLD worker
    └── isolated Z3 workers
```

The standalone CLI constructs the same host interfaces with request-local supervisors. The offline bootstrap host installs only the interpreter provider.

## 2.3 Physical module boundaries

Proposed layout:

```text
compiler/
  comptime/
    contract.kova
    capabilities.kova
    semantic_policy.kova
    fuel.kova
    evaluation_plan.kova
    execution.kova
    interpreter.kova
    read_set.kova
    result_cache.kova

  ct_jit/
    protocol.kova
    image_contract.kova
    broker.kova
    pool.kova
    dispatch.kova
    host_query.kova

  runner_broker/
    protocol.kova
    session.kova
    prewarm.kova
    eligibility.kova
    supervision.kova

  direct_common/
    atom_graph.kova
    atom_codec.kova
    relocation_plan.kova
    direct_hotpatch_reloc.kova
    direct_hotpatch_image.kova

tools/
  ct_worker/
    main.kova
    confinement.kova
    compiled_cache.kova
    host_abi.kova
    host_services.kova
    arena.kova
    execution.kova

  runner/
    main.kova
    runtime_binding.kova
    image_loader.kova
    writable_image.kova
    dispatch_table.kova
    live_patch.kova
    test_entry.kova

  gen_cbpir_schema/
    main.kova
    model.kova
    validate.kova
    render_kova.kova
    render_cpp.kova
    render_direct.kova
```

The compiler-side `direct_hotpatch_image.kova` produces validated, address-free image descriptions. Executable publication lives in `tools/runner/image_loader.kova`.

Keep `packages/kova_isa/x/isa/linker.kova` and `exec_mem.kova` outside Stage-1. The current boundary is explicit in `cmake/KovaIsaBootstrapSources.cmake:1–21`.

---

# 3. Subsystem A — Warm persistent sandboxed CT-JIT

## 3.1 Ownership model

A `CtWorkerPool` belongs to the compiler host. It owns supervisor records and IPC endpoints.

A `CtWorkerLease` belongs to one admitted evaluation. The lease authorizes a specific worker generation and invocation.

A `CtCompiledEntry` belongs exclusively to one child process.

A `CtOutcome` owns every result byte needed for subsequent semantic publication.

### Proposed Kova declarations

The following declarations define the required field layout at the language level. `Digest256`, `StableDefKey`, `InstanceKey`, `SnapshotLease`, `ChildProcess`, `WorkerChannel`, `FrozenBytes`, `LedgerGrant` and `Deadline` are shared SDD-01–03 contracts. `Digest256` has exactly 32 bytes.

```kova
pub type Digest256 = [32]u8

pub enum CtWorkerState {
    Absent,
    Starting,
    Confining,
    Ready,
    Reserved,
    Installing,
    Busy,
    Scrubbing,
    Draining,
    Dead,
    Retired,
}

pub enum CtTier {
    SemanticCache,
    ScalarInterpreter,
    Interpreter,
    NativeWorker,
    WorkspacePlugin,
}

@derive(Eq, Hash, Clone)
pub struct CtCompiledKey {
    pub definition: StableDefKey,
    pub body_digest: Digest256,
    pub instance: InstanceKey,
    pub closure_digest: Digest256,
    pub host_isa_digest: Digest256,
    pub target_semantics_digest: Digest256,
    pub compiler_build_digest: Digest256,
    pub host_abi_digest: Digest256,
    pub fuel_digest: Digest256,
    pub policy_digest: Digest256,
}

@unique
pub struct CtWorkerSlot {
    pub slot_id: u32,
    pub generation: u64,
    pub state: CtWorkerState,
    pub process: Option[ChildProcess],
    pub channel: Option[WorkerChannel],
    pub active_invocation: u64,
    pub workspace_digest: Digest256,
    pub policy_digest: Digest256,
    pub completed_calls: u64,
    pub cpu_used_us: u64,
    pub code_bytes: u64,
    pub last_used_ns: u64,
    pub grant: Option[LedgerGrant],
}

@unique
pub struct CtWorkerPool {
    pub slots: Vec[CtWorkerSlot],
    pub max_workers: u32,
    pub max_pending: u32,
    pub pending: Vec[CtPendingRequest],
    pub next_invocation: u64,
    pub next_generation: u64,
    pub closing: bool,
}

@unique
pub struct CtWorkerLease {
    pub pool_id: u64,
    pub slot_id: u32,
    pub generation: u64,
    pub invocation_id: u64,
    pub revision_id: u64,
    pub deadline: Deadline,
    pub snapshot: SnapshotLease,
    pub grant: LedgerGrant,
    pub dispatched: bool,
}

@unique
pub struct CtCompiledEntry {
    pub key: CtCompiledKey,
    pub image_digest: Digest256,
    pub image_id: u64,
    pub generation: u64,
    pub code: PublishedCodeLease,
    pub actual_bytes: u64,
    pub pin_count: u32,
    pub invocation_count: u64,
    pub last_used_tick: u64,
    pub retiring: bool,
}

@unique
pub struct CtEvalFrame {
    pub invocation_id: u64,
    pub revision_id: u64,
    pub kind: CtInvocationKind,
    pub target: CtTargetSemantics,
    pub granted_caps: u64,
    pub fuel_limit: u64,
    pub fuel_remaining: u64,
    pub depth_limit: u32,
    pub depth: u32,
    pub peak_depth: u32,
    pub arena: CtArena,
    pub handles: CtHandleTable,
    pub reads: CtReadSetRecorder,
    pub tokens: Vec[CtOwnedToken],
    pub diagnostics: Vec[CtOwnedDiagnostic],
    pub hygiene: Vec[CtHygieneScope],
    pub cancelled: bool,
}

@unique
pub struct CtOutcome {
    pub invocation_id: u64,
    pub revision_id: u64,
    pub status: CtTerminalStatus,
    pub tier: CtTier,
    pub value: FrozenBytes,
    pub tokens: FrozenBytes,
    pub hygiene: FrozenBytes,
    pub diagnostics: FrozenBytes,
    pub read_set: FrozenBytes,
    pub read_set_digest: Digest256,
    pub primary_span: CtSourceSpan,
    pub fuel_used: u64,
    pub peak_depth: u32,
    pub peak_scratch: u32,
}
```

`CtCompiledEntry` is declared in the worker-only package. Its `PublishedCodeLease` type must never appear in `compiler/comptime/`, `compiler/ct_jit/` or Stage-1 imports.

The canonical wire representation of stable definition and instance keys is their domain-separated 256-bit digest. Internal session IDs remain local.

### Required interfaces

```kova
pub fn ct_acquire(
    mut pool: CtWorkerPool,
    request: CtRequest,
    move snapshot: SnapshotLease,
    move grant: LedgerGrant,
) -> Result[CtWorkerLease, CtAcquireError]

pub fn ct_execute_native(
    mut pool: CtWorkerPool,
    mut lease: CtWorkerLease,
    request: CtRequest,
    image: CtImageDescriptor,
) -> Result[CtOutcome, CtBrokerError]

pub fn ct_release(
    mut pool: CtWorkerPool,
    move lease: CtWorkerLease,
    completion: CtCompletion,
) -> Result[void, CtBrokerError]

pub fn ct_cancel(
    mut pool: CtWorkerPool,
    invocation_id: u64,
) -> Result[void, CtBrokerError]
```

The broker receives replies into independently owned buffers. No returned view points into a worker arena, mutable decoder buffer or borrowed request scope.

## 3.2 Worker state machine

```text
Absent
  └─ spawn ──────────────► Starting
                             └─ initialize ─► Confining
                                               └─ verified HELLO ─► Ready

Ready
  └─ acquire ────────────► Reserved
                             ├─ cache miss ─► Installing
                             │                   └─ ACK ─► Busy
                             └─ cache hit ───────────────► Busy

Busy
  ├─ terminal outcome ──► Scrubbing ──► Ready
  ├─ cancel ────────────► Draining
  ├─ deadline ──────────► Draining
  └─ protocol failure ──► Draining

Draining
  ├─ terminal + scrub certificate ──► Ready
  └─ termination + reap ────────────► Dead

Ready ── recycle threshold ─► Draining ─► Dead
Dead ── admission permitted ─► Starting(new generation)
Dead ── shutdown ────────────► Retired
```

| Transition | Required guard |
|---|---|
| `Starting → Confining` | Trusted executable identity, sanitized environment and closed inherited handles |
| `Confining → Ready` | Applied confinement, successful child self-check and matching HELLO transcript |
| `Ready → Reserved` | Atomic governor reservation and exclusive slot acquisition |
| `Reserved → Installing` | Compiled key absent in this worker generation |
| `Reserved → Busy` | Matching installed image ID remains pinned |
| `Busy → Scrubbing` | Terminal response assembled and all guest execution stopped |
| `Scrubbing → Ready` | Guest scratch scrubbed, handles invalidated, no pending host query |
| `Draining → Dead` | Process reaped and pipes closed |
| `Dead → Starting` | New process identity and incremented generation |

A reserve failure releases admission immediately. A dispatch failure invalidates the worker generation and starts draining.

A lease's `Drop` requests cleanup. Only the supervisor can certify quiescence and return a worker slot to `Ready`.

## 3.3 Pool capacity and resource defaults

Proposed initial qualification settings:

| Resource | Default | Hard behavior |
|---|---:|---|
| Warm workers per workspace/policy identity | 1 | Additional worker requires governor grant |
| Global active CT workers | `min(2, max(1, cpu_count / 4))` | Never exceed configured process budget |
| Pending CT invocations | 64 | Reject or use permitted interpreter path |
| Concurrent invocations per worker | 1 | Protocol violation on interleaving |
| Scratch per invocation | 8 MiB | `ResourceLimit` |
| Installed native code per worker | 32 MiB | Evict unpinned entries or recycle |
| Maximum individual executable image | 16 MiB | Reject oversized image |
| CTJ2 frame | 4 MiB including header | Reject before allocation |
| Worker resident-memory ceiling | 512 MiB | Terminate and reap |
| Default invocation wall deadline | 2 seconds | Cancel and supervise |
| Maximum invocation wall deadline | 30 seconds | Hard termination |
| Idle worker TTL | 60 seconds | Recycle |
| Maximum calls per worker | 10,000 | Recycle after current invocation |

The 512 MiB worker ceiling is an emergency limit. The global governor charges actual and reserved resources separately under SDD-02.

At high memory pressure, retire speculative Runner children first, then idle CT workers, then evict unpinned immutable artifacts. Preserve resources required for draining and diagnostic emission.

---

# 4. CTJ2 binary IPC, dispatch and confinement

## 4.1 Transport and framing

CTJ2 uses three inherited unidirectional endpoints.

| Endpoint | Direction | POSIX FD |
|---|---|---:|
| Command | Broker → worker | 3 |
| Reply/event | Worker → broker | 4 |
| Cancellation | Broker → worker | 5 |

Windows uses the corresponding three explicitly inherited pipe handles.

FD 5 is nonblocking at the worker. Cancellation remains observable during guest execution and synchronous host-query waits.

All integers use little-endian encoding. There is no native struct memcpy, alignment padding, serialized object pointer, host function address or executable address.

The existing sandbox channel provides useful bounded-buffer primitives in `packages/kova_sandbox/channel.kova:49–93,133–192`. CTJ2 owns its framing and does not introduce an additional nested sandbox frame.

### 40-byte header

| Offset | Size | Field | Encoding |
|---:|---:|---|---|
| 0 | 4 | Magic | ASCII `CTJ2`, bytes `43 54 4A 32` |
| 4 | 2 | Major | `2` |
| 6 | 1 | Opcode | Table below |
| 7 | 1 | Flags | Bit 0 reply, bit 1 final, remaining bits zero |
| 8 | 4 | Payload length | `0..4,194,264` |
| 12 | 4 | Sequence | Monotonic per sender and endpoint |
| 16 | 8 | Session ID | Nonzero broker-created nonce |
| 24 | 8 | Worker generation | Nonzero |
| 32 | 8 | Invocation ID | Zero for connection-level operations |

The first sequence number on each endpoint is 1. Retire a channel before sequence wraparound.

### Opcode registry

| Hex | Operation | Direction |
|---:|---|---|
| `01` | HELLO | Broker request, worker reply |
| `02` | INSTALL_IMAGE | Broker request, worker reply |
| `03` | INVOKE_REQ | Broker → worker |
| `04` | HOST_QUERY_REQ | Worker → broker |
| `05` | HOST_QUERY_RESP | Broker → worker |
| `06` | INVOKE_RESP | Worker → broker |
| `07` | CANCEL | Broker → worker, cancellation endpoint |
| `08` | STATS | Broker request, worker reply |
| `09` | SHUTDOWN | Broker request, worker reply |
| `0A` | EVICT | Broker request, worker reply |
| `0B` | READY | Worker → broker, completed scrub certificate |

Unknown opcodes, reserved flags, invalid state/opcode combinations, duplicate sequences, inconsistent generations, truncated records and trailing bytes terminate the channel.

### Common encoding primitives

```text
D          = 32 bytes
B          = byte_length:u32 | bytes[byte_length]
UTF8       = B, validated UTF-8
V<T>       = element_count:u32 | T[element_count]
Option<T>  = present:u8 | T if present == 1
Span       = source_digest:D | byte_start:u32 | byte_length:u32
```

Every decoder must prove:

```text
offset <= total_length
field_length <= total_length - offset
count <= configured_count_limit
element_size == 0 or count <= remaining / element_size
final_offset == declared_payload_length
```

Use checked arithmetic and reject noncanonical encodings.

`D` is SHA-256 over explicitly domain-separated canonical bytes. All-zero digest is reserved for fields documented as absent.

## 4.2 HELLO

The broker starts HELLO only after spawning the trusted child. The child waits until confinement has been applied before returning success.

### Request, 160 bytes

| Offset | Type | Field |
|---:|---|---|
| 0 | `[16]u8` | Fresh channel nonce |
| 16 | D | Compiler build identity |
| 48 | D | Host ISA and ABI identity |
| 80 | D | Expected sandbox policy |
| 112 | D | CT host ABI and fuel schedule identity |
| 144 | `u32` | Maximum frame bytes |
| 148 | `u32` | Scratch bytes |
| 152 | `u32` | Code-cache bytes |
| 156 | `u32` | Required feature bits |

### Reply, 192 bytes

The reply contains the complete 160-byte request prefix, with negotiated limits no greater than requested, followed by:

| Offset | Type | Field |
|---:|---|---|
| 160 | `u32` | Terminal status |
| 164 | `u32` | Backend ID |
| 168 | `u64` | Effective confinement features |
| 176 | `u32` | OS page size |
| 180 | `u32` | Worker ABI version, `2` |
| 184 | `u64` | CPU usage in microseconds |

Backend IDs are 1 for macOS Seatbelt, 2 for Linux seccomp-BPF plus Landlock, and 3 for Windows restricted execution.

Feature bits:

```text
0  filesystem restrictions
1  network restrictions
2  process creation restrictions
3  inherited-handle sanitization
4  CPU ceiling
5  memory ceiling
6  executable write protection
7  cancellation endpoint
8  argument-filtered Linux execution-memory policy
9  workspace plugin policy
```

Bits 0–7 are compulsory. Linux additionally requires bit 8. T4 requires bit 9.

The channel nonce prevents cross-channel confusion. Sandbox acceptance also requires successful parent-side process inspection and build-qualified platform probes. A child claim alone does not establish confinement.

## 4.3 INSTALL_IMAGE

The broker lowers accepted CT code through SDD-05 into a position-independent, validated `CtImageDescriptor`.

The executable bytes contain no process-specific resolved addresses. Calls to CT services use the worker-owned ABI table.

### Request

| Offset | Type | Field |
|---:|---|---|
| 0 | D | Stable definition digest |
| 32 | D | Body digest |
| 64 | D | Instance digest |
| 96 | D | Transitive executable closure digest |
| 128 | D | Host ISA digest |
| 160 | D | Language target semantics digest |
| 192 | D | Compiler build digest |
| 224 | D | Host ABI digest |
| 256 | D | Fuel schedule digest |
| 288 | D | Policy digest |
| 320 | D | Complete canonical image digest |
| 352 | `u32` | Total image bytes |
| 356 | `u32` | Chunk offset |
| 360 | `u32` | Image encoding, `1 = AG2` |
| 364 | B | Chunk bytes |

The maximum chunk length is `4,193,896` bytes.

Chunks must arrive contiguously. The first chunk starts at zero. The last chunk sets `FINAL`. An installation consumes at most 16 MiB and expires after the remaining request deadline.

Validate the complete image before executable reservation.

### Reply, 56 bytes

| Offset | Type | Field |
|---:|---|---|
| 0 | `u32` | Status |
| 4 | `u32` | Accepted image bytes |
| 8 | `u64` | Worker-local image ID |
| 16 | `u64` | Installed executable bytes |
| 24 | D | Verified image digest |

Intermediate replies use image ID zero. Only a successful final reply returns a nonzero opaque image ID.

The worker validates the AG2 contract in §5.4, requires an exact CT entry signature, rejects writable globals, TLS, arbitrary externs, unrestricted relocation targets and unauthorized service references.

## 4.4 INVOKE_REQ

### Fixed prefix

| Offset | Type | Field |
|---:|---|---|
| 0 | `u64` | Installed image ID |
| 8 | `u64` | Semantic revision |
| 16 | `u32` | Invocation kind |
| 20 | `u32` | Fuel schedule version |
| 24 | `u64` | Granted capability mask |
| 32 | `u64` | Fuel limit |
| 40 | `u32` | Maximum depth |
| 44 | `u32` | Scratch limit |
| 48 | `u32` | Remaining wall deadline, milliseconds |
| 52 | `u32` | Maximum host queries |
| 56 | D | Compiled key digest |
| 88 | D | Invocation authority digest |
| 120 | D | Canonical arguments digest |
| 152 | Span | Call-site span |
| 192 | variable | Invocation records |

Invocation records have this precise order:

```text
target_triple:UTF8
pointer_bits:u16
endianness:u8
reserved:u8
target_layout_digest:D
arguments:V<Value>
input_scopes:V<HygieneScope>
input_tokens:V<Token>
root_authorities:V<Authority>
```

The invocation authority digest binds workspace identity, snapshot, plugin identity, declared input roots and effective capabilities.

`Authority` is:

```text
id:u32
kind:u16
reserved:u16
stable_key:D
permitted_queries:u64
```

The broker defines authority IDs. They expire when the invocation completes.

### Value representation

```text
tag:u8 | flags:u8 | reserved:u16 | payload:B
```

| Tag | Meaning | Payload |
|---:|---|---|
| 0 | Unit | Empty |
| 1 | Bool | One byte, 0 or 1 |
| 2 | Signed integer | `width:u16`, then exact-width two's-complement bytes |
| 3 | Unsigned integer | `width:u16`, then exact-width bytes |
| 4 | Floating point | `width:u16`, then canonical IEEE bits |
| 5 | Bytes | Raw bytes |
| 6 | Aggregate | `type_digest:D` followed by `V<Value>` |
| 7 | Authority reference | `authority_id:u32` |
| 8 | String | Validated UTF-8 |
| 9 | Enum | `type_digest:D`, `variant:u32`, `V<Value>` |

Allowed integer widths are 8, 16, 32, 64 and 128. Floating widths are 32 and 64. Canonicalize padding and language-defined NaN behavior.

An invocation result cannot export a tag-7 authority reference.

## 4.5 HOST_QUERY_REQ and HOST_QUERY_RESP

Existing capability assignments originate in `compiler/comptime/capabilities.kova:7–30`. Preserve query identifiers 1–7.

| ID | Query |
|---:|---|
| 1 | Type size |
| 2 | Type alignment |
| 3 | Trait implementation presence |
| 4 | Item existence |
| 5 | Attribute presence |
| 6 | Field list |
| 7 | Target feature |
| 8 | Type information |
| 9 | AST node |
| 10 | Source tokens |
| 11 | Target layout |
| 12 | Constant cell |

IDs 8–12 are new typed host operations. The first seven retain their existing semantic meanings.

### Request

```text
query_seq:u32
query_kind:u16
reserved:u16
authority_id:u32
projection:u16
reserved:u16
subject:D
qualifier:D
arguments:B
```

The fixed prefix has 80 bytes.

`projection` is a closed SDD-03 projection identifier. `subject` is either the granted root or an identity derived through previously authorized replies.

### Reply

```text
query_seq:u32
status:u32
present:u8
reserved:[3]u8
observed_digest:D
observation:ReadDep
result:Value
new_authorities:V<Authority>
```

The broker:

1. Verifies generation, invocation, query sequence and capability.
2. Resolves the subject inside the pinned snapshot.
3. Rejects inaccessible declarations and out-of-root requests.
4. Detects evaluation/query dependency cycles.
5. Computes the selected semantic projection.
6. Records the observation in its own authoritative recorder.
7. Returns a bounded result.

A missing item is represented by successful execution with `present=0` and a negative dependency. A permission denial returns `SandboxViolation`.

The worker may have one outstanding host query. The broker permits at most 4,096 host queries per invocation and 1 MiB of cumulative host-query result bytes.

### Read-set record, 104 bytes

```text
dependency_kind:u16
subkind:u16
subject:D
qualifier:D
present:u8
reserved:[3]u8
observed_digest:D
```

Dependency kinds:

```text
1 = layout
2 = constant
3 = target ABI
4 = attribute
5 = typed query
6 = type information
7 = AST node
8 = token sequence
9 = namespace
10 = implementation bucket
```

The canonical negative observation digest binds the lookup key and absence projection. An unrelated revision change has no effect on it.

## 4.6 INVOKE_RESP

### Fixed prefix, 104 bytes

| Offset | Type | Field |
|---:|---|---|
| 0 | `u32` | Terminal status |
| 4 | `u32` | Peak depth |
| 8 | `u64` | Fuel used |
| 16 | `u32` | Peak scratch bytes |
| 20 | `u32` | Trap code |
| 24 | Span | Primary span |
| 64 | D | Canonical read-set digest |
| 96 | `u64` | Semantic revision |

Variable records follow in this order:

```text
result:Value
hygiene:V<HygieneScope>
tokens:V<Token>
diagnostics:V<Diagnostic>
reads:V<ReadDep>
```

### Hygiene record

```text
scope_id:u32
parent_id:u32
flavor:u8
reserved:[3]u8
definition_site:Span
expansion_ordinal:u32
```

Flavors are:

```text
0 = input scope
1 = call site
2 = definition site
3 = fresh generated scope
```

Scope zero is the invocation root. Generated scopes must appear in parent-before-child order. The broker reconstructs persistent scope identities from the expansion identity, parent scope and ordinal.

A worker cannot assert a new input or definition-site identity without a corresponding granted scope.

### Token record

```text
kind:u16
flags:u16
scope_id:u32
origin:Span
spelling:UTF8
```

The token kind must belong to the compiler's registered token table. Reject invalid delimiter pairing, invalid scope IDs, malformed UTF-8 and unavailable source spans.

### Diagnostic record

```text
severity:u8
reserved:[3]u8
code:u32
primary:Span
message:UTF8
labels:V<Label>
notes:V<UTF8>
```

```text
Label = span:Span | text:UTF8
```

The compiler owns message rendering, source mapping and canonical diagnostic ordering.

### Limits

| Output | Maximum |
|---|---:|
| Aggregate nesting | 128 |
| Generated hygiene scopes | 4,096 |
| Generated tokens | 65,536 |
| Token spelling bytes | 1 MiB |
| Diagnostics | 256 |
| Labels per diagnostic | 32 |
| Message bytes per diagnostic | 8 KiB |
| Read-set records | 4,096 |
| Complete response | 4 MiB including header |

Oversized semantic output produces a bounded `ResourceLimit` response.

Retain the existing status assignments from `compiler/comptime/contract.kova:37–76`.

```text
0 Success
1 SemanticTrap
2 FuelExhausted
3 DepthExceeded
4 ResourceLimit
5 Cancelled
6 Unsupported
7 RuntimeUnavailable
8 EngineFault
9 SandboxViolation
```

The broker compares the worker's read-set against its independently captured host-query transcript. It also incorporates semantic input dependencies established before entering the child.

A mismatched, incomplete or conflicting transcript prevents publication and retires the worker.

## 4.7 Control operations

| Operation | Payload |
|---|---|
| CANCEL | `reason:u32, grace_ms:u32` |
| STATS request | Empty |
| STATS reply | `calls:u64, installs:u64, hits:u64, evictions:u64, cpu_us:u64, rss_bytes:u64, code_bytes:u64, scratch_peak:u64, handles:u32, state:u32` |
| SHUTDOWN request | `reason:u32, grace_ms:u32` |
| SHUTDOWN reply | `status:u32, reserved:u32, completed_calls:u64` |
| EVICT request | `image_id:u64` |
| EVICT reply | `status:u32, reserved:u32, reclaimed_bytes:u64` |
| READY | `completed_invocation:u64, arena_generation:u64, active_handles:u32, pending_queries:u32, cpu_us:u64, code_bytes:u64` |

`CANCEL` has no separate acknowledgement. The invocation's terminal outcome and subsequent READY certificate establish cooperative completion.

The default cancellation grace is 50 ms. The supervisor terminates and reaps an unresponsive child after that interval.

An invocation is reusable only when `active_handles == 0`, `pending_queries == 0` and the arena generation has advanced.

## 4.8 Semantic result cache versus native code cache

The current semantic memo key includes logic, arguments, target, invocation kind and schedule version at `compiler/comptime/result_cache.kova:42–55`.

Replace it with a canonical identity:

```text
SemanticKey = SHA256(
    "kova.ct.semantic.v2" ||
    compiler_semantics_version ||
    StableDefKey ||
    BodyDigest ||
    InstanceKey ||
    canonical_arguments ||
    target_semantics ||
    invocation_kind ||
    effective_capabilities ||
    authority_domain ||
    expansion_context ||
    fuel_schedule_digest
)
```

Semantic lookup:

```text
1. Compute SemanticKey.
2. Load immutable candidate outcomes.
3. Check applicable fuel/depth/output limits.
4. Revalidate all positive and negative dependencies.
5. Rebase revision-relative spans through the source snapshot.
6. Publish a new request-owned view.
```

Only successful deterministic outcomes enter the production semantic cache initially. This avoids incorrectly replaying a previous exhaustion location under a different budget.

Native code lookup:

```text
CompiledKey = SHA256(
    "kova.ct.native.v2" ||
    fixed-width CtCompiledKey fields
)
```

The native identity excludes invocation arguments unless they are specialization arguments represented by `InstanceKey`.

A broker indexes `(worker_generation, CompiledKey) → image_id`. A child stores `CompiledKey → CtCompiledEntry`.

No worker-local cache survives process termination.

## 4.9 Five-tier dispatch policy

The existing mode-policy distinction is defined in `compiler/comptime/semantic_policy.kova:9–19,75–141`. Keep the public `off`, `auto` and `require` modes.

Add an explicit precomputed `CtEvaluationPlan` containing:

```text
semantic_op_count
estimated_dynamic_ops
estimated_loop_iterations
maximum_static_call_depth
aggregate_bytes
has_recursion
has_host_queries
emits_tokens
native_supported
plugin_identity
```

### Tier selection

| Tier | Required predicate | Engine |
|---|---|---|
| T0 | Valid semantic cache hit and currently authorized operation | Semantic cache |
| T1 | Pure scalar, at most 64 operations, no loops, recursion, host queries or token emission | Inline interpreter |
| T2 | Ordinary CT evaluation below native break-even | Shared interpreter |
| T3 | Eligible heavy, repeated, loop-intensive, macro or derive computation exceeding break-even | Confined CT worker |
| T4 | Explicitly authorized dynamic workspace lint, query or macro plugin | Dedicated confined plugin worker |

Selection order:

```text
validate invocation and authority

if unauthorized
    fail SandboxViolation

if authorized semantic cache hit
    T0

if workspace plugin
    require approved T4 confinement
    T4

if native mode == off
    T1 or T2

if bootstrap, wasm, sanitizer or unsupported native target
    require → fail closed
    auto    → T1 or T2

if native mode == require
    T3

if scalar fast predicate
    T1

if native eligible and break-even satisfied
    T3

otherwise
    T2
```

`require` forces native execution on semantic misses. T4 never silently falls back into the daemon.

### Break-even calculation

Estimate costs in microseconds using rolling measurements partitioned by target, invocation class and size bucket.

```text
W = max(static_ops, estimated_dynamic_ops)

I = estimated interpreter execution time
N = native execution time, including host-query overhead
P = broker framing and transport cost
C = lowering, installation and publication cost
R = expected remaining invocations for this compiled key
```

Initial cold estimates:

```text
I = max(1, ceil(W / 32))
N = max(1, ceil(W / 512))
P = 12
C = 250 + ceil(image_bytes / 1024)
R = clamp(1 + calls_for_key_in_last_32_revisions, 1, 16)
```

Use these solely as initial calibration values.

For an installed entry, set `C = 0`.

Native dispatch is profitable when:

\[
R(I-N-P) \ge 1.25C
\quad\land\quad
I>N+P.
\]

Additional policy:

- Native candidate admission begins at 4,096 estimated operations, a repeated invocation, recursion, a dynamic loop, or executable macro/derive expansion.
- T1 targets a measured p95 of at most 10 µs.
- Cost measurements use an EWMA with weight `1/8`.
- Clamp estimate changes to a factor of two per update.
- Give measurements a 128-revision expiry.
- Never include measured execution time in semantic keys.

For cold expensive invocations, the first evaluation may run through T2 while compilation prepares a future immutable image asynchronously. The preparation task must own its snapshot and consume its own governor grant.

## 4.10 Unified semantic fuel schedule

There is an actual integration gap between the current schedule and HIR evaluation.

- `compiler/comptime/contract.kova:115–147` defines semantic costs.
- `compiler/kova_hir_check_const_eval.kova:75–95` uses a shared integer cell.
- The HIR evaluator charges at lines 479, 572, 758, 889 and 952.
- Depth checks are at lines 702 and 741.
- `compiler/kova_hir_check_const_eval.kova:1283–1289` initializes an independent one-million-step budget.
- `compiler/comptime/interpreter.kova:39–60` checks reported fuel/depth after handler execution.
- `compiler/ct_jit/host_services.kova:116–133` performs a different native poll check.

Replace these with a single `CtFuelSchedule.v2()`.

### Exact costs

| Semantic event | Cost |
|---|---:|
| Scalar arithmetic, comparison or conversion | 1 |
| Conditional branch or match decision | 1 |
| Function entry, including indirect CT call | 4 |
| Loop backedge, including `continue` | 1 |
| Scalar memory read | 1 |
| Scalar memory write | 2 |
| Host query | 8 |
| Emitted token | 2 |
| Aggregate read or copy | `ceil(bytes / 8)` |
| Aggregate write | `2 × ceil(bytes / 8)` |
| Zero initialization | `ceil(bytes / 8)` |
| Diagnostic emission | `8 + ceil(message_bytes / 32)` |

Defaults remain `1,000,000` fuel and recursion depth `128`.

### Accounting contract

```kova
pub fn ct_charge(
    mut meter: CtMeter,
    event: CtFuelEvent,
    units: u64,
    span: CtSourceSpan,
) -> Result[void, CtTerminalStatus]
```

Each semantic event:

1. Checks cancellation.
2. Checks depth before entering a new frame.
3. Computes the charge using checked arithmetic.
4. Compares the charge against the remaining budget.
5. Records the failing span and event ordinal on exhaustion.
6. Applies the charge before any observable operation.

The root frame has depth 1. A depth limit of 128 permits 128 simultaneously active frames.

Do not double-charge a scalar operation already covered by an aggregate operation.

Native lowering emits semantic fuel sites before optimization. Each site carries its source span and deterministic semantic event ordinal. Optimization may combine charges only if it preserves the exact first failing event.

A fused straight-line region may use a fast aggregate charge with a slow replay of its event-prefix costs when insufficient fuel remains.

All loops, recursion, host queries and guest allocations remain cancellation safe points. No straight-line region may contain more than 256 semantic events without a cancellation poll.

### Required parity suite

For each fixture, execute interpreted and native variants at:

```text
fuel = 0(default), 1, exact_cost-1, exact_cost, exact_cost+1
depth = 1, 2, 127, 128
target pointer width = 32, 64 where supported
```

Compare status, failing event ordinal, span, fuel used, maximum depth, value, token sequence, hygiene, diagnostics and canonical read-set.

The language target's pointer width and layout govern semantics even when the host executes different-width instructions.

---

## 4.11 OS confinement hardening

### Mandatory policy

Replace the CT worker preset in `packages/kova_sandbox/policy.kova:97–112`.

```kova
pub fn ct_jit_worker() -> SandboxPolicy {
    return SandboxPolicy {
        memory_limit_mib: 512,
        wall_timeout_ms: 30000,
        cpu_limit_ms: 10000,
        max_fds: 6,
        max_frame_bytes: 4194304,
        deny_fs_read: true,
        deny_fs_write: true,
        deny_network: true,
        deny_exec: true,
        allow_jit_wx: true,
        clean_env: true,
        close_extra_fds: true,
        require_os_confinement: true,
    }
}
```

Rename `allow_jit_wx` to `allow_jit_w_xor_x` during the breaking update to express its permitted behavior accurately.

Replace the current capability fallback at `packages/kova_sandbox/probe.kova:81–101` with a strict backend-specific selection function.

`LinuxPrctlRlimit` is ineligible for T3 and T4.

### Common startup sequence

```text
1. Verify child executable identity and owner.
2. Construct an explicit child environment.
3. Create private IPC endpoints.
4. Spawn with an inherited-handle allowlist.
5. Load trusted runtime components.
6. Initialize the bounded allocator and guest stack.
7. Reserve executable memory and IPC buffers.
8. Establish resource ceilings.
9. Apply OS confinement.
10. Run harmless positive and negative self-checks.
11. Complete HELLO.
12. Admit untrusted compilation or execution.
```

Common requirements:

- Empty environment except fixed locale and required platform startup fields.
- No inherited credentials, proxy settings, workspace descriptors or daemon listener.
- No inherited directory handles.
- No dynamic plugin-library loading.
- Working directory is an empty broker-controlled directory.
- POSIX standard descriptors refer to `/dev/null` or explicitly bounded diagnostic pipes.
- Disable core dumps and crash reports containing guest data.
- Use a dedicated bounded allocation domain following confinement.
- Enforce a maximum 8 MiB guest stack with guard pages.
- Preallocate all objects needed by restricted syscall paths.
- Scrub invocation bytes following success, error, cancellation and rejected input.

The existing `CtArena` already validates allocated ranges and exposes scrubbed reset at `compiler/ct_jit/arena.kova:25–46,69–78`. Preserve these semantics. Its generation-checked handle implementation is at lines 86–129.

### 4.11.1 macOS ARM64

The existing profile helper is at `packages/kova_sandbox/platform.kova:45–65`. The self-confinement call is at lines 155–170.

Use an in-process Seatbelt profile after trusted initialization.

Initial qualification profile:

```scheme
(version 1)
(deny default)
(allow dynamic-code-generation)
```

All application files, network access, executable launching, child creation, task inspection and unrestricted Mach services remain denied.

The worker must exercise IPC and JIT publication under the installed profile. Any OS-specific additional permission requires a documented, narrowly scoped policy change and a negative regression test.

Do not use the wrapped-child profile at `platform.kova:67–89` for CT workers. Its filesystem access is too broad for this contract.

Executable memory:

- One `MAP_JIT` region per process.
- Partition the region into logical slabs.
- Use `pthread_jit_write_protect_np` on the designated publication thread.
- Execute publication exclusively under the arena's write guard.
- Restore execution protection on every exit.
- Invalidate instruction caches before publication.
- Never grant `allow-unsigned-executable-memory` or `disable-library-validation`.

These constraints follow Apple's [JIT guidance for Apple silicon](https://developer.apple.com/documentation/apple-silicon/porting-just-in-time-compilers-to-apple-silicon).

The proposed child entitlement file contains only:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
    <key>com.apple.security.cs.allow-jit</key>
    <true/>
</dict>
</plist>
```

Sign the child executables once during build/package production.

```bash
codesign --force --options runtime \
  --entitlements cmake/signing/jit-child.plist \
  --sign "$KOVA_CODESIGN_IDENTITY" "$BUILD/ct_worker"

codesign --force --options runtime \
  --entitlements cmake/signing/jit-child.plist \
  --sign "$KOVA_CODESIGN_IDENTITY" "$BUILD/runner"
```

Local development may use the ad-hoc signing identity `-`. Release signing uses the release identity.

Audit all shipped executables, including `kova`, `kova-obsd` and helper processes. Exactly `ct_worker` and `runner` may contain the JIT entitlement.

### 4.11.2 Linux x86-64 and ARM64

The existing `platform.kova:172–181` applies resource limits and `PR_SET_NO_NEW_PRIVS` only. The positive seccomp claim in `probe.kova:42–52` must be replaced.

Implement an actual Linux backend consisting of:

```text
PR_SET_NO_NEW_PRIVS
Landlock ruleset
seccomp-BPF filter
rlimits
parent-side watchdog
```

Use native architecture constants from the platform headers. Generate and audit separate x86-64 and AArch64 filter programs.

The kernel documentation establishes the distinction between syscall filtering and filesystem policy in [seccomp-BPF](https://docs.kernel.org/userspace-api/seccomp_filter.html) and [Landlock](https://docs.kernel.org/userspace-api/landlock.html).

#### Linux restrictions

Before confinement:

- Resolve and initialize the runtime.
- Preallocate the guest stack, bounded allocator and two logical CT code slabs.
- Reserve all executable publication ranges.
- Close unrelated descriptors.
- Deny core dumping.
- Apply `no_new_privs`.
- Query Landlock ABI support and create an empty allowlist ruleset covering supported filesystem rights.
- Restrict the current thread with `landlock_restrict_self`.
- Install the architecture-checked seccomp filter.

For the strict CT backend, require Landlock ABI 3 or higher. Handle all filesystem rights through the detected ABI, including execute, read, write, directory traversal-related creation/removal, refer and truncate. Add supported network restrictions where available.

Native CT remains unavailable if the required restrictions cannot be installed.

#### Post-confinement syscall allowlist

| Syscall | Permitted arguments |
|---|---|
| `read` | FD 3 or 5, transfer size at most 4 MiB |
| `write` | FD 4, transfer size at most 4 MiB |
| `clock_gettime` | `CLOCK_MONOTONIC` or `CLOCK_PROCESS_CPUTIME_ID` |
| `mprotect` | Exact authorized executable page address, one OS page, `PROT_READ | PROT_EXEC` |
| `rt_sigreturn` | Signal trampoline return |
| `exit` | Process termination |
| `exit_group` | Process termination |

All other syscall numbers cause `SECCOMP_RET_KILL_PROCESS`.

Validate the architecture before dispatching syscall numbers. Reject x32 ABI calls on x86-64.

The worker uses a single OS thread for the restricted execution loop. The CT-specific executable arena follows a monotonic publication strategy:

```text
unpublished private RW page
    → checked copy and relocation
    → RX seal
    → execute
    → retire
    → process recycling
```

Generate the `mprotect` predicate from the pre-reserved address interval, using checked high/low address comparisons and page alignment. The filter admits only a one-page RX transition within that interval. Reject requests that extend past the final authorized page.

The existing generic `ExecSlab.reserve()` calls `platform_prepare_write()` at `exec_mem.kova:1237–1253`. The CT-specific monotonic allocator must skip reopening published pages and avoid post-confinement `mmap`, `munmap`, `brk` and allocator growth.

This intentionally makes physical exhaustion trigger proactive process replacement. Logical cache eviction can still remove unused entries before retirement.

The worker's exit path uses a minimal process-termination routine after sending its final reply. The kernel reclaims outstanding mappings.

On Linux ARM64, preserve instruction-cache synchronization as implemented at `exec_mem.kova:924–953`.

#### Resource limits

| Limit | Value |
|---|---:|
| `RLIMIT_CPU` soft | 9 seconds |
| `RLIMIT_CPU` hard | 10 seconds |
| `RLIMIT_AS` | Validated startup virtual footprint plus bounded allocation allowance, with a 512 MiB guest/private allocation ceiling |
| `RLIMIT_NOFILE` | 6 |
| `RLIMIT_CORE` | 0 |
| `RLIMIT_FSIZE` | 0 |

The parent separately enforces the 512 MiB RSS ceiling. Verify that the configured virtual memory ceiling accommodates pre-mapped trusted runtime regions on each target.

CPU limits are cumulative process budgets, as described by [`getrlimit(2)`](https://man7.org/linux/man-pages/man2/getrlimit.2.html).

### 4.11.3 Windows x64 MSVC

The existing Windows implementation returns `Unsupported` at `packages/kova_sandbox/platform.kova:149–153,183–187`. Implement process creation and confinement in the parent-owned Windows PAL.

Required creation sequence:

1. Build a restricted primary token using `CreateRestrictedToken`.
2. Disable privileged groups and remove unnecessary privileges.
3. Apply low-integrity restrictions.
4. Create a dedicated capability-empty AppContainer or LPAC identity.
5. Create a Job Object with `KILL_ON_JOB_CLOSE`, active process limit 1 and a 512 MiB process memory ceiling.
6. Set per-process CPU time limit to 10 seconds.
7. Disallow breakaway.
8. Create the child suspended with an explicit `PROC_THREAD_ATTRIBUTE_HANDLE_LIST`.
9. Assign the process to the Job Object.
10. Verify token, container, job membership and mitigation configuration.
11. Resume the child.
12. Require HELLO and confinement self-check success.

The three IPC handles receive access only through explicit inheritance or narrowly scoped security descriptors. Do not expose a general filesystem broker or a network capability.

A Job Object supplies lifecycle and resource control. The restricted token, AppContainer, ACLs and capability policy establish access isolation. Microsoft documents these facilities in [Job Objects](https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects), [CreateRestrictedToken](https://learn.microsoft.com/en-us/windows/win32/api/securitybaseapi/nf-securitybaseapi-createrestrictedtoken) and [AppContainer isolation](https://learn.microsoft.com/en-us/windows/win32/secauthz/appcontainer-isolation).

The platform must prove that project files, sensitive user files, writable persistence locations and network operations are inaccessible under the actual token/container combination. Deny native CT when these assertions fail.

Use `VirtualAlloc` for private writable staging, `VirtualProtect(PAGE_EXECUTE_READ)` for publication and `FlushInstructionCache` before execution. The current W^X implementation begins at `exec_mem.kova:956–984`.

Never create a general dynamic-code prohibition policy on these two JIT children that would prevent their qualified executable-memory transitions.

### 4.11.4 Proactive recycling

Use both measured CPU consumption and the remaining execution allowance.

```text
cpu_hard_us       = 10,000,000
cpu_soft_us       =  9,000,000
recycle_at_us     =  7,500,000
cleanup_reserve   =    500,000
next_grant_us     = min(request_cpu_grant, 1,500,000)
```

Before dispatch:

```text
if cpu_used_us >= recycle_at_us
    recycle

if cpu_used_us + next_grant_us + cleanup_reserve >= cpu_soft_us
    recycle

if installed_pages_free < required_install_pages
    recycle

if requested_policy != worker_policy
    recycle
```

Maintain a parent-side monotonic deadline independent of worker heartbeat reporting.

The existing watchdog helper at `packages/kova_sandbox/watchdog.kova:18–65` provides a starting point. Extend it with process identity, CPU sampling, reaping and Job Object supervision.

## 4.12 T4 workspace policy

Dynamic workspace plugins require an explicit manifest entry.

```toml
[[compiler.plugins]]
name = "workspace_lints"
kind = "lint"
entry = "tools/lints/main.kova"
digest = "sha256:<64-hex>"
allow = ["type_info", "ast", "attributes", "diagnostics"]
fuel = 1000000
memory_mib = 8
```

The proposed schema allows `lint`, `query`, `macro` and `derive`.

The checked-in manifest alone cannot grant trust. A local or CI trust record binds:

```text
canonical workspace identity
plugin source closure digest
plugin kind
requested capability mask
compiler ABI
sandbox policy digest
```

A changed plugin digest invalidates the trust record.

### Capability matrix

Use the existing bit assignments in `compiler/comptime/capabilities.kova:7–18`.

| Plugin class | Allowed capabilities | Forbidden results |
|---|---|---|
| Const/comptime | Allocation, polling, target layout, trap | AST access, arbitrary query, tokens |
| Check | Const base plus typed reads and diagnostic emission | Token generation |
| Macro/derive | Check base plus hygienic token emission | Direct HIR mutation and raw object production |
| Workspace lint | Explicitly granted semantic reads and diagnostics | Tokens, mutation, proof authority |
| Workspace query | Explicitly granted typed query subset and structured values | Unbounded graph access |
| Workspace macro | Declared macro inputs and hygienic output | Filesystem, arbitrary externs, raw code injection |

Effective capabilities are:

```text
kind_allowlist
AND manifest_requested
AND local_trust_grant
AND host_policy
AND snapshot_authority
```

T4 workers are partitioned by workspace, plugin digest and effective policy. They cannot share native code or execution storage with ordinary T3 workers.

Plugins produce declarative outputs only. Compiler verification and semantic checking remain authoritative.

---

# 5. Subsystem B — Isolated pre-warmed Direct Native Runner

## 5.1 Fundamental execution rule

Every ordinary `kova run` and `kova test` obtains a clean process.

Reusable state consists of immutable code graphs, object metadata, runtime identities, link plans and validated artifact bytes.

The broker maintains an unexecuted successor child asynchronously.

```text
Request N
    │
    ├── claim clean Runner generation G
    ├── start preparing clean generation G+1
    ├── deliver final changed CGUs to G
    ├── initialize user state in G
    ├── execute G exactly once
    └── reap G

Request N+1
    └── claim previously unexecuted G+1
```

The running child owns user globals, TLS, tasks, runtime allocators, file descriptors, signal handlers and any user-created threads.

Process termination gives ordinary execution its clean-generation guarantee.

A spare generation may be reused for multiple preparations only while it has never crossed its execution commit point.

## 5.2 Proposed Kova types

```kova
pub enum RunnerMode {
    CleanRun,
    CleanTest,
    LiveReload,
}

pub enum RunnerState {
    Absent,
    Starting,
    RuntimeReady,
    Preparing,
    CleanReady,
    Reserved,
    StartingUser,
    Running,
    Patching,
    Draining,
    Exited,
    Reaped,
    Retired,
}

pub enum PatchState {
    Created,
    Validating,
    Prepared,
    Staged,
    Committing,
    Committed,
    Aborted,
    Recovering,
    Indeterminate,
}

@unique
pub struct RunnerSession {
    pub session_id: u64,
    pub workspace: Digest256,
    pub target: Digest256,
    pub runtime_digest: Digest256,
    pub mode: RunnerMode,
    pub active: Option[RunnerGeneration],
    pub spare: Option[RunnerGeneration],
    pub next_generation: u64,
    pub next_transaction: u64,
    pub last_ack_epoch: u64,
    pub closing: bool,
}

@unique
pub struct RunnerGeneration {
    pub generation_id: u64,
    pub process: ChildProcess,
    pub channel: WorkerChannel,
    pub state: RunnerState,
    pub runtime: RuntimeBinding,
    pub plan_digest: Digest256,
    pub graph_leases: Vec[ArtifactLease],
    pub started_user_code: bool,
    pub initialized_user_state: bool,
    pub publication_epoch: u64,
    pub grant: LedgerGrant,
}

@derive(Eq, Hash, Clone)
pub struct RuntimeBinding {
    pub runtime_digest: Digest256,
    pub runtime_abi: Digest256,
    pub target_digest: Digest256,
    pub exported_symbol_digest: Digest256,
    pub allocator_mode: u32,
    pub crt_mode: u32,
    pub observation_mode: u32,
    pub runtime_features: u64,
}

@unique
pub struct LoadedCgu {
    pub cgu_key: Digest256,
    pub graph_digest: Digest256,
    pub code_digest: Digest256,
    pub abi_digest: Digest256,
    pub epoch: u64,
    pub code: Vec[PublishedCodeLease],
    pub writable: WritableImage,
    pub unwind: UnwindRegistration,
    pub debug: PcMetadataLease,
    pub active_users: u32,
    pub retiring: bool,
}

@derive(Eq, Hash, Clone)
pub struct FunctionSlot {
    pub slot_id: u32,
    pub definition: StableDefKey,
    pub instance: InstanceKey,
    pub abi_digest: Digest256,
    pub stub_id: u32,
    pub flags: u32,
}

@unique
pub struct PatchTransaction {
    pub transaction_id: u64,
    pub session_id: u64,
    pub generation_id: u64,
    pub expected_epoch: u64,
    pub next_epoch: u64,
    pub request_digest: Digest256,
    pub base_plan: Digest256,
    pub next_plan: Digest256,
    pub updates: Vec[SlotUpdate],
    pub graphs: Vec[ArtifactLease],
    pub state: PatchState,
    pub deadline: Deadline,
}

@unique
pub struct RunContext {
    pub request_id: u64,
    pub revision_id: u64,
    pub generation_id: u64,
    pub mode: RunnerMode,
    pub entry: StableDefKey,
    pub args: Vec[String],
    pub env: Vec[RunEnvEntry],
    pub cwd: String,
    pub stdio: StdioBinding,
    pub selected_tests: Vec[StableDefKey],
    pub seed: u64,
    pub deadline: Deadline,
    pub cancellation: CancellationHandle,
}
```

`LoadedCgu` is a child-only type. A broker retains `LoadedCguReceipt` containing digests and byte counts.

`RuntimeBinding` never stores a runtime export address. The child resolves its own allowlisted runtime symbols.

## 5.3 Clean Runner state machine

```text
Absent
  → Starting
  → RuntimeReady
  → Preparing
  → CleanReady
  → Reserved
  → StartingUser
  → Running
  → Draining
  → Exited
  → Reaped
  → Retired
```

Additional transitions:

| Current | Condition | Next |
|---|---|---|
| `Preparing` | Newer compatible graph arrives | `Preparing` |
| `CleanReady` | Compatible edit arrives before reservation | `Preparing` |
| `Reserved` | Request cancelled before execution commit | `Draining` |
| `Running` | Explicit live-reload request | `Patching` |
| `Patching` | Transaction committed or safely aborted | `Running` |
| Any active state | Runtime mismatch, IPC corruption, process death | `Draining` |

`StartingUser` is irreversible.

The broker sends `EXEC_COMMIT` once. The child sets `started_user_code = true` before invoking constructors, user initialization or test setup.

No state transition exists from `StartingUser`, `Running`, `Patching` or `Draining` back to `CleanReady`.

### Runtime preparation boundary

Allowed in a clean pre-warmed child:

- Load the trusted `libkova_rt` implementation.
- Reserve executable memory.
- Validate graph bytes and symbolic imports.
- Relocate immutable code.
- Prepare runtime binding descriptors.
- Install unwind and PC metadata.
- Allocate zeroed private writable-image storage.
- Construct dispatch tables.

Forbidden before execution commit:

- User constructors or initialization functions.
- User TLS initialization.
- Guest-created OS threads.
- A user scheduler domain.
- User `main` or test entry execution.
- Opening workspace-selected files.
- Applying request-specific environment changes.

Add runtime entry points:

```text
kova_rt_runner_prepare_v2
kova_rt_runner_start_v2
kova_rt_runner_run_entry_v2
kova_rt_runner_run_test_v2
kova_rt_runner_shutdown_v2
```

Separate the minimal trusted loader bootstrap from application runtime startup. This split is mandatory where linking `libkova_rt` would otherwise eagerly initialize application state.

The Runner process follows normal user execution permissions. It is isolated from the compiler process and receives no privileged compiler resources. Its filesystem and environment semantics follow the invoked command. CT confinement policy does not apply to ordinary user programs.

## 5.4 `ObjUnit → AtomGraph → ExecImage`

### Existing integration point

The ARM64 path already exposes a usable typed boundary:

```text
compiler/direct_aarch64/arm64_lower.kova:636–643
    ObjUnit.create()
    lower_unit(...)
    serialize_arm64_object(...)

compiler/direct_aarch64/arm64_lower.kova:656–663
    arm64_lower_to_unit(...)
```

Use `arm64_lower_to_unit()` and add a corresponding `x64_lower_to_unit()`.

`ObjUnit` contains Text, Rodata, Data, symbols, three relocation groups, unwind operations and debug metadata at `compiler/direct_common/direct_obj.kova:180–198`.

Produce a frozen graph before destroying the typed object.

### Required graph declarations

```kova
pub enum AtomSection {
    Text,
    Rodata,
    Data,
    Bss,
    FunctionSlot,
    ImportCell,
}

pub enum AtomBinding {
    Local,
    Global,
    RuntimeImport,
    CguImport,
    DispatchStub,
}

pub struct Atom {
    pub id: u32,
    pub section: AtomSection,
    pub alignment: u32,
    pub flags: u32,
    pub data_offset: u64,
    pub file_size: u64,
    pub memory_size: u64,
    pub content_digest: Digest256,
}

pub struct AtomSymbol {
    pub id: u32,
    pub stable_key: Digest256,
    pub binding: AtomBinding,
    pub atom_id: u32,
    pub offset: u64,
    pub size: u64,
    pub abi_digest: Digest256,
}

pub struct AtomRelocation {
    pub atom_id: u32,
    pub offset: u64,
    pub kind: u16,
    pub width: u8,
    pub flags: u8,
    pub target_symbol: u32,
    pub addend: i64,
    pub pair_id: u32,
}

pub struct AtomGraph {
    pub format_version: u32,
    pub target: Digest256,
    pub runtime_abi: Digest256,
    pub cgu_key: Digest256,
    pub atoms: Vec[Atom],
    pub symbols: Vec[AtomSymbol],
    pub relocations: Vec[AtomRelocation],
    pub payload: FrozenBytes,
    pub pc_metadata: FrozenBytes,
    pub unwind_metadata: FrozenBytes,
    pub graph_digest: Digest256,
}
```

All references use graph-local indexes or stable digests.

### AG2 wire contract

Use the following canonical graph format for Runner, CT native images and disk linker input.

#### Header, 160 bytes

| Offset | Type | Field |
|---:|---|---|
| 0 | `[4]u8` | ASCII `KAG2` |
| 4 | `u16` | Version 2 |
| 6 | `u16` | Header bytes, 160 |
| 8 | `u32` | Target ID |
| 12 | `u32` | Flags |
| 16 | D | Target description digest |
| 48 | D | Runtime or CT ABI digest |
| 80 | D | CGU key |
| 112 | D | Graph digest |
| 144 | `u32` | Atom count |
| 148 | `u32` | Symbol count |
| 152 | `u32` | Relocation count |
| 156 | `u32` | Entry symbol ID, `0xffffffff` when absent |

Graph digest is SHA-256 over the entire canonical graph with header bytes 112–143 zeroed.

Remaining sections appear in this order:

```text
Atom[atom_count]
Symbol[symbol_count]
Reloc[reloc_count]
payload:B
pc_metadata:B
unwind_metadata:B
```

#### Atom record, 64 bytes

```text
id:u32
section:u8
alignment_log2:u8
flags:u16
data_offset:u64
file_size:u64
memory_size:u64
content_digest:D
```

#### Symbol record, 96 bytes

```text
id:u32
binding:u8
flags:u8
reserved:u16
atom_id:u32
reserved:u32
offset:u64
size:u64
stable_key:D
abi_digest:D
```

#### Relocation record, 32 bytes

```text
atom_id:u32
target_symbol:u32
offset:u64
addend:i64
kind:u16
width:u8
flags:u8
pair_id:u32
```

Target IDs:

```text
1 macOS ARM64
2 Linux ARM64
3 Linux x86-64
4 Windows x86-64
```

These correspond to `compiler/direct_common/direct_types.kova:53–79`.

Rules:

- Sort atoms by section and stable owner identity.
- Sort symbols by stable key.
- Sort relocations by source atom, offset and kind.
- Normalize implicit object-format addends into the explicit `addend`.
- Clear address-bearing fixup fields before hashing.
- Reject overlapping fixup fields.
- Resolve undefined symbols only through the declared import manifest.
- Require exact ABI fingerprints.
- Reject absolute-address graph targets.
- Validate PC metadata and unwind ranges against the owning text atom.

COFF, ELF and Mach-O serializers consume the same normalized graph contract.

## 5.5 Writable-image adapter

The current L3 implementation supports only:

```kova
pub enum ImageSection {
    Text,
    Rodata,
}
```

See `packages/kova_isa/x/isa/linker.kova:50–53,106–123`.

Preserve this public abstraction.

Introduce:

```kova
@unique
pub struct WritableImage {
    pub data: PrivateMapping,
    pub slot_roots: PrivateMapping,
    pub imports: PrivateMapping,
    pub data_bytes: u64,
    pub slot_count: u32,
    pub generation: u64,
}

@unique
pub struct PreparedExecImage {
    pub immutable: ExecImage,
    pub writable: WritableImage,
    pub imports: Vec[SymbolicImport],
    pub recipes: Vec[WritableRelocation],
    pub publication: ImagePublicationPlan,
}
```

### Memory protections

| Region | Preparation | Published |
|---|---|---|
| Text | Private non-executing staging | RX |
| Literal constants | Private staging | Read-only, or immutable L3 combined image |
| User mutable globals | RW private mapping | RW |
| BSS | Zero-filled private mapping | RW |
| Runtime import cells | RW | R after binding |
| Dispatch-table generation | RW | R after publication |
| Active generation root | RW | RW, atomic access only |

`WritableImage` mappings must never be executable.

Add process-local symbol-resolution capability kinds `WritableData` and `DispatchRoot` to the L3 internal allowlist contract. Keep `ExecImage.ImageSection` unchanged.

The existing `AllowedImport` stores an address at `linker.kova:125–132`. Construction of that record is restricted to the child loader.

### Two-phase L3 publication

The current `RelocLinker.link_and_publish()` validates imports, reserves memory, relocates and publishes in one operation at `linker.kova:1024–1172`.

Introduce explicit reservation and publication APIs:

```kova
pub fn reserve_image(
    mut slab: ExecSlab,
    image: ExecImage,
    policy: LinkPolicy,
) -> Result[ReservedImage, LinkError]

pub fn relocate_reserved(
    mut image: ReservedImage,
    imports: SymbolAllowlist,
) -> Result[void, LinkError]

pub fn publish_reserved_image(
    mut slab: ExecSlab,
    move image: ReservedImage,
) -> Result[PublishedCodeLease, LinkError]
```

Required sequence:

```text
1. Validate all graphs.
2. Reserve all executable runs.
3. Allocate separate writable regions.
4. Compute final process-local symbol locations.
5. Construct the allowlist.
6. Apply checked text and rodata fixups.
7. Apply writable data relocations.
8. Publish executable runs.
9. Register unwind/PC metadata.
10. Freeze import and generation tables.
11. Publish the execution generation.
```

If a step before publication fails, unwind reservations and mappings in reverse order.

No untrusted code can observe a partially prepared generation.

### Arena capacity change

`exec_mem.kova:14` defines `MAX_SLAB_CAPACITY = 16 MiB`. `ExecArena.new()` also checks that constant at lines 1014–1029.

Introduce separate limits:

```text
MAX_SLAB_CAPACITY         = 16 MiB
MAX_EXEC_ARENA_CAPACITY   = 256 MiB
CT_EXEC_ARENA_CAPACITY    = 32 MiB
RUNNER_INITIAL_EXEC_BYTES = 64 MiB
RUNNER_MAX_EXEC_BYTES     = 256 MiB
```

Keep per-slab limits unchanged.

On macOS, create one appropriately sized mapping at process startup and suballocate slabs from it. Guard all bitmap and page-count arithmetic against overflow. Charge committed pages to the governor.

## 5.6 Relocation specification

The object relocation superset is defined at `compiler/direct_common/direct_obj.kova:48–84`.

Use the L1 fixup functions in `packages/kova_isa/x/isa/fixup.kova:160–220,270–280`.

| AG2 ID | Object kind | Required handling |
|---:|---|---|
| 1 | `Arm64Branch26` | Checked B/BL displacement, island if out of range |
| 2 | `Arm64Jump26` | Checked B displacement, island if out of range |
| 3 | `Arm64Page21` | ADRP page displacement |
| 4 | `Arm64PageOff12` | Opcode-aware scaled page offset |
| 5 | `Arm64Prel32` | Signed 32-bit PC-relative result |
| 6 | `Arm64AdrGotPage` | Address of child-local import cell |
| 7 | `Arm64Ld64GotLo12Nc` | Checked paired import-cell load |
| 8 | `X64Pc32` | Normalize ELF field-relative addend |
| 9 | `X64Plt32` | Resolve through validated stub |
| 10 | `X64Rel32` | Signed displacement from end of field |
| 11 | `X64GotPcRel` | Child-local GOT cell |
| 12 | `X64GotPcRelX` | Preserve validated GOT form |
| 13 | `X64RexGotPcRelX` | Preserve validated REX instruction form |
| 14 | `Abs64` | Symbolic target plus checked signed addend |
| 15 | `X64Addr32Nb` | Require supported image-relative semantics, otherwise disk |

Every relocation validates the opcode, width, source bounds, target kind, alignment, addend and representability.

### ARM64 branch islands

The current implementation reserves worst-case branch expansion at `direct_hotpatch_reloc.kova:20–29` and emits a 16-byte island at lines 89–99.

Use:

```text
LDR X16, #8
BR  X16
.quad resolved_target
```

In the child, the final target address is stored in the island literal as part of private relocation.

Placement rules:

- Partition large text into regions of at most 64 MiB.
- Reserve an aligned island pool per region.
- Deduplicate islands by final symbolic target and addend.
- Require four-byte branch alignment.
- Direct branch displacement range is `[-134217728, 134217724]`.
- Verify displacement to the selected island after final placement.
- ADRP uses architectural 4 KiB pages regardless of the OS page size.
- Validate the scaled low 12-bit address using the actual load/store opcode.
- Convert compatible out-of-range address materialization into a local literal or import-cell sequence.
- Reject unsupported instruction-pair transformations.

The existing external ADRP/ADD rewriting at `arm64_hotpatch.kova:96–119` supplies a useful validation pattern.

For x86-64, reserve near stubs whenever the final PC-relative displacement exceeds signed 32-bit range. Fall back to disk when the required instruction expansion cannot preserve ABI or unwind metadata.

## 5.7 Runner IPC

Runner requests use `KRJ2`, with the same 40-byte framing rules as CTJ2, a maximum 4 MiB frame and independent sequence spaces.

All graph chunks use bounded streaming.

| Opcode | Message | Payload |
|---:|---|---|
| `01` | HELLO | `nonce[16], build:D, runtime:D, target:D, features:u64` |
| `02` | PREPARE | `plan:D, runtime:D, mode:u32, V<GraphRef>` |
| `03` | NEED_GRAPH | `V<D>` |
| `04` | GRAPH_CHUNK | `digest:D, total:u64, offset:u64, bytes:B` |
| `05` | PREPARED | `status:u32, plan:D, rx_bytes:u64, rw_bytes:u64` |
| `06` | EXEC_COMMIT | `request:u64, mode:u32, entry:D, context:B` |
| `07` | STARTED | `request:u64, generation:u64, entry_ns:u64` |
| `08` | OUTPUT | `stream:u8, reserved[3], bytes:B` |
| `09` | TEST_EVENT | `test:D, event:u16, flags:u16, duration_ns:u64, detail:B` |
| `0A` | EXIT | `code:i32, signal:u32, duration_ns:u64, summary:B` |
| `0B` | CANCEL | `reason:u32, grace_ms:u32` |
| `0C` | SHUTDOWN | `grace_ms:u32` |
| `0D` | STATS | `epoch:u64, rx_bytes:u64, rw_bytes:u64, state:u32` |

```text
GraphRef = cgu_key:D | graph_digest:D | bytes:u64 | flags:u32

Context =
    cwd:UTF8
    args:V<UTF8>
    env:V<EnvPair>
    test_ids:V<D>
    seed:u64
    timeout_ms:u32
    io_mode:u32

EnvPair = name:UTF8 | value:UTF8
```

The broker transports standard I/O using dedicated pipes or separately duplicated OS handles. Numeric process-local handle values never appear in graph records.

Limit context arguments and environment to a combined 1 MiB. Reject embedded NUL characters.

The Runner broker verifies exit status against the actual process termination result. A missing EXIT message following a crash is reported as a crashed execution.

## 5.8 Clean-generation prewarming

### Generation identity

```text
RunnerPlanKey = SHA256(
    compiler_build ||
    workspace ||
    target ||
    runtime_binding ||
    immutable_program_manifest ||
    direct_backend_options ||
    link_contract_version
)
```

Arguments, environment and working directory are execution-context inputs. They are applied at commit time.

The program manifest includes all reachable application roots, tests, dispatch stubs, runtime imports, global layouts, data initializers, vtables, coroutine metadata and ABI fingerprints.

### Algorithm

```text
on successful graph publication:
    if one compatible CleanReady spare exists:
        update only changed graph inputs
    else:
        schedule fresh Runner creation

on execution request:
    reserve clean spare atomically
    verify generation and runtime binding
    compare final graph manifest
    prepare any missing graphs
    schedule successor generation
    send EXEC_COMMIT once
    forward output
    await exit
    reap process
```

A previous request's application state is never copied.

Maintain one spare per admitted active workspace and cap speculative spares globally at two.

A spare that cannot be reconciled safely with the final input graph is retired.

Prewarm cancellation coalesces obsolete future revisions. Only the newest unstarted revision is prepared.

### Fast-path mechanism gates

For an eligible, warm Direct execution:

```text
object_file_writes             == 0
lld_invocations                == 0
llvm_target_machines_created   == 0
per_edit_codesign_invocations  == 0
reused_executed_processes      == 0
```

Trace events:

```text
runner.request_received
runner.graph_ready
runner.spare_claimed
runner.final_relocation_done
runner.exec_commit
runner.user_entry
runner.exit
runner.reaped
```

A `runner.user_entry` record must originate at the actual application or test entry boundary.

## 5.9 Real `kova test` execution

The current `host_test_batch_probe()` creates repeated `"00"` programs at `compiler/host_test_runner.kova:517–534`. The corresponding legacy interpreter is described at `compiler/opt/persistent_test_host.kova:1–27`.

Delete the bytecode host, its protocol and all synthetic load probes.

Produce a real test execution manifest from typed compiler facts:

```text
TestManifest =
    package_identity:D
    test_binary_plan:D
    tests:V<TestEntry>

TestEntry =
    stable_test_key:D
    entry_symbol:D
    fixture_digest:D
    source_span:Span
    flags:u32
    timeout_ms:u32
```

Each entry points to a compiled Direct test thunk using the normal test runtime ABI.

The test supervisor must support:

- Actual test selection and execution.
- Setup, teardown and failure reporting.
- stdout/stderr capture.
- Panic, signal, timeout and abnormal process exit.
- Existing test attributes and filter semantics.
- Deterministic result ordering.
- RTS skip decisions backed by validated dependency evidence.
- Cancellation through the common governor.

A clean process covers one normal test execution unit. When independent test isolation is required, allocate a new Runner per case or package according to the test contract.

Power users can request isolated test cases without redoing graph generation.

A mandatory fixture mutates a global, TLS and heap state, creates a thread and writes a recognizable result. A second execution must observe the original state in a different process.

## 5.10 Explicit live hot reload

### Eligibility

Enable live reload only through `kova run --hot-reload` or the corresponding explicit development session.

The existing CLI checks at `compiler/driver_cli.kova:904–910` restrict hot reload to eligible Debug Direct builds.

### Stable dispatch structure

The current ARM64 implementation emits dispatch blocks of 4,096 entries at `arm64_hotpatch.kova:63–85`.

Preserve stable slot numbering and change the publication model.

```text
ActiveDispatchRoot
    │
    ▼
DispatchGeneration
    ├── epoch
    ├── program_manifest_digest
    ├── slot_block[0]
    │     ├── slot 0 → implementation A
    │     ├── slot 1 → implementation B
    │     └── ...
    ├── slot_block[1]
    ├── loaded CGU leases
    └── metadata leases
```

All externally visible calls, function values and vtable references bind to persistent dispatch stubs.

Each stub obtains its generation table from the current execution region's pinned generation. The first dispatch into a region acquire-loads `ActiveDispatchRoot` and pins it. Nested dispatches use the same generation.

A generation publication performs exactly one release-store of the new root.

### Generation consistency

The existing runtime processes a batch using sequential atomic stores at `runtime/native/rt_hotpatch.c:1515–1525`. This permits readers to encounter intermediate combinations of cells.

Replace that loop with:

```text
old = acquire_load(active_root)

validate expected_epoch
build immutable next_generation
bind every replacement and retained slot
publish all code and metadata
freeze next_generation tables
release_store(active_root, next_generation)
record committed transaction
retire old when all execution-region pins have drained
```

The pin acquisition protocol must close the acquire-versus-retire race through an epoch guard, hazard record or equivalent verified mechanism.

Execution-region boundaries:

- Entering from application startup.
- Entering from a registered callback or scheduler dispatch.
- Resuming a coroutine.
- Leaving or explicitly advancing a reload-safe region.

Long-running registered loops may advance generations at compiler-emitted safe points. A thread holding incompatible frames must complete or force a supervised restart.

No raw executable pointer into a retired implementation may remain in an untracked closure, task, vtable or callback.

## 5.11 KHP2 transactional wire protocol and ACK recovery

Retain the KHP2 envelope defined at `compiler/opt/hotpatch_uds_protocol.kova:386–426`.

Use a breaking payload revision.

### Request header

```text
magic:u32       = 0x3250484b
opcode:u16
revision:u16    = 3
payload_len:u32
```

### Reply header

```text
status:u32
payload_len:u32
active_epoch:u64
```

Revision zero and legacy address-bearing payloads are rejected.

### Operations

| Op | Name | Payload |
|---:|---|---|
| 7 | HELLO | `cookie:[16]u8, session:u64, generation:u64, manifest:D` |
| 10 | BEGIN | `tx:u64, expected_epoch:u64, next_plan:D, batch_digest:D, graph_count:u32, update_count:u32` |
| 11 | PUT_GRAPH | `tx:u64, graph_digest:D, total:u64, offset:u64, chunk:B` |
| 12 | PREPARE | `tx:u64, updates:V<SlotUpdate>` |
| 9 | COMMIT_BATCH | `tx:u64, expected_epoch:u64, next_plan:D, batch_digest:D` |
| 13 | STATUS | `tx:u64, batch_digest:D` |
| 14 | ABORT | `tx:u64, batch_digest:D` |

```text
SlotUpdate =
    slot_id:u32
    flags:u32
    graph_digest:D
    entry_symbol:D
    abi_digest:D
```

`SlotUpdate` is 104 bytes.

The child computes every address. Remove the existing symbol-address RPC and slab-base exchange from `compiler/host_hotpatch_uds.kova:149–210`.

### Transaction state

```text
Created
  → Validating
  → Prepared
  → Staged
  → Committing
  → Committed

Created/Validating/Prepared/Staged
  → Aborted

Committing
  → Recovering
  → Committed | Aborted | Indeterminate
```

The child retains a bounded transaction journal containing:

```text
session_id
generation_id
transaction_id
request_digest
expected_epoch
committed_epoch
next_plan_digest
terminal_state
```

Retain the most recent 1,024 terminal transactions per live session, subject to a 16 MiB metadata ceiling. Retain unacknowledged transactions until the broker confirms receipt or retires the session.

The current replay logic at `host_hotpatch_uds.kova:212–224` already recognizes lost ACKs. The target protocol formalizes that behavior.

### ACK-loss algorithm

```text
COMMIT_BATCH sent
    ├─ valid ACK
    │     update broker epoch
    │
    └─ transport failure
          reconnect
          reauthenticate session and generation
          STATUS(tx, identical_digest)
              ├─ COMMITTED → recover original ACK
              ├─ STAGED    → retransmit identical COMMIT_BATCH
              ├─ ABORTED   → report failure
              └─ UNKNOWN   → mark Indeterminate
```

Duplicate `(session, generation, tx)` plus identical digest returns the original commit result.

The same transaction ID with a different digest is rejected.

An indeterminate transaction cannot be retried against a new process generation.

No fallible operation may remain between the atomic generation switch and installation of its in-memory journal completion record. Reserve the journal entry before publication.

## 5.12 Compatibility and fallback decision table

The current compatibility checks at `compiler/dev_hotpatch_diff.kova:335–355` establish the baseline.

| Condition | Explicit live reload | Ordinary run/test |
|---|---|---|
| Identical manifest | No-op | Claim fresh clean generation |
| Private function body change, compatible ABI | Atomic patch | Update clean generation |
| Multiple mutually dependent changes | One atomic generation | Prepare complete new graph |
| New private helper in a closed dirty group | Include helper closure | Prepare new graph |
| Public ABI change | Cold Runner restart | Fresh clean Runner |
| Type/field layout change | Cold Runner restart | Fresh clean Runner |
| Global initializer or data layout change | Cold Runner restart | Fresh clean Runner |
| Vtable or trait dispatch layout change | Cold Runner restart | Fresh clean Runner |
| Removed linked public symbol | Cold Runner restart | Fresh clean Runner |
| Changed active coroutine frame | Cold Runner restart | Fresh clean Runner |
| Unsupported suspension migration | Cold Runner restart | Fresh clean Runner |
| Untracked external callback | Cold Runner restart if cold image supports it | Evaluate cold eligibility |
| Runtime identity change | New Runner with matching runtime | New Runner |
| Insufficient live patch budget | Cold Runner restart | Fresh generation or disk |
| Unsupported archive or dynamic C FFI | Disk-linked executable | Disk-linked executable |
| Unsupported native TLS relocation | Disk-linked executable | Disk-linked executable |
| Debugger-required native image | Disk-linked executable | Disk-linked executable |
| Sanitizer requested | LLVM disk-linked executable | LLVM disk-linked executable |
| Release or optimized build | LLVM disk-linked executable | LLVM disk-linked executable |
| Unsupported architecture or object relocation | Disk-linked executable | Disk-linked executable |
| Child JIT permission unavailable | Disk-linked executable | Disk-linked executable |
| Corrupt graph or ABI mismatch | Invalidate artifact and rebuild | Invalidate artifact and rebuild |
| Crash after user entry | Report crash | Report crash |
| Lost EXEC_COMMIT acknowledgement | Resolve child status | Resolve child status |
| Execution outcome remains unknown | Terminate session and report uncertainty | Report uncertainty without automatic rerun |

There is one cold restart attempt per explicit reload transaction before disk fallback.

Automatic fallback is permitted only while the broker can prove that user code has not executed. This prevents duplicating arbitrary side effects.

## 5.13 Shared disk linking architecture

SDD-05 §5.4 consumes the same `AtomGraph`, symbol manifest and checked relocation plan.

Implement three destinations:

```text
AtomGraph
    ├── Runner image loader
    ├── Live reload generation loader
    └── Incremental disk linker
```

Support disk incremental linking in the following qualification order:

1. Mach-O ARM64.
2. ELF64 x86-64 and ARM64.
3. COFF/PE x64.

For unsupported disk edits, route to the persistent isolated LLD worker.

The Runner fast path has no LLD dependency, no `.o` serialization and no incremental disk codesigning requirement.

---

# 6. Self-hosted KPGO + ThinLTO

## 6.1 Existing foundations and important integration hazards

The current implementation already provides substantial machinery.

| Component | Existing anchor |
|---|---|
| Self-host training and use targets | `cmake/KovaSelfPGO.cmake:5–108` |
| Runtime train/use planner | `cmake/KovaCompilerTargets.cmake:569–617,681–719` |
| Weighted merge | `compiler/pgo/kpgo_merge.kova:44–49,157–184,253–277` |
| KPGO v2 identities | `compiler/pgo/kpgo_codec_v2.kova:9–50` |
| Structural match and mass | `compiler/pgo/kpgo_match.kova:19–55,123–192` |
| Coverage reporting | `compiler/pgo/kpgo_inspect.kova:118–150` |
| Application/runtime catalog binding | `compiler/kova_query_build.kova:5583–5645` |
| Training profile implementation | `compiler/backend/llvm/bridge/pir_lower.cpp:155–183` |
| Runtime finalization | `runtime/obs/kpgo.c:285–319` |
| ThinLTO enablement | `compiler/backend/llvm/bridge/llvm_bridge.cpp:1145–1156` |
| ThinLTO prelink pipeline | `compiler/backend/llvm/bridge/llvm_bridge.cpp:828–863` |
| Platform-native layout arguments | `compiler/opt/compiler_pgo_layout.kova:109–117,174–182` |

Four implementation hazards must be resolved.

1. `KovaSelfPGO.cmake:36–41,80–83` currently supplies one synthetic workload.
2. The training binary currently receives a fixed `--pgo-profile` output. `pir_lower.cpp:167–181` reads `KOVA_PGO_OUT` only when the profile path was left unspecified.
3. `compiler/host_pgo_cli.kova:304–317` contains a report-only path that removes `--pgo-use`. A successful match report can therefore be disconnected from the actual optimized binary.
4. `kpgo_match.kova:187–191` applies its strict minimum to function coverage. This does not enforce the requested hot-mass threshold.

Fix these at their sources.

## 6.2 Configuration contract

Extend `cmake/KovaSelfPGO.cmake`.

```cmake
option(KOVA_SELF_PGO
    "Enable self-hosted KPGO qualification" OFF)

option(KOVA_SELF_THINLTO
    "Enable ThinLTO qualification variants" ON)

set(KOVA_SELF_PGO_CORPUS
    "${CMAKE_SOURCE_DIR}/benchmarks/compiler_self_pgo/train.json"
    CACHE FILEPATH "Training corpus")

set(KOVA_SELF_PGO_HOLDOUT
    "${CMAKE_SOURCE_DIR}/benchmarks/compiler_self_pgo/holdout.json"
    CACHE FILEPATH "Independent qualification corpus")

set(KOVA_SELF_PGO_ROUNDS 15
    CACHE STRING "Measured qualification rounds")

set(KOVA_SELF_PGO_WARMUPS 3
    CACHE STRING "Discarded warm-up rounds")

set(KOVA_SELF_PGO_MIN_HOT_MASS 90
    CACHE STRING "Required matched entry mass percentage")
```

Use the existing deferred project-include mechanism at `KovaSelfPGO.cmake:1–5,108`.

Configuration command after implementing these options:

```bash
cmake -S . -B /tmp/bld-053-pgo -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DKEEL_BOOTSTRAP_FROM_SEED=OFF \
  -DKOVA_BOOTSTRAP=/tmp/bld-053-int/kova \
  -DKOVA_AUTO_BOOTSTRAP_CACHE=OFF \
  -DCMAKE_PROJECT_kova_INCLUDE="$PWD/cmake/KovaSelfPGO.cmake" \
  -DKOVA_SELF_PGO=ON \
  -DKOVA_SELF_THINLTO=ON
```

Keep runtime train/use sub-build directories isolated. Filter the parent project include out of recursive runtime configurations to avoid recursive self-PGO target creation.

### Build environment

For self-hosted compiler production:

```text
KOVA_DEBUG_STATIC_RT=1
KOVA_DAEMON=0
KOVA_CGU_JOBS=2
KOVA_NO_CACHE=1
KOVA_THINLTO=0 or 1
```

The explicit uncached setting satisfies the existing ThinLTO guard at `llvm_bridge.cpp:1151–1155`.

Set `KOVA_THINLTO` on the compiler process that emits the compiler's LLVM shards. A CMake cache variable alone does not activate this code.

Self-PGO qualification is a native build operation. Cross-compilation cannot certify a host's training behavior.

## 6.3 Target graph

Preserve useful current target names and replace their workload behavior.

```text
kova
 ├── kova_pgo_baseline_a
 ├── kova_pgo_baseline_b
 └── kova_pgo_runtime_train
        └── kova_pgo_train
              └── kova_pgo_collect
                    ├── kova_pgo_collect_stage1
                    ├── kova_pgo_collect_b10_cold
                    ├── kova_pgo_collect_b10_edits
                    ├── kova_pgo_collect_daemon
                    ├── kova_pgo_collect_direct
                    └── kova_pgo_collect_generics
                            │
                            ▼
                     kova_pgo_merge
                            │
                     kova_pgo_match
                            │
                     kova_pgo_runtime_use
                       ├── kova_pgo_opt_c
                       └── kova_pgo_opt_d
                              │
                       kova_pgo_verify
                              │
                       kova_pgo_qualify
                              │
                       kova_pgo_promote
```

`kova_pgo_collect` depends on all six collection targets.

`kova_pgo_verify` depends on A, B, C, D and the profile verification receipt.

Keep `kova_pgo_opt` as the build target for variant D itself. This represents the final production configuration.

### Output directories

```text
self-pgo/
  metadata/
    source.json
    toolchain.json
    corpus.json
  runtime-train/
  runtime-use/
  trainer/
    kova
  raw/<workload>/<run-id>/
    compiler.kpgo
    receipt.json
  merged/
    compiler.kpgo
    coverage.json
    provenance.json
  variants/
    A/kova
    B/kova
    C/kova
    D/kova
  qualification/
    measurements.jsonl
    summary.json
    bootstrap/
    decision.json
```

Use `CMAKE_EXECUTABLE_SUFFIX` on Windows.

Every generated receipt is a declared CMake `OUTPUT` or `BYPRODUCTS` dependency. A mere target-name dependency cannot validate an existing stale profile.

## 6.4 Exact compiler build variants

| Variant | Compiler options | Environment | Runtime |
|---|---|---|---|
| A | `--release -O3 --self-link` | `KOVA_THINLTO=0` | Ordinary |
| B | A options | `KOVA_THINLTO=1` | Ordinary |
| C | A options plus `--pgo-use=... --pgo-layout=required` | `KOVA_THINLTO=0` | KPGO use |
| D | C options | `KOVA_THINLTO=1` | KPGO use |

The existing CLI accepts `-O3` and resolves Release defaults at `compiler/driver_cli.kova:854–858,904`.

All four must have identical:

- Source commit and working-tree contents.
- CPU target and architecture features.
- Runtime ABI and application-visible runtime functionality.
- Observable compiler options.
- Allocator, CRT and linking configuration.
- Embedded version and reproducibility configuration.
- Safety checks and verification policy.

Use a common ordinary compiler as the producer for all variants.

### Variant construction

Representative CMake helper:

```cmake
function(kova_self_variant id thin profile runtime_env)
    set(output
        "${root}/variants/${id}/kova${CMAKE_EXECUTABLE_SUFFIX}")

    set(args build compiler/kova_s1.kova
        --release -O3 --self-link)

    if(NOT "${profile}" STREQUAL "")
        list(APPEND args
            "--pgo-use=${profile}"
            "--pgo-layout=required")
    endif()

    add_custom_command(
        OUTPUT "${output}"
        COMMAND "${CMAKE_COMMAND}" -E make_directory
            "${root}/variants/${id}"
        COMMAND ${env}
            "KOVA_THINLTO=${thin}"
            "${runtime_env}"
            "${base}" ${args} -o "${output}"
        DEPENDS "${base}" ${_keel_stage1_sources}
            ${profile}
        WORKING_DIRECTORY "${_kova_query_root}"
        JOB_POOL keel_stage1_compile
        VERBATIM)

    add_custom_target(kova_self_${id} DEPENDS "${output}")
endfunction()
```

Use an explicit variant receipt recording the emitted shard count, ThinLTO summary count, matched KPGO site count and actual linker-order digest.

B and D require nonzero ThinLTO shard counts. C and D require nonzero applied profile evidence.

### Trainer construction

```bash
KOVA_THINLTO=0 \
KOVA_NO_CACHE=1 \
KOVA_DAEMON=0 \
"$BASE" build compiler/kova_s1.kova \
  --release -O3 --self-link \
  --obs=train \
  -o "$ROOT/trainer/kova"
```

The actual CMake command also supplies the isolated training runtime via `KOVA_RT_LIB`.

Omit the fixed `--pgo-profile` argument. Assign a fresh `KOVA_PGO_OUT` path per trainer process.

## 6.5 Representative weighted training corpus

Add:

```text
benchmarks/compiler_self_pgo/train.json
benchmarks/compiler_self_pgo/holdout.json
benchmarks/compiler_self_pgo/generate.py
benchmarks/compiler_self_pgo/run.py
benchmarks/compiler_self_pgo/qualify.py
```

### Training manifest

```json
{
  "schema": 1,
  "seed": 5301001,
  "workloads": [
    {"id": "stage1", "weight": 25},
    {"id": "b10_cold", "weight": 20},
    {"id": "b10_edits", "weight": 20},
    {"id": "daemon", "weight": 15},
    {"id": "direct", "weight": 10},
    {"id": "generics_verify", "weight": 10}
  ]
}
```

### Workload definition

| Lane | Weight | Exact workload |
|---|---:|---|
| Stage-1 | 25% | One uncached Stage-1 self-link, one regular compiler check and one CBPIR emission |
| B10 cold | 20% | Fresh 20-, 100- and 500-package workspaces with empty application artifact stores |
| B10 edits | 20% | Prime each workspace, then run 20 leaf-body edits, 5 root-interface edits, 5 no-ops and 5 alternate-worktree restores |
| Daemon | 15% | One foreground training daemon, 200 checks, 50 builds, 20 cancellation/supersede pairs and a controlled shutdown |
| Direct run/test | 10% | 20 real Direct runs, 20 real Direct test batches and 10 edit-to-entry cycles |
| Generics/verify | 10% | 20 generic instantiation fixtures, 10 derive/macro expansions, 10 ownership/effect fixtures and 10 proof-generation workloads |

Use the existing B10 graph generator and mutation helpers at `benchmarks/b10_monorepo_incremental/generators.py:39–48,460–480,508–535`.

Retain the existing B10 harness as an independent integration oracle. Its CLI supports `--kova`, `--packages`, `--rounds` and `--out-dir` at `benchmarks/b10_monorepo_incremental/run.py:45–49`.

### Profile weighting

A large compiler self-build can dominate an unnormalized merge. Normalize by measured compiler entry mass within each lane.

For each lane \(i\):

\[
M_i = \sum_{\text{instrumented entry sites}} count
\]

\[
m_i = \frac{w_i}{M_i}
\]

Choose the largest safe common multiplier \(K\) such that:

```text
1 <= round(K × m_i) <= 1,000,000
```

and every weighted counter remains representable.

The current merger supports positive integer weights through 1,000,000 at `compiler/pgo/kpgo_merge.kova:253–276` and detects weighted overflow at lines 44–49.

Accept integer-weighted merging when resulting lane mass percentages are within 0.10 percentage points of their manifest weights.

If that is impossible, implement a deterministic rational normalization pass before merging. Use checked wide intermediates, preserve zero counters and distribute rounding remainders by stable site identity. Validate the consistency of entry, edge, indirect-call and loss counters after scaling.

The existing merge CLI supports:

```bash
"$BASE" pgo merge \
  --input "$STAGE1" --weight "$W_STAGE1" \
  --input "$COLD" --weight "$W_COLD" \
  --input "$EDITS" --weight "$W_EDITS" \
  --input "$DAEMON" --weight "$W_DAEMON" \
  --input "$DIRECT" --weight "$W_DIRECT" \
  --input "$GENERIC" --weight "$W_GENERIC" \
  --out "$ROOT/merged/compiler.kpgo"
```

See `compiler/host_pgo_cli.kova:41–42,121–174`.

Reject duplicate run identities, overlapping aggregates, incompatible target catalogs, counter overflow, missing lanes and partial profiles.

## 6.6 Controlled daemon profile-flush lane

Daemon training is the only workload permitted to use a persistent training compiler process.

Current daemon subcommands and socket controls are documented at `compiler/driver_daemon.kova:46–68`.

### Harness sequence

```text
1. Create isolated cache and socket directories.
2. Allocate unique profile path.
3. Start the trainer in foreground daemon mode.
4. Wait for a matching build-identity status response.
5. Execute the scripted request sequence from an uninstrumented client.
6. Verify that requests were serviced by the expected daemon.
7. Stop admission.
8. Cancel outstanding speculative tasks.
9. Join compiler workers.
10. Drain CT workers, Runner children and external operations.
11. Close KPGO worker registration.
12. Call kpgo_finish exactly once.
13. Confirm complete durable export.
14. Exit daemon.
15. Wait for actual process termination.
16. Validate profile and receipt.
```

Example launch:

```bash
KOVA_PGO_OUT="$LANE/daemon.kpgo" \
KOVA_CGU_JOBS=2 \
"$TRAINER" daemon serve \
  --socket "$LANE/compiler.sock" \
  --idle-secs 0
```

The orchestrator owns this foreground process.

Client calls use the ordinary compiler:

```bash
KOVA_DAEMON=1 \
KOVA_DAEMON_STRICT=1 \
KOVA_DAEMON_SOCK="$LANE/compiler.sock" \
"$BASE" check "$WORKSPACE/src/main.kova"
```

Training-daemon clients must verify protocol and compiler identity compatibility. Add a dedicated development-only, identity-checked training control mode if the normal binary-digest matching policy prevents an ordinary client from driving the trainer.

The current `kpgo_finish()` at `runtime/obs/kpgo.c:290–313` distinguishes quiescence and partial publication. Its return value alone cannot certify a complete run. Extend the API to report:

```text
COMPLETE
PARTIAL_WORKERS_ACTIVE
CHECKPOINT_FAILED
EXPORT_FAILED
SYNC_FAILED
ALREADY_FINISHED
```

Only `COMPLETE` passes.

Every instrumented subprocess receives its own output path or has instrumentation output explicitly disabled. Profiles from Runner applications, CT workers and unrelated compiler clients are excluded from compiler training.

## 6.7 Matching and profile provenance

Store per-target provenance:

```json
{
  "schema": 2,
  "source_sha": "<full commit>",
  "compiler_build": "<digest>",
  "target": "<triple>",
  "runtime_abi": "<digest>",
  "toolchain": "<digest>",
  "corpus": "<digest>",
  "profile": "<digest>",
  "catalog": "<digest>",
  "complete": true,
  "hot_mass_matched": 0,
  "hot_mass_total": 0
}
```

The optimized compiler build must emit its coverage report from the same matched plan actually consumed by code generation at `compiler/kova_query_build.kova:5612–5644`.

Remove the report-only argument stripping at `compiler/host_pgo_cli.kova:304–317`.

Compute hot mass using instrumented entry evidence, following `kpgo_match.kova:151–167`.

```text
hot_mass_match =
    matched instrumented entry count sum
    / total instrumented entry count sum
```

Require:

```text
hot_mass_total > 0
100 × hot_mass_matched >= 90 × hot_mass_total
matched_functions > 0
matched_edges > 0
lost_entry_mass == 0
profile_partial == false
```

Perform comparisons with exact counters before converting to percentages.

The current runtime training planner explicitly describes partial root-entry coverage at `cmake/KovaCompilerTargets.cmake:575–581,615–616`. Report this coverage separately. Compiler hot-mass qualification cannot silently relabel partial runtime coverage as complete runtime coverage.

## 6.8 Independent holdout suite

Use a distinct deterministic seed, `5301999`.

| Holdout | Work |
|---|---|
| H1 | Self-host compiler build with a separate cache root, CGU count and build layout |
| H2 | B10 35-package cold build |
| H3 | B10 200-package edit sequence |
| H4 | B10 500-package alternate edit topology |
| H5 | Daemon query-only session over a separate workspace |
| H6 | Daemon mixed edit, cancellation and rehydration |
| H7 | Real Direct run and test programs absent from training |
| H8 | Independent generics, macros and proof corpus |

The fixture-content digest sets must be disjoint, except for the unavoidable compiler source shared by self-host workloads. The self-host holdout uses a different invocation recipe and cache state.

Holdout data may never be used for training, profile recovery or workload-weight tuning during the qualification run.

## 6.9 A/B/C/D measurement harness

### Execution

```bash
cmake --build /tmp/bld-053-pgo \
  --parallel 2 \
  --target kova_pgo_qualify
```

Underlying proposed harness:

```bash
python3 -B benchmarks/compiler_self_pgo/qualify.py \
  --root /tmp/bld-053-pgo/self-pgo \
  --manifest benchmarks/compiler_self_pgo/holdout.json \
  --variants A,B,C,D \
  --warmups 3 \
  --rounds 15 \
  --seed 5301999 \
  --require-pmu \
  --require-bootstrap
```

Qualification rules:

- Three discarded warmups for each steady-state workload.
- Fifteen measured rounds per variant and holdout.
- Rotate `ABCD`, `BDAC`, `CADB`, `DCBA` ordering.
- Use deterministic randomized ordering between blocks.
- Pin equivalent processor classes where supported.
- Use isolated cache roots for each variant.
- Explicitly create cold and warm cache states.
- Preserve raw measurements and workload outputs.
- Repeat unstable workloads when relative median absolute deviation exceeds 3%.
- Reject environmental interference rather than selectively discarding slow results.

### Metrics

| Metric | Linux | macOS | Windows |
|---|---|---|---|
| Wall time | Monotonic raw clock | Continuous monotonic clock | QueryPerformanceCounter |
| Process-tree CPU | `wait4` plus supervised accounting | Process resource accounting | Job Object accounting |
| Peak tree RSS | cgroup v2 or sampled process tree | `proc_pid_rusage` or equivalent sampling | Job and process memory sampling |
| Cycles/instructions | `perf stat` or perf event groups | Instruments CPU counters or approved PMU collector | ETW hardware counter sessions |
| Branch misses/cache misses | PMU | Supported PMU events | Supported PMU events |

Each receipt records event availability and multiplexing. A qualification run requiring PMU evidence must move to a suitable native host when the current environment lacks counter access.

Colab results with inaccessible PMUs remain useful wall-time and memory evidence. They cannot satisfy native PMU certification.

### Promotion thresholds

Let \(A_i\) and \(D_i\) be median wall times for holdout \(i\).

\[
G=\exp \left(\frac{1}{n}\sum_{i=1}^{n}
\ln\frac{A_i}{D_i}\right)-1
\]

Require:

| Gate | Threshold |
|---|---:|
| D versus A wall-time geometric mean | **≥ 5% speedup** |
| Worst D holdout slowdown | **≤ 3%** |
| Matched hot mass | **≥ 90%** |
| Median peak process-tree RSS geometric mean | ≤ 1.03× A |
| Worst holdout peak RSS | ≤ 1.05× A |
| Retired instruction geometric mean | ≤ 1.03× A |
| CPU cycle geometric mean | ≤ 1.00× A |
| Branch-miss rate | ≤ 1.05× A on available comparable events |
| Compiler executable size | ≤ 1.15× A |
| Functional and diagnostic parity | 100% |
| Stage-2/3 fixed point | Exact |
| Profile integrity failures | 0 |

The 5%, 3% and 90% thresholds come directly from H:131. The remaining numerical thresholds are proposed qualification budgets.

Report A→B, A→C, A→D, B→D and C→D independently. Publish a bootstrap confidence interval over paired workload blocks. The lower 95% bound of the overall speedup must exceed zero.

### Promotion

`kova_pgo_promote` verifies the complete qualification receipt before promoting D to the release staging directory.

Never overwrite a compiler currently serving as the producer or bootstrap dependency.

The release pipeline packages the qualified D binary, runs its own Stage-2/3 checks and records its digest.

Offline bootstrap from source continues to support an ordinary AOT compiler build without training data or native CT availability.

A failed performance gate blocks promotion. It does not justify relaxing qualification thresholds or delaying the architecture into another numbered release without a new author decision.

---

# 7. Compiler-internal `comptime` specialization

## 7.1 Specialization inventory

Only bounded, stable dimensions are eligible.

| Module | Static dimension | Maximum variants | Existing anchor |
|---|---|---:|---|
| Lexer | Byte classes, identifier characters, whitespace and delimiters | 256 table entries | `compiler/kova_syntax_arena.kova:1103–1234` |
| Parser | Token precedence, associativity, assignment and recovery classes | One bounded token table | `compiler/kova_syntax_arena.kova:1536–1558` |
| Primitive types | Canonical primitive slot × pointer width | 23 × 2 | `compiler/kova_hir_pool.kova:303–333` |
| Numeric conversions | Primitive source × destination × target width | 23 × 23 × 2 | `compiler/kova_hir_pool.kova:328–333` |
| Borrow checking | Inline loan bitsets of 1, 2, 4 or 8 words | 4 | `compiler/kova_hir_borrow.kova:269–368` |
| CBPIR | Record widths, field offsets, opcode descriptors | One per schema item | `scripts/gen_cbpir_schema.py:38–65,266–469` |
| Direct Native | Target ISA × ABI | 4 | `compiler/direct_common/direct_types.kova:53–79` |
| Direct opcode support | Opcode × backend capability | 3 backend columns | `compiler/direct_common/direct_caps.kova:11–24` |
| Relocation fixups | Checked relocation kind × architecture | Closed relocation enum | `packages/kova_isa/x/isa/fixup.kova:15–41,270–280` |
| Diagnostic registry | Stable diagnostic code and lint-rule lookup | Registry cardinality | `compiler/diagnostics/registry.kova:25,251,1215` |
| Query projection masks | Thirteen projection ordinals | 13 | Q:81 |
| CT capabilities | Invocation class and query masks | Closed invocation/query registry | `compiler/comptime/capabilities.kova:7–71` |

### Rules

- Specialize fixed algorithms over known compiler dimensions.
- Keep user-defined types, source text, package counts, arbitrary AST shapes and runtime workspace characteristics dynamic.
- Use a generic fallback for loan collections above eight words.
- Place generated tables in immutable constant storage.
- Require exact differential parity against a reference implementation in test fixtures.
- Keep ordinary compiler passes free of runtime JIT dispatch.
- Include static table identity in the compiler semantic or codegen version as appropriate.

### Qualification budgets

| Metric | Gate |
|---|---|
| New specialization code size per module | ≤ 3% over the same module baseline |
| Whole compiler specialization growth | ≤ 5% |
| Compiler self-build time increase | ≤ 3% |
| Generated table runtime allocations | 0 |
| New unbounded specialization dimensions | 0 |
| Negative bootstrap probe failures | 0 |

A specialization with neutral latency can still qualify when it removes duplicated tables or a correctness hazard, provided the size and build-time budgets pass.

## 7.2 Kova-native CBPIR schema generator

The existing Python source of truth is `scripts/gen_cbpir_schema.py`.

Its paths and marker contracts are at lines 26–36. Canonical fingerprinting is at lines 58–62. Generation and CLI behavior are at lines 699–778.

### New executable

```text
tools/gen_cbpir_schema/main.kova
build/tools/kova-gen-cbpir-schema
```

The generator is an ordinary offline-buildable Kova program. It uses the pinned compiler and never needs a CT-JIT worker.

### CLI

```text
kova-gen-cbpir-schema
    [--schema PATH]
    [--kova PATH]
    [--cpp PATH]
    [--direct PATH]
    [--check]
    [--print-fingerprint]
    [--out-dir PATH]
    [--format text|json]
```

Defaults:

```text
--schema  compiler/pir/cbpir_schema.json
--kova    compiler/pir/cbpir_format.kova
--cpp     compiler/backend/llvm/bridge/cbpir_wire.h
--direct  compiler/direct_common/direct_cbpir.kova
```

Rules:

- `--check` performs no writes.
- `--print-fingerprint` validates, prints the digest and fingerprint, then exits.
- `--out-dir` materializes complete generated file copies in the corresponding relative paths.
- Reject ambiguous `--out-dir` and explicit output combinations.
- Preserve text outside generated marker regions.
- Reject missing, duplicate or reversed markers.
- Validate all three outputs before replacing any destination.

Exit codes:

```text
0 success
1 invalid schema or generated-output drift
2 invalid command line
3 I/O failure
4 internal consistency failure
```

### Canonical schema serialization

Match:

```python
json.dumps(schema, sort_keys=True, separators=(",", ":"))
```

Requirements:

- Sorted object keys.
- Original array ordering.
- No insignificant whitespace.
- Python-compatible string escaping and non-ASCII escaping.
- Integer decimal serialization.
- No duplicate keys, invalid numerical values or unsupported field types.
- SHA-256 of canonical UTF-8 bytes.
- Fingerprint is the first 16 hexadecimal digest characters interpreted as an unsigned 64-bit integer.

Output:

```text
<64 lowercase hex characters> 0x<16 lowercase hex characters>
```

Render exact existing formatting, including generated markers and existing generated provenance comments during differential qualification.

### Validation

Required invariants:

- Unique record names, section identifiers and opcode numbers.
- Supported integer fields and `[N]u8/u16/u32/u64` arrays.
- Checked offset and total-size arithmetic.
- Explicit fixed-stride record widths.
- Complete field coverage.
- Valid flag masks and enum widths.
- Consistent Kova and C++ declarations.
- Exact Direct cursor offsets.
- Schema fingerprint consistency.

### CMake targets

```text
kova_gen_cbpir_schema
kova_cbpir_schema_check
kova_cbpir_schema_differential
kova_cbpir_schema_regenerate
```

The differential target runs the Python and Kova implementations against separate copies of the same three inputs and compares complete file bytes.

Example gate:

```bash
python3 -B scripts/gen_cbpir_schema.py --check

"$BUILD/tools/kova-gen-cbpir-schema" --check

cmake --build "$BUILD" \
  --target kova_cbpir_schema_differential
```

Require byte-identical output for all three files, repeated regeneration idempotence and rejection parity for malformed schemas.

Following qualification, use the Kova generator for regeneration and retain the Python implementation solely as a separately invoked differential oracle during `0.5.3` integration. Remove its production build dependency.

---

# 8. Bootstrap floor transition protocol

## 8.1 Existing bootstrap state

| Artifact | Pinned state |
|---|---|
| `bootstrap.lock:3–7` | `v0.0.0-nightly.202612240824`, commit `daf1a9dcf87307c885e9e0155c759569ddfc8eb6` |
| `bootstrap.lock:10–26` | Four platform artifact records |
| `bootstrap/SEED_MANIFEST.txt:1–15` | Portable `0.5.0` seed, base `ff18886743c95b0df1e4cfa34b23efcac987e548`, LLVM 23 |
| `compiler/runtime_abi.kova:6` | Shared version string `0.5.0` |
| `CMakeLists.txt:3` | Project version `0.5.0` |
| `cmake/KovaOptions.cmake:133–137` | Project version branches |
| `cmake/prepare_stage0_std.py:375–410` | Legacy structured-concurrency removals |
| `cmake/prepare_stage0_std.py:467–503` | Legacy equality transforms |
| `cmake/KovaBootstrapSources.cmake:749–789` | Version-specific bootstrap adaptation |
| `cmake/KovaBootstrapSources.cmake:887–926` | Direct compiler staging |
| `scripts/verify_bootstrap.sh:268–334` | Stage-2 and Stage-3 comparison |

The portable seed assets are externalized. The checked-in manifest describes them. The current checkout does not contain the large `.bc` and `.cbpir` payloads.

## 8.2 Required pre-Wave-9C workflow correction

The locked checkpoint procedure needs one narrowly scoped workflow adjustment.

The current `.github/workflows/nightly.yml:6–23,46–76` delegates discovery to `scripts/discover_nightly_targets.py`.

That script:

- Accepts `dev/X.Y.Z` using the expression at line 11.
- Rejects other explicit branches at lines 34–37.
- Resolves `main` separately at lines 97–101.
- Selects specifically named dev branches at lines 103–105.

Consequently, dispatching the pinned workflow against `feat/0.5.3-integration` without changes cannot reliably implement the mandate.

The reusable workflow also contains a publication step for dated, semver and rolling releases at `.github/workflows/_nightly-build.yml:1007–1040`.

### Locked checkpoint mode

Before Wave 9C completion, add two workflow-dispatch inputs:

```yaml
bootstrap_checkpoint:
  description: Build the single approved integration Stage-0 checkpoint
  type: boolean
  default: false

expected_sha:
  description: Full integration commit SHA
  type: string
  required: false
```

When `bootstrap_checkpoint` is true:

```text
github.event_name == workflow_dispatch
github.ref_name == feat/0.5.3-integration
target_branch == feat/0.5.3-integration
github.sha == expected_sha
expected_sha matches 40 lowercase hexadecimal characters
date_stamp matches 20270101[0-2][0-9][0-5][0-9]
date_stamp is a valid UTC timestamp
include_dev_branches == false
```

Pin source checkout to the exact event SHA.

Emit a singleton matrix:

```json
{
  "branch": "feat/0.5.3-integration",
  "source_commit": "<WAVE_9C_SHA>",
  "source_date_epoch": "<commit epoch>",
  "base_version": "v0.0.0",
  "date_stamp": "20270101HHMM",
  "version": "v0.0.0-nightly.20270101HHMM",
  "semver_tag": "v0.0.0-nightly.20270101HHMM",
  "artifact_prefix": "bootstrap-053",
  "bootstrap_checkpoint": true
}
```

In this mode:

- Preserve all four build jobs and bundle checks.
- Disable ordinary dated and rolling alias publication.
- Publish one immutable checkpoint release.
- Require a tested checksummed bundle and source receipt.
- Reject a second checkpoint with another source SHA or stamp.
- Permit failed-job retries against the same source and version.
- Never move an already published checkpoint tag.

Use a distribution repository/access policy appropriate for an internal checkpoint. A prerelease label by itself does not establish private visibility.

The existing four-platform package assembly is at `.github/workflows/_nightly-build.yml:925–954`.

## 8.3 Immediate Wave 9C checkpoint

At the completion of Wave 9C:

```bash
export BRANCH=feat/0.5.3-integration
export WAVE9C_SHA="$(git rev-parse HEAD)"
export STAMP=20270101HHMM
```

Replace `HHMM` with the actual assigned four-digit UTC checkpoint time. Record the value once.

After the workflow correction has landed:

```bash
gh workflow run nightly.yml \
  --ref "$BRANCH" \
  -f bootstrap_checkpoint=true \
  -f expected_sha="$WAVE9C_SHA" \
  -f target_branch="$BRANCH" \
  -f include_dev_branches=false \
  -f date_stamp="$STAMP"
```

This command belongs to the future authorized release procedure. It was not executed during this inspection.

The checkpoint must produce:

```text
kova-v0.0.0-nightly.20270101HHMM-linux-aarch64.tar.gz
kova-v0.0.0-nightly.20270101HHMM-linux-x86_64.tar.gz
kova-v0.0.0-nightly.20270101HHMM-macos-arm64.tar.gz
kova-v0.0.0-nightly.20270101HHMM-windows-x86_64.zip
SHA256SUMS.txt
manifest.json
```

The release receipt includes the exact Wave 9C SHA, UTC stamp, native ABI version and toolchain digests.

## 8.4 Zero-wait parallel development

Freeze the working Wave 9C compiler at:

```text
/tmp/bld-053-int/kova
```

Record its digest and the corresponding build-tree runtime, bridge and compiler metadata.

Every local track uses:

```bash
export KOVA_CGU_JOBS=2

cmake -S . -B "/tmp/bld-053-${TRACK}" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DKOVA_BOOTSTRAP=/tmp/bld-053-int/kova \
  -DKEEL_BOOTSTRAP_FROM_SEED=OFF \
  -DKOVA_AUTO_BOOTSTRAP_CACHE=OFF

cmake --build "/tmp/bld-053-${TRACK}" \
  --parallel 2 \
  --target kova
```

The explicit seed-disable argument is necessary because `cmake/KovaOptions.cmake:160–162` defaults seed bootstrap to ON and lines 240–244 reject conflicting selections.

For Linux static development, additionally provide:

```text
-DKOVA_BOOTSTRAP_ALLOW_PREBUILT_STATIC=ON
```

The static-toolchain special case at `cmake/KovaOptions.cmake:65–70` would otherwise clear the selected prebuilt compiler.

On Windows and Linux, use the corresponding native Wave 9C compiler path. The macOS executable cannot serve as their native bootstrap compiler.

**Parallel development begins immediately.** The nightly workflow runs independently. No ordinary implementation track waits for its completion.

## 8.5 One-time lock and portable seed refresh

Assign a single bootstrap owner.

At Wave 9C, extract the new portable seed from a dedicated clean checkout pinned to `WAVE9C_SHA`.

The current extraction procedure includes fixed-point verification at `scripts/extract_bootstrap_seed.sh:242–248`, candidate production at lines 250–282, and a blind bootstrap at lines 414–431.

The owner runs:

```bash
bash scripts/verify_bootstrap.sh /tmp/bld-053-int

bash scripts/extract_bootstrap_seed.sh /tmp/bld-053-int
```

These commands must run in the designated writable seed-production checkout.

The generated seed consists of:

```text
stage1_seed.cbpir
stage1_seed.bc
SEED_MANIFEST.txt
```

The emitted manifest currently takes its compiler version from the executable at `scripts/extract_bootstrap_seed.sh:372,430`. Set the Wave 9C compiler's shared version to the new `0.5.3` development identity before extraction, and record the exact source SHA independently of the release-channel version.

The portable seed publication is part of the same checkpoint transition. Attach verified seed payloads to the checkpoint release, or its single content-addressed seed distribution namespace, and update `seed_tag` and URL metadata accordingly.

### Updated bootstrap.lock

```json
{
  "schema_version": 1,
  "stage0_version": "v0.0.0-nightly.20270101HHMM",
  "channel": "preview",
  "native_abi_version": 1,
  "release_tag": "v0.0.0-nightly.20270101HHMM",
  "commit": "<WAVE9C_SHA>",
  "source_repository": "kova-pl/kova",
  "linux_static_bootstrap_compatible": true,
  "artifacts": {
    "linux-aarch64": {
      "sha256": "<verified>",
      "url": "<immutable-checkpoint-url>"
    },
    "linux-x86_64": {
      "sha256": "<verified>",
      "url": "<immutable-checkpoint-url>"
    },
    "macos-arm64": {
      "sha256": "<verified>",
      "url": "<immutable-checkpoint-url>"
    },
    "windows-x86_64": {
      "sha256": "<verified>",
      "url": "<immutable-checkpoint-url>"
    }
  }
}
```

Retain native ABI version 1 only if the checkpoint confirms that ABI. An actual ABI break requires the corresponding version increment throughout the lock and runtime.

Never invent artifact digests.

The current lock validator at `scripts/bootstrap_lock.py:341–383` requires exactly the four platform records.

### Verification commands

```bash
python3 -B scripts/bootstrap_lock.py validate bootstrap.lock

python3 -B scripts/fetch_bootstrap_seeds.py \
  --manifest bootstrap/SEED_MANIFEST.txt \
  --seed-dir "$VERIFIED_SEED_DIR" \
  --verify-only \
  --format json
```

The current fetcher supports explicit offline verification at `scripts/fetch_bootstrap_seeds.py:180–203,220–225`.

Commit the lock, refreshed manifest, bootstrap build logic and required compatibility deletions through narrowly scoped, dependent checkpoints. Artifact publication and the committed manifest must refer to the same seed content.

## 8.6 Delete legacy bootstrap adaptation

After the new checkpoint passes direct and portable probes, remove:

- `--seed-0-5-0`
- Legacy `--seed-key-adapters`
- Compatibility stripping of supported annotations and language features.
- The `0.5.0` equality rewriting.
- The `20261224` bytes-equality transformation.
- Removal of `join.kova`, `join_set.kova`, `race.kova` and `supervisor.kova`.
- Version-conditional staging branches targeting superseded seeds.
- Compatibility-only C shims whose symbols are absent from the new audited seed.

Preserve required portable seed materialization, current runtime bindings and the explicit L1 staging function.

The retained staging behavior is based on `cmake/prepare_stage0_std.py:503–518,554–566`.

The new `prepare_stage0_std.py` contract becomes:

```text
prepare_stage0_std.py SOURCE DESTINATION mem.kova
    --stage-direct-l1
```

Both the direct and portable paths use unmodified current compiler and standard-library sources, plus the closed L1 staging set.

Before removing each `bootstrap/seed_*` compatibility implementation, audit the new seed's unresolved extern list and prove that the remaining runtime closure resolves it on all targets.

Remove the corresponding obsolete tests and replace them with rejection tests for unsupported seed identities.

## 8.7 Bootstrap capabilities B0–B5

| Gate | Requirement |
|---|---|
| B0 | Record candidate compiler, portable seed, source commit, toolchain and platform matrix. |
| B1 | Run positive and negative language capability probes using the actual Wave 9C compiler. |
| B2 | Build Stage-1 independently through the direct and portable seed paths. |
| B3 | Require Stage-2/3 fixed-point equality and Stage-0 dependency audit. |
| B4 | Require full compiler, semantic, query, backend and execution differential suites. |
| B5 | Promote the checkpoint as the integration bootstrap floor and certify `0.5.3` as the next release's `N-1` floor. |

B1 covers:

```text
@unique / move / Drop
borrowed slices
ScopeArena and bounded allocation
FrozenIsland and FrozenVersionSlot
MemLedger and LedgerQuota
generational handles
structured task ownership
TaskScope, JoinHandle, JoinSet, select and race
scoped callbacks
five-dimensional effects
contracts and selected verified kernels
const fn and comptime
derive and generated tables
closed kova_isa L1 imports
```

A feature implemented after the checkpoint can enter the bootstrap compiler closure only if the checkpoint already accepts the source constructs used to express it.

Advance the feature implementation using checkpoint-supported constructs when necessary. Do not add another bootstrap seed or restore legacy transformations.

### Fixed-point commands

```bash
bash scripts/verify_bootstrap.sh "$BUILD"

python3 -B scripts/verify_stage2_no_stage0.py \
  --rsp "$BUILD/keel_backend_libs.rsp" \
  --build-dir "$BUILD" \
  "$BUILD/kova-stage2" \
  "$BUILD/kova-stage3"
```

`verify_bootstrap.sh:316–334` compares CBPIR, native archives and executables.

The equivalent Windows procedure is:

```powershell
pwsh -File scripts/verify_bootstrap.ps1 -BuildDir $Build
```

Its three comparisons are at `scripts/verify_bootstrap.ps1:233–236`.

### Final floor promotion

The `0.5.3` release remains bootstrapped by the one Wave 9C checkpoint. Following publication, the immutable final `v0.5.3` compiler becomes the direct `N-1` bootstrap floor for subsequent development.

Retain the verified portable seed produced through the single transition until the next explicitly scheduled bootstrap refresh. No `0.5.2` release, temporary compatibility release or second integration checkpoint is created.

---

# 9. Implementation organization and executable gate contracts

## 9.1 Integration model

Use twelve parallel tracks, A–L, with one accountable owner per write-set.

All implementation work occurs in separate writable worktrees under `/tmp/wt-053-*`. The inspected read-only checkout remains untouched.

A central integration owner maintains:

```text
feat/0.5.3-integration
```

Each track starts from the published predecessor-wave commit.

One accepted small task produces one self-contained Conventional Commit checkpoint before the next task begins.

Examples:

```text
feat(ct): implement bounded CTJ2 framing and transcript validation
feat(runner): publish immutable dispatch generations atomically
feat(pgo): qualify weighted compiler training profiles
refactor(bootstrap)!: remove superseded seed source transformations
```

Record tooling provenance using the project's permitted `Assisted-by:` or `Co-authored-by:` format.

## 9.2 Exclusive write-set registry

All paths below are relative to the repository root. Directory patterns cover descendants. Explicit exclusions take precedence over broad ownership.

| Track | Owner | Exclusive write-set |
|---|---|---|
| A | Codex-A, host integration | `compiler/kova_s1*.kova`, `compiler/driver_*.kova`, `compiler/daemon_*.kova`, `compiler/session_config.kova`, `compiler/host/`, `compiler/lsp/`, `compiler/arg_governor/`, `compiler/daemon_protocol.kova` |
| B | Helium-B, memory | `compiler/storage/`, `compiler/resource/`, `std/mem/`, `runtime/native/rt_collections.c` |
| C | Codex-C, query/store | `compiler/kova_query_*.kova`, `compiler/query/`, `compiler/artifact/`, `compiler/build_cas.kova`, `compiler/kova_std_sysroot.kova`, `compiler/workspace/`, `compiler/pkg/` |
| D | Helium-D, syntax/diagnostics | `compiler/kova_syntax*.kova`, `compiler/source/`, `compiler/syntax/`, `compiler/diagnostics/`, `compiler/obs_compiler_path.kova`, `compiler/lint/`, `compiler/rts/` |
| E | Codex-E, semantics | `compiler/kova_hir_*.kova` excluding `kova_hir_check_const_eval.kova`, `compiler/hir_facts/`, `compiler/sema/`, `compiler/intern/` |
| F | Helium-F, verification | `compiler/verify/`, `compiler/proof/`, `tests/verify/`, `tests/v2/kernels/` |
| G | Codex-G, PIR/schema | `compiler/pir/`, `compiler/direct_common/direct_cbpir.kova`, `compiler/backend/llvm/bridge/cbpir_wire.h`, `tools/gen_cbpir_schema/`, `scripts/gen_cbpir_schema.py` |
| H | Helium-H, backend/linker | `compiler/direct_common/` excluding G and J files, `compiler/direct_aarch64/` excluding `arm64_hotpatch.kova`, `compiler/direct_x86_64/`, `compiler/backend/llvm/` excluding G's header, `compiler/llvm*.kova`, `compiler/link/`, `packages/kova_isa/`, `compiler/dev_cache/macho_adhoc_codesign.kova`, `compiler/opt/elf64_direct_writer.kova`, `compiler/opt/coff_x86_64_writer.kova` |
| I | Codex-I, CT service | `compiler/comptime/`, `compiler/ct_jit/`, `compiler/kova_hir_check_const_eval.kova`, `packages/kova_sandbox/`, `tools/ct_worker/`, `tests/ct_jit/` |
| J | Helium-J, Runner service | `compiler/runner_broker/`, `tools/runner/`, `compiler/direct_common/direct_hotpatch_image.kova`, `compiler/direct_aarch64/arm64_hotpatch.kova`, `compiler/dev_hotpatch_diff.kova`, `compiler/host_hotpatch_uds.kova`, `compiler/host_test_runner.kova`, `compiler/opt/hotpatch_uds_protocol.kova`, `compiler/opt/persistent_test_host.kova`, `runtime/native/rt_hotpatch*`, `runtime/native/rt_runner*` |
| K | Codex-K, self-optimization | `compiler/pgo/`, `compiler/host_pgo_cli.kova`, `compiler/opt/compiler_pgo_layout.kova`, `runtime/obs/kpgo*`, `cmake/KovaSelfPGO.cmake`, `benchmarks/compiler_self_pgo/` |
| L | Helium-L, bootstrap/release | `bootstrap.lock`, `bootstrap/`, `CMakeLists.txt`, `cmake/` excluding K's file and per-track fragments, `.github/workflows/`, `compiler/runtime_abi.kova`, `scripts/` excluding G's schema oracle, `benchmarks/b10_monorepo_incremental/`, release test registration |

Additionally, each track owns:

```text
cmake/v2/<TRACK>.cmake
tests/v2/<TRACK>/
docs/design/compiler-v2/contracts/<TRACK>/
```

F's kernel directory remains separate from its standard track fixture directory.

Any new path outside this registry must be assigned through the ownership manifest before editing. Shared files are changed exclusively by their registered owner.

For example:

- I specifies CT dependencies. E edits the HIR caller.
- J specifies the Runner entry API. A edits CLI routing.
- H implements backend graph exports. C edits `kova_query_build.kova`.
- K specifies applied-profile evidence. C instruments the matched-plan path.
- G defines generated direct decoders. H consumes them.

## 9.3 Proposed harness interface

Track L establishes the following infrastructure at V0:

```text
scripts/v2/gate.py
scripts/v2/write_sets.json
scripts/v2/matrix.json
scripts/v2/ratchets.py
scripts/v2/bootstrap_matrix.py
scripts/v2/release_cert.py
scripts/v2/collect_receipts.py
```

Exact gate CLI:

```text
python3 -B scripts/v2/gate.py
    --wave V0|V1|V2|V3|V4|V5|V6
    --track A|B|C|D|E|F|G|H|I|J|K|L|all
    --build-dir PATH
    --base-sha SHA
    --head-sha SHA
    --receipt PATH
    [--platform PLATFORM]
```

For a track task such as `V3-I`, this command:

1. Checks every changed and newly tracked path against the owner manifest.
2. Rejects overlapping ownership claims.
3. Validates predecessor receipt identities.
4. Runs the common audit bundle.
5. Builds `kova_v3_i`.
6. Runs CTest label `v3-i`.
7. Requires at least one discovered and executed test.
8. Records timing, RSS, semantic checks and artifact digests.
9. Exits nonzero for missing evidence, skipped required tests or any failure.

Every track supplies a CMake target and CTest label for each active wave.

Registration naming:

```text
Wave Vn, track X

build target     kova_v<n>_<lowercase-x>
CTest label      v<n>-<lowercase-x>
contract receipt V<n>-<X>.json
```

The target must depend on its real implementation binaries and test fixtures. Empty success targets are forbidden.

Example:

```bash
cmake --build "$BUILD" \
  --parallel 2 \
  --target kova_v3_i

ctest --test-dir "$BUILD" \
  -L '^v3-i$' \
  --no-tests=error \
  --output-on-failure
```

### Existing common audit bundle

These commands already have corresponding scripts in the pinned source:

```bash
python3 -B scripts/audit_stage1_boundaries.py
python3 -B scripts/audit_std_core_boundaries.py
python3 -B scripts/audit_isa_boundaries.py
python3 -B scripts/check_compiler_mem_hygiene.py
python3 -B scripts/check_arch_ratchet.py
python3 -B scripts/check_cpp_loc_guard.py
python3 -B scripts/gen_cbpir_schema.py --check
git diff --check "$BASE_SHA" "$HEAD_SHA"
```

The current architecture ratchet tracks compiler destruction and environment usage at `scripts/check_arch_ratchet.py:22–32`. The memory hygiene checker includes allocation and host-boundary baselines at `scripts/check_compiler_mem_hygiene.py:29–70`.

### Common integration build

```bash
cmake --build "$BUILD" --parallel 2 --target kova

ctest --test-dir "$BUILD" \
  -R '^kova_stage2_no_stage0$' \
  --no-tests=error \
  --output-on-failure
```

The Stage-0 audit is already registered at `cmake/KovaTestRegistration.cmake:68–71`.

From V2 onward, add the Kova schema differential target. From V3 onward, add the CT worker and sandbox tests. From V4 onward, add the Runner and native PGO targets.

---

# 10. Master clean-slate implementation waves

## 10.1 Prerequisite semantics

`Vn-X` identifies track X's accepted completion in wave Vn.

A wave starts after its named predecessor contracts are sealed. Tracks within a wave execute concurrently unless an explicit same-wave predecessor is listed.

`Vn-all` means every active track in that wave has produced a valid receipt and the integrated build has passed that wave's cumulative gate.

The nightly checkpoint is an asynchronous dependency. Local implementation through V3 proceeds using the frozen Wave 9C compiler. Final seed and bootstrap certification must pass before V4 integration acceptance.

## 10.2 Wave V0 — Bootstrap cut and measurement foundation

### V0.0 — Pre-9C preparation

**Owner L.**

Prerequisite: existing integration branch.

Deliver:

- Checkpoint dispatch mode and tests.
- Explicit source-SHA validation.
- Single-release publication path.
- `0.5.3` compiler version identity.
- Native language-probe manifest.
- Write-set and gate infrastructure.

Gate:

```bash
python3 -B -m unittest -v \
  tests/test_release_manifest.py \
  tests/test_discover_nightly_targets.py

python3 -B scripts/bootstrap_lock.py validate bootstrap.lock
```

Add new fixtures for accepted checkpoint branch, rejected unrelated branches, invalid timestamp, mismatched SHA, duplicate publication and disabled rolling aliases.

### V0.1 — Immediate checkpoint and local fan-out

Prerequisite: accepted Wave 9C commit.

Execute §8.3 and §8.4 at once. Track L owns the publication lane while the other tracks develop.

### V0 parallel assignments

| Track | Prerequisites | SDD references | Deliverable and gate |
|---|---|---|---|
| A | V0.0 | 01 §1.1–1.4 | Capture existing request lifecycle, process identities, real command timing and scheduling counters. Gate `v0-a`. |
| B | V0.0 | 02 §2.1–2.4 | Measure allocation ownership and retained arena growth. Gate `v0-b`. |
| C | V0.0 | 03 §3.1–3.4 | Separate lookup, hydration, real semantic execution and CAS counters. Gate `v0-c`. |
| D | V0.0 | 04 §4.1, 01 §1.4 | Establish syntax recovery, diagnostics and disabled-observation baselines. Gate `v0-d`. |
| E | V0.0 | 04 §4.2 | Instrument actual per-definition typecheck, borrow and SCC execution. Gate `v0-e`. |
| F | V0.0 | 04 §4.4 | Define the eight proof kernel specifications and counterexamples. Gate `v0-f`. |
| G | V0.0 | 05 §5.1 | Add checked CBPIR bulk writers and schema golden corpus. Gate `v0-g`. |
| H | V0.0 | 05 §5.2–5.4 | Measure Direct scanning, machine creation and link subphases. Gate `v0-h`. |
| I | V0.0 | 06 §3–4 | Freeze CT status/fuel parity fixtures and record current sandbox capability gaps. Gate `v0-i`. |
| J | V0.0 | 06 §5 | Add actual process identity, global/TLS contamination and live-patch consistency fixtures. Gate `v0-j`. |
| K | V0.0 | 06 §6–7 | Establish A/B/C/D measurement schema and immutable training/holdout input manifests. Gate `v0-k`. |
| L | Wave 9C | 06 §8–9 | Dispatch one checkpoint, freeze local compiler, establish Tri-OS matrix and existing baseline receipts. Gate `v0-l`. |

### V0 exit gate

- Exactly 228 root compiler `.kova` files and 216,212 lines at the inspected source baseline, or a newly recorded lower baseline at Wave 9C.
- Non-overlapping phase measurements.
- Accurate process-tree RSS collection.
- All 19 semantic mutation fixture identities registered.
- B10 root-layout oracle detects layout-sensitive behavior.
- Portable final-binary restore performs zero LLVM bridge loads.
- Direct CGU median at most 5 ms on the reference machine.
- Frozen Wave 9C compiler available independently of nightly completion.

The baseline size is corroborated by H:55,140 and the inspected root file count.

## 10.3 Wave V1 — Contracts and ownership foundation

| Track | Exact prerequisites | SDD references | Deliverable and gate |
|---|---|---|---|
| A | V0-A,B,C | 01 §1.1–1.3 | Implement `CompilerHost`, `RequestScope`, immutable session config and supervised child interface. `v1-a`. |
| B | V0-B | 02 §2.1–2.4 | Implement MemLedger facade, grants, bounded scratch and immutable publication contract. `v1-b`. |
| C | V0-C,B | 03 §3.1,3.4 | Implement typed query runtime contracts, immutable artifact bytes and `ArtifactLease`. `v1-c`. |
| D | V0-D | 04 §4.1, 01 §1.4 | Implement immutable source, overlays and typed diagnostic facts. `v1-d`. |
| E | V0-E,C | 02 §2.3, 04 §4.2 | Implement stable package, definition and instance key contracts. `v1-e`. |
| F | V0-F | 04 §4.4 | Introduce proof API, evidence categories and kernel harness. `v1-f`. |
| G | V0-G,E | 05 §5.1 | Define `DefPir`, `PassContract` and coroutine certificate interfaces. `v1-g`. |
| H | V0-H,G | 05 §5.2–5.4 | Define validated backend input, `LinkTarget`, AG2 contracts and relocation identifiers. `v1-h`. |
| I | V0-I,A | 06 §3,4.8–4.10 | Define `CtRequest`, broker interface, unified meter and cache identities. `v1-i`. |
| J | V0-J,H | 06 §5.1–5.3 | Define Runner interfaces, runtime split contract and eligibility reasons. `v1-j`. |
| K | V0-K | 06 §6.2–6.5 | Introduce reproducible variant build descriptors and corpus generator. `v1-k`. |
| L | V0-L | 06 §8.5–8.7 | Verify checkpoint artifacts, extract portable seed once and stage both bootstrap lanes. `v1-l`. |

All V1 tasks consume V0's sealed contract documents. No same-wave implementation requires another track's unmerged source.

### V1 exit gate

- Every host request has an explicit lifecycle owner.
- Reserve failure and dispatch failure have separate cleanup tests.
- Published objects survive scratch reset.
- Snapshot publication backpressure is exercised.
- Stable keys survive record renumbering.
- Schema, semantic API and graph contract fingerprints are frozen.
- Stage-1 closure contains zero L3 executable-memory imports.

## 10.4 Wave V2 — Independent subsystem extraction

| Track | Exact prerequisites | SDD references | Deliverable and gate |
|---|---|---|---|
| A | V1-A,B,C,D | 01 §1.2–1.4 | Route CLI, daemon and LSP requests through the lifecycle spine. `v2-a`. |
| B | V1-B | 02 §2.2,2.4 | Worker-local scratch frames, segmented builders, independent release and pressure tests. `v2-b`. |
| C | V1-C,E | 03 §3.2–3.4 | Implement indexed KQEX, deterministic workspace resolution and lazy sysroot loading. `v2-c`. |
| D | V1-D,B | 04 §4.1 | Extract compact tokenizer, outline, optional trivia and bounded syntax recovery. `v2-d`. |
| E | V1-E,B | 02 §2.3, 04 §4.2 | Implement structural interning, declaration index and immutable HIR products. `v2-e`. |
| F | V1-F | 04 §4.4 | Split solver lifecycle and prove P0 cursor, sizing and handle kernels. `v2-f`. |
| G | V1-G,H | 05 §5.1, 06 §7.2 | Implement Kova schema generator and byte-identical three-artifact differential. `v2-g`. |
| H | V1-H,G | 05 §5.3, 06 §5.4–5.6 | Implement AG2 extraction, validation, relocation planning and two-phase L3 publication. `v2-h`. |
| I | V1-I,A,B | 06 §4.1–4.7,4.11 | Implement CTJ2 codecs, sandbox PAL, strict policy and worker startup. `v2-i`. |
| J | V1-J,H | 06 §5.4–5.7 | Implement child runtime preparation, KRJ2 and independent writable-image adapter. `v2-j`. |
| K | V1-K | 06 §6.3–6.6 | Implement trainer, six corpus lanes and controlled profile finalization. `v2-k`. |
| L | V1-L | 06 §8.5–8.7 | Commit coordinated checkpoint and portable seed transition, remove obsolete source adaptation. `v2-l`. |

### V2 exit gate

```bash
cmake --build "$BUILD" --parallel 2 \
  --target kova \
           kova_gen_cbpir_schema \
           kova_cbpir_schema_differential \
           kova_ct_worker \
           kova_runner

ctest --test-dir "$BUILD" \
  -L '^v2-' \
  --no-tests=error \
  --output-on-failure
```

- CT sandbox negative probes pass on the available native branch-certification hosts.
- AG2 round-trips canonically.
- Image publication failure tests leave no executable reservation leaks.
- Kova-native schema outputs match the Python oracle.
- The new seed completes a blind bootstrap where its artifact lane has completed.

## 10.5 Wave V3 — Definition semantics, QueryDb and production CT-JIT

| Track | Exact prerequisites | SDD references | Deliverable and gate |
|---|---|---|---|
| A | V2-A,I,J | 01 §1.2–1.3, 06 §2 | Register brokers and integrate event readiness, shutdown and child supervision. `v3-a`. |
| B | V2-B,C,E | 02 §2.1–2.4 | Enforce independent frozen ownership and request accounting. `v3-b`. |
| C | V2-C,E,D | 03 §3.1–3.4 | Implement red-green query nodes, ordered dependencies and thirteen projections. `v3-c`. |
| D | V2-D,C | 01 §1.4, 04 §4.1 | Integrate deterministic diagnostics and query-level source mapping. `v3-d`. |
| E | V2-E,C,I | 04 §4.2–4.3 | Implement per-definition typecheck, ownership, borrow, SCC effects, coherence and CT provider call sites. `v3-e`. |
| F | V2-F,C | 04 §4.4 | Implement environment-bound proof reuse and operation-bound live authority. `v3-f`. |
| G | V2-G,E | 05 §5.1 | Lower independently owned definitions into immutable PIR fragments. `v3-g`. |
| H | V2-H | 05 §5.3, 06 §5.5 | Implement checked ARM64/x64 publication, islands, metadata and executable arena capacity separation. `v3-h`. |
| I | V2-I,H,B | 06 §3–4 | Implement production worker pool, semantic replay, native cache, cancellation and fuel equivalence. `v3-i`. |
| J | V2-J,H | 06 §5.3–5.8 | Implement prewarm lifecycle and actual child entry execution. `v3-j`. |
| K | V2-K | 06 §6.5–6.7 | Implement normalized merge, profile provenance and match evidence. `v3-k`. |
| L | V2-L | 06 §8.7,11 | Complete dual bootstrap gates and extend automated ratchets. `v3-l`. |

### V3 exit gate

- Exactly one actual body typecheck for an isolated leaf-body edit.
- Negative dependencies invalidate fallback resolution when a missing item appears.
- Effect SCC recomputation correctly removes stale effects after call-edge deletion.
- CT native execution cannot start without verified confinement.
- All parity fixtures pass interpreted and native execution.
- CTJ1 and bootstrap native invocation stubs are absent.
- No pending CPU child or CT worker references retired snapshots.
- Dual bootstrap lanes and fixed points are required before accepting the integrated V4 milestone.

## 10.6 Wave V4 — Backend fast path, Runner and real self-PGO

| Track | Exact prerequisites | SDD references | Deliverable and gate |
|---|---|---|---|
| A | V3-A,J | 01 §1.2, 06 §5 | Route eligible run/test requests through Runner and retain explicit hot-reload control. `v4-a`. |
| B | V3-B,H | 02 §2.1,2.4 | Charge executable, writable and prewarm memory, implement pressure-driven retirement. `v4-b`. |
| C | V3-C,G,H,K | 03 §3.4, 05 §5.2, 06 §6.7 | Integrate summary-first CAS lookup, AG2 artifact storage and actual profile application receipts. `v4-c`. |
| D | V3-D | 01 §1.4, 06 §7.1 | Specialize lexer/parser tables and diagnostics registry. `v4-d`. |
| E | V3-E | 04 §4.2, 06 §7.1 | Specialize primitive matrices and bounded loan bitsets. `v4-e`. |
| F | V3-F | 04 §4.4 | Complete remaining proof kernels and imported-evidence rejection. `v4-f`. |
| G | V3-G,C | 05 §5.1–5.2 | Produce complete CGU summaries, roots and typed ABI plans. `v4-g`. |
| H | V3-H,G | 05 §5.2–5.4 | Fuse Direct analysis, split codegen/LLD bridges and introduce persistent LLD supervision. `v4-h`. |
| I | V3-I,E | 06 §4.8–4.12 | Complete compiler-integrated CT service, warm-cache metrics and plugin policy. `v4-i`. |
| J | V3-J,H | 06 §5.8–5.12 | Enable clean Runner, real test manifests and KHP2 generation transactions. `v4-j`. |
| K | V3-K,C | 06 §6.1–6.9 | Produce A/B/C/D compiler variants and integrated qualification harness. `v4-k`. |
| L | V3-L | 06 §8,11–12 | Run native platform integration builds and provisional release packaging. `v4-l`. |

### V4 exit gate

- No PIR instruction visits for a complete object CAS hit.
- No LLVM target-machine construction for Direct execution.
- No `.o` output, LLD invocation or codesigning on warm eligible Runner execution.
- Actual compiled test code produces pass, failure, trap and timeout events.
- CT and Runner binaries pass entitlement and platform audits.
- KPGO matching consumes the same plan as code generation.
- Each weighted workload contributes independently verified training evidence.
- All three schema artifacts remain reproducible through the Kova tool.

## 10.7 Wave V5 — Structured concurrency and endurance

Preserve the safety ordering required by H:145.

The supervision migration is a serial dependency chain. Independent backend, memory and optimization work continues concurrently.

### Mandatory orchestration order

| Step | Owner | Prerequisite | Work |
|---|---|---|---|
| V5.1 | F | V4-all | Verify obligations and supervised Z3 handles |
| V5.2 | A | V5.1 | LSP foreground/background lanes |
| V5.3 | A | V5.2 | Daemon RPC admission and follower-safe cancellation |
| V5.4 | J | V5.3 | Test runner and clean Runner process supervision |
| V5.5 | C | V5.4 | Query coordinator, nested query frames and cancellation |
| V5.6 | I | V5.5 | CT acquisition, execution, host queries and cancellation |

Each step supplies a separate commit and CTest label:

```text
v5-1-verify
v5-2-lsp
v5-3-daemon
v5-4-test
v5-5-query
v5-6-ct
```

A `TaskScope` owns orchestration tasks. Finite CPU work continues through native compiler workers. External components retain explicit supervised process handles.

### Concurrent V5 assignments

| Track | Prerequisites | Deliverable and gate |
|---|---|---|
| B | V4-B | Arena reclamation, grant pressure and bounded snapshot-retirement stress. `v5-b`. |
| D | V4-D | Diagnostic ordering under cancellation, concurrent rendering and source supersession. `v5-d`. |
| E | V4-E | Randomized provider scheduling and fresh-SCC differential tests. `v5-e`. |
| G | V4-G | Immutable PIR concurrency and deterministic summary emission. `v5-g`. |
| H | V4-H | Incremental Mach-O, ELF and COFF disk linking with persistent LLD fallback. `v5-h`. |
| J | V4-J | Patch consistency, coroutine compatibility, dropped-ACK and generation retirement tests. `v5-j`. |
| K | V4-K | Native performance qualification across A/B/C/D. `v5-k`. |
| L | V4-L | Cross-platform full-suite orchestration, fault grouping and release receipt validation. `v5-l`. |

Track J completes its own V5.4 transition before modifying the same files for the patch endurance checkpoint.

### V5 exit gate

- 10,000 cancelled queries with zero leaked snapshot leases, frames and child operations.
- 1,000 alternating edits with at most 32 MiB steady-state growth.
- 10,000 real clean process executions with zero contamination.
- 10,000 hotpatch transactions with zero mixed-generation observations.
- Every public execution operation has an explicit quiescence proof.
- All eight pure kernel verification suites pass separately from offline bootstrap.

## 10.8 Wave V6 — Production defaults, deletion and certification

| Track | Exact prerequisites | Final deliverable |
|---|---|---|
| A | V5.3, V5.6 | Final command routing, immutable configuration and daemon protocol cut |
| B | V5-B | Enforced memory ownership budgets and retirement accounting |
| C | V5.5,G,H | Persistent definition graph, snapshot recovery and default summary-first execution |
| D | V5-D | Final syntax/diagnostics extraction and deterministic output |
| E | V5-E,C | Remove whole-package compatibility materialization and finalize semantic providers |
| F | V5.1 | Final proof authority and eight-kernel verification gate |
| G | V5-G | Default Kova schema regeneration and finalized PIR contracts |
| H | V5-H | Qualified Direct-by-default eligible Debug builds and platform disk linkers |
| I | V5.6 | Default confined T3 execution and explicitly trusted T4 plugins |
| J | V5.4,J | Default eligible clean Runner, unified KHP2 and removal of synthetic test host |
| K | V5-K | Qualified KPGO + ThinLTO compiler variant D and promotion receipts |
| L | V5-L | Complete removal audit, offline bootstrap and parallel release certification |

Here `V5.5,G,H` means `V5.5`, `V5-G` and `V5-H`, and equivalent combined entries have the same interpretation.

All V6 tracks consume the integrated V5 commit. Track L performs final certification after their integration.

### Final V6 integration sequence

```text
V6 implementation acceptance
    → cumulative 13-ratchet audit
    → full semantic differential
    → bootstrap fixed points
    → CT and Runner security/endurance suites
    → KPGO promotion qualification
    → parallel native release certification
    → verified bundle assembly
    → final human review
    → one integration PR
    → v0.5.3
```

No compatibility environment switch remains capable of selecting retired CTJ1, synthetic tests, legacy image/JITLink publication or obsolete bootstrap source rewriting.

---

# 11. Thirteen automated CI ratchets and hard gates

These ratchets are the proposed cumulative enforcement set for SDD-01–06.

## 11.1 Ratchet matrix

| ID | Automated ratchet | Enforced condition | Owner | Starts |
|---|---|---|---|---|
| R01 | Module boundaries | L0–L9 acyclic dependencies, zero new forbidden imports or facade inversions | A | V0 |
| R02 | Root monolith | Root `.kova` file count and LOC never increase from accepted baseline, extraction decreases both | A/L | V0 |
| R03 | Memory hygiene | Zero new unbounded arenas, raw ownership leaks and unauthorized resource closes | B | V0 |
| R04 | Immutable publication | No published query or artifact depends on resettable worker storage, no serialization solely for lifetime detachment | B/C | V1 |
| R05 | Request lifecycle | Complete cancellation and drain transitions, no premature slot or process reuse | A | V1 |
| R06 | Query soundness | Stable persistent keys, thirteen independently tested projections, positive and negative dependencies | C/E | V2 |
| R07 | Indexed metadata and CAS | Zero transitive export merging, zero all-hit PIR traversal and verified content identities | C | V2 |
| R08 | PIR and schema | Three generated artifacts match, validated input contracts and checked cursor/fixup arithmetic | G | V2 |
| R09 | Backend boundaries | Exact seven-file L1 allowlist, zero Direct LLVM target machines, no L3 in Stage-1 | H | V0 |
| R10 | Proof and diagnostics | Eight kernel suites, live proof authority, deterministic diagnostics and zero false-negative RTS gate | F/D | V2 |
| R11 | CT confinement | CTJ2-only, verified OS confinement, fuel parity, scrubbed reset, capability enforcement | I | V2 |
| R12 | Runner isolation | Fresh-process ordinary execution, real compiled test host, atomic generation publication and ACK replay | J | V3 |
| R13 | Bootstrap and release | New bootstrap floor, dual offline lanes, fixed point, applied PGO evidence and exact-SHA certification | K/L | V0 |

### Proposed ratchet runner

```bash
python3 -B scripts/v2/ratchets.py \
  --all \
  --base-sha "$WAVE_BASE" \
  --head-sha "$HEAD_SHA" \
  --build-dir "$BUILD" \
  --output "$RECEIPTS/ratchets.json"
```

The runner executes existing audit scripts where available and the new implementation-specific checks under `scripts/v2/`.

A baseline update may reduce an upper bound. Increasing a bound automatically fails ordinary integration.

At V6 every active ratchet is mandatory. Missing measurements, unavailable required test binaries and skipped required platform cases are failures.

## 11.2 Thirteen semantic projection gates

These are independent of the thirteen CI ratchets.

| Projection | Required invalidation example |
|---|---|
| `NameSetDigest` | Add or remove an exported name |
| `SignatureDigest` | Change a parameter or return type |
| `LayoutDigest` | Change field offsets or alignment |
| `OwnershipDigest` | Change copy/move or destruction semantics |
| `BorrowDigest` | Change returned-view provenance |
| `EffectDigest` | Add or remove a suspension or allocation effect |
| `TemplateDigest` | Change generic implementation body |
| `ImplSetDigest` | Add a previously absent implementation |
| `ContractDigest` | Change a required precondition |
| `ProofDigest` | Change solver or trusted evidence environment |
| `BodyDigest` | Edit a private function body |
| `CodegenDigest` | Change a code-generation-affecting configuration |
| `DebugDigest` | Change source locations without changing semantics |

Each fixture asserts both expected invalidation and expected early cutoff of unrelated projections.

## 11.3 Nineteen mutation differential suite

For each mutation, compare the incremental result against a fresh, cache-empty build.

| # | Mutation |
|---:|---|
| 1 | Private leaf function body edit |
| 2 | Public signature change |
| 3 | Root-layout change |
| 4 | Private layout change reaching a public generic |
| 5 | Exported-name addition |
| 6 | Exported-name removal |
| 7 | Newly available previously missing implementation |
| 8 | Removed implementation |
| 9 | Added recursive SCC effect |
| 10 | Removed recursive SCC effect |
| 11 | Returned-view provenance change |
| 12 | Cleanup/drop order change |
| 13 | Generic body specialization change |
| 14 | Shared monomorphization ownership change |
| 15 | CT positive read changes |
| 16 | CT negative read becomes present |
| 17 | Macro hygiene or generated-token change |
| 18 | Contract or proof-environment change |
| 19 | Debug-only source movement |

Compare:

```text
acceptance/rejection
canonical diagnostics
emitted semantic facts
export projections
reachability roots
CGU keys
proof-consumption decisions
runtime output and exit status
```

Require 100% parity.

## 11.4 Performance gates

The following gates consolidate Q:106–108 and H:146 into the single `0.5.3` release.

| Benchmark | Intermediate gate | Release gate |
|---|---:|---:|
| Direct CGU median | ≤ 5 ms | ≤ 3 ms |
| B10 20-package cold | ≤ 320 ms | ≤ 230 ms reference target |
| B10 20-package leaf edit | ≤ 120 ms | ≤ 90 ms reference target |
| B10 20-package alternate worktree | ≤ 55 ms | ≤ 30 ms reference target |
| B10 500-package leaf edit, standalone | ≤ 400 ms | ≤ 400 ms |
| B10 500-package daemon leaf edit | — | ≤ 150 ms |
| B10 500-package daemon no-op | — | ≤ 25 ms |
| Warm incremental disk link | — | ≤ 10 ms |
| Runner eligible edit-to-entry p50 | — | ≤ 10 ms |
| Runner eligible edit-to-entry p95 | — | ≤ 15 ms |
| T1 scalar CT p95 | — | ≤ 10 µs |
| KPGO D/A geometric mean gain | — | ≥ 5% |
| Worst held-out regression | — | ≤ 3% |
| Hot profile mass matched | — | ≥ 90% |

Use the designated macOS ARM64 reference machine for the absolute latency targets originating from the blueprint. The native Linux and Windows hosts require equivalent versioned per-host thresholds and must also satisfy mechanism, correctness and relative qualification gates. Record machine identity with every result.

### Runner latency methodology

Measure from the acknowledged input edit through actual application entry.

Include:

- Daemon transport.
- Query invalidation and recomputation.
- Direct lowering of misses.
- Graph validation and transfer.
- Relocation and executable publication.
- Final Runner initialization.
- Entry dispatch.

Perform 25 warmups and 200 measured edits per supported fixture.

Report:

```text
p50
p90
p95
p99
maximum
spare hit rate
cold restart rate
disk fallback count
```

The primary eligible benchmark requires at least 99% clean spare availability. Include all measured eligible requests in the percentile calculation. Do not discard requests that missed the warm spare.

A separate sustained-edit benchmark submits requests faster than a spare can be created, validating backpressure and tail behavior.

## 11.5 Memory and endurance gates

### SDD-02 reference budgets

| Domain | Soft | Hard |
|---|---:|---:|
| T0 daemon root and snapshots | 32 MiB | 48 MiB |
| T1 interning | 64 MiB | 96 MiB |
| T2 immutable artifacts | 160 MiB | 224 MiB |
| T3 query scratch | 64 MiB | 96 MiB |
| T4 reusable worker state | 32 MiB | 48 MiB |
| Root aggregate | 384 MiB | 512 MiB |

These are the reference values in Q:60–68. The aggregate grant controls take precedence over simultaneously requested domain maxima.

### Additional hard gates

| Test | Gate |
|---|---|
| 500-package cold build, intermediate | ≤ 1,536 MiB process-tree RSS |
| 500-package leaf build, intermediate | ≤ 768 MiB process-tree RSS |
| 500-package cold build, final | ≤ 1,024 MiB process-tree RSS |
| 500-package leaf edit, final | ≤ 512 MiB process-tree RSS |
| 1,000 alternating edits | ≤ 32 MiB steady-state growth |
| 10,000 cancelled queries | Zero leaked leases or frames |
| 100,000 CT invocations across recycling | Zero stale handle acceptance |
| 10,000 clean Runner executions | Zero user-state contamination |
| 10,000 reload transactions | Zero mixed-generation results |
| 1,000 forced ACK losses | Exactly one publication per committed transaction |
| 100 worker crash/recovery cycles | No broker crash, zombie or stale generation reuse |
| RTS verification | Zero false negatives over 10,000 validated skips |

Measure process-tree RSS using an aggregate time series. Report both total tree peak and per-process contributions. Avoid presenting daemon-only memory as total execution cost.

For B10 compiler measurements, include every compiler worker, link worker and speculative execution child alive during the interval. Report separate application-working-set measurements when application execution is part of the workload.

## 11.6 Security acceptance matrix

| Test | macOS ARM64 | Linux x64 | Linux ARM64 | Windows x64 |
|---|---|---|---|---|
| Read unrelated workspace file denied | Required | Required | Required | Required |
| Write persistent user file denied | Required | Required | Required | Required |
| Network connection denied | Required | Required | Required | Required |
| Child process creation denied | Required | Required | Required | Required |
| Unrelated descriptor/handle access denied | Required | Required | Required | Required |
| IPC and valid CT execution succeed | Required | Required | Required | Required |
| Worker memory limit enforced | Required | Required | Required | Required |
| CPU recycling succeeds before hard limit | Required | Required | Required | Required |
| Forged authority rejected | Required | Required | Required | Required |
| Missing negative read rejected | Required | Required | Required | Required |
| Malformed CTJ2 frame rejected | Required | Required | Required | Required |
| Stale worker generation rejected | Required | Required | Required | Required |
| Unauthorized executable-memory transition denied | Required | Required | Required | Required |
| JIT entitlement restricted to two children | Required | N/A | N/A | N/A |
| Actual seccomp and Landlock installed | N/A | Required | Required | N/A |
| Restricted token, AppContainer and Job Object verified | N/A | N/A | N/A | Required |

Security probes run in disposable child processes using dedicated fixtures. A denied operation must be distinguished from a fixture that never reached the operation.

Transport fuzzing uses bounded malformed inputs and decoder-level property tests. No malformed frame may trigger an unbounded allocation or publication.

---

# 12. Automated Tri-OS release certification

## 12.1 Native qualification topology

| Lane | Machine | Purpose |
|---|---|---|
| M | Local/mac-mini macOS ARM64 | Primary Direct and Runner latency, Seatbelt, JIT entitlements, Mach-O, bootstrap and release package |
| W | CatPot Windows x64 MSVC | `/MT` CRT, PE/COFF, restricted worker, Job Object, Direct x64 and Windows bootstrap |
| LG | Colab high-RAM Linux x86-64 glibc | Full compiler suite, semantic differential, sandbox, stress and memory |
| LM | Colab high-RAM Linux x86-64 static-musl | Static production package, offline bootstrap and runtime parity |
| LA | Native Linux ARM64 execution host | ARM64 Linux ABI, instruction-cache behavior, sandbox, fixed point and release artifact |

The fifth lane is a distinct architecture qualification within the three-OS plan.

The specified Colab x64 environment can build or inspect ARM64 artifacts through cross tools. Native Linux ARM64 execution evidence still requires an ARM64 host. Arrange a dedicated ARM64 Linux runner or use the checkpoint/release ARM64 job until one is available.

Colab environments must also demonstrate the required Landlock and seccomp features. Move native confinement certification to a controlled Linux host if the Colab kernel or container policy prevents those operations.

These are concrete execution dependencies. Cross-emulation and inaccessible kernel features cannot be marked as passing native security evidence.

## 12.2 Release harness command

Proposed entry point:

```bash
python3 -B scripts/v2/release_cert.py \
  --revision "$FINAL_SHA" \
  --version 0.5.3 \
  --platform macos-arm64 \
  --bootstrap both \
  --suite full \
  --build-dir /tmp/bld-053-release-mac \
  --receipt-dir /tmp/receipts-053/macos-arm64
```

Run corresponding invocations simultaneously on the other native hosts.

Supported platform identifiers:

```text
macos-arm64
windows-x86_64-msvc
linux-x86_64-glibc
linux-x86_64-musl
linux-aarch64-musl
```

Harness phases:

```text
probe
configure-direct
configure-seed
build
audit
test
bootstrap
execution
performance
package
relocation-smoke
receipt
```

The `--suite full` command runs every applicable phase.

No release certification phase relies on waiting for an unrelated GitHub Actions queue.

## 12.3 Unmasking probes

Before the expensive suites, validate the following conditions.

### POSIX

```bash
export REPO="$(git rev-parse --show-toplevel)"
export PYTHONPATH="$REPO"
export KOVA_CGU_JOBS=2

git rev-parse HEAD
cmake --version
ninja --version
python3 --version

python3 -B -c '
import importlib.util, pathlib, os
root = pathlib.Path(os.environ["REPO"]).resolve()
spec = importlib.util.find_spec("tests.cli")
assert spec is not None
paths = list(spec.submodule_search_locations or [])
if spec.origin:
    paths.append(spec.origin)
assert any(pathlib.Path(p).resolve().is_relative_to(root) for p in paths)
'
```

This detects an unrelated installed Python `tests` package masking repository tests.

Validate the source SHA, offline seed bytes, LLVM/LLD 23 SDK, Z3 command/version parsing, available memory, disk space and required platform feature probes.

### Windows

Use a checked-in qualification batch wrapper:

```bat
@echo off
call "%KOVA_VCVARS64%" || exit /b 1
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
set PYTHONPATH=%CD%
set KOVA_CGU_JOBS=2

where cl || exit /b 1
where cmake || exit /b 1
where ninja || exit /b 1
where python || exit /b 1
where z3 || exit /b 1

python -B scripts\v2\release_cert.py %*
exit /b %ERRORLEVEL%
```

Run this wrapper on CatPot. Keep toolchain initialization inside the same process tree as CMake and CTest.

The script must accept platform-specific external tool version suffixes where the semantic version is supported.

## 12.4 Platform configuration

These commands follow the pinned production pipeline in `.github/workflows/release.yml:257–305,376–418,478–526`.

### macOS ARM64

```bash
cmake --preset macos-arm64-release \
  -B "$BUILD" \
  -DKOVA_STATIC_TOOLCHAIN=ON \
  -DKEEL_SHARED_LLVM_BRIDGE=OFF \
  -DKEEL_LLVM_RELEASE=ON \
  -DCMAKE_OSX_DEPLOYMENT_TARGET=13.0 \
  -DKEEL_BOOTSTRAP_FROM_SEED=ON \
  -DKOVA_AUTO_BOOTSTRAP_CACHE=OFF \
  -DLLVM_DIR="$LLVM_ROOT/lib/cmake/llvm" \
  -DLLD_DIR="$LLVM_ROOT/lib/cmake/lld"

cmake --build "$BUILD" --parallel 2
```

Direct-bootstrap lane replaces seed selection with:

```text
-DKEEL_BOOTSTRAP_FROM_SEED=OFF
-DKOVA_BOOTSTRAP=<native checkpoint compiler>
```

Keep concurrent heavy Stage-1/LLVM linking operations at two or fewer across the host.

Verify:

- Deployment target `13.0`.
- Required Stage-1 stack reservation.
- Production dependency allowlist.
- Hardened Runtime signing.
- JIT entitlements restricted to the two child binaries.
- Real Seatbelt denial and executable-memory publication.

### Linux glibc

```bash
cmake --preset linux-x64-release \
  -B "$BUILD" \
  -DKOVA_STATIC_TOOLCHAIN=OFF \
  -DKEEL_BOOTSTRAP_FROM_SEED=OFF \
  -DKOVA_BOOTSTRAP="$CHECKPOINT_KOVA" \
  -DKOVA_AUTO_BOOTSTRAP_CACHE=OFF \
  -DLLVM_DIR="$LLVM_ROOT/lib/cmake/llvm" \
  -DLLD_DIR="$LLVM_ROOT/lib/cmake/lld"

cmake --build "$BUILD" --parallel 2
```

Use isolated out-of-tree build directories and explicit source/seed caches.

### Linux static-musl

```bash
cmake --preset linux-x64-release \
  -B "$BUILD" \
  -DKOVA_STATIC_TOOLCHAIN=ON \
  -DKEEL_SHARED_LLVM_BRIDGE=OFF \
  -DKEEL_LLVM_RELEASE=ON \
  -DKOVA_MUSL_SYSROOT="$KOVA_MUSL_SYSROOT" \
  -DKEEL_BOOTSTRAP_FROM_SEED=ON \
  -DKOVA_AUTO_BOOTSTRAP_CACHE=OFF \
  -DLLVM_DIR="$LLVM_ROOT/lib/cmake/llvm" \
  -DLLD_DIR="$LLVM_ROOT/lib/cmake/lld"

cmake --build "$BUILD" --parallel 2
```

For the static direct-bootstrap lane, add the explicit static prebuilt permission described in §8.4.

Verify all shipped production executables:

```bash
readelf -W -l "$BUILD/kova"
readelf -W -V "$BUILD/kova"
```

Require:

- No `PT_INTERP`.
- No GLIBC or GLIBCXX version dependencies.
- Required stack guard.
- No reliance on `LD_PRELOAD` in static-executable test instrumentation.
- Correct archive grouping and musl sysroot selection.

The current static checks are implemented at `.github/workflows/release.yml:271–282`.

Native Linux ARM64 follows the same release configuration with its native LLVM and musl SDK. Validate architecture identity using ELF headers and native execution.

### Windows x64 MSVC

```powershell
$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true

cmake --preset windows-x64-release -B $Build `
  -DCMAKE_C_COMPILER=cl `
  -DCMAKE_CXX_COMPILER=cl `
  -DKOVA_STATIC_TOOLCHAIN=ON `
  -DKEEL_SHARED_LLVM_BRIDGE=OFF `
  "-DKOVA_PREBUILT_COMPILER=$CheckpointKova" `
  -DKOVA_AUTO_BOOTSTRAP_CACHE=OFF `
  -DCMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded `
  "-DCMAKE_TOOLCHAIN_FILE=$env:KEEL_VCPKG_TOOLCHAIN" `
  "-DVCPKG_INSTALLED_DIR=$env:VCPKG_INSTALLED_DIR" `
  -DVCPKG_TARGET_TRIPLET=x64-windows-static `
  -DVCPKG_MANIFEST_MODE=OFF `
  -DCMAKE_FIND_PACKAGE_PREFER_CONFIG=ON `
  "-DLLVM_DIR=$env:LLVM_ROOT/lib/cmake/llvm" `
  "-DLLD_DIR=$env:LLVM_ROOT/lib/cmake/lld" `
  -DKEEL_LLD_DRIVER_STATIC=OFF

cmake --build $Build --parallel 2
```

Run an independent portable seed configuration without `KOVA_PREBUILT_COMPILER` and with `KEEL_BOOTSTRAP_FROM_SEED=ON`.

Verify:

- MSVC `/MT`.
- No dynamic CRT dependencies.
- Approved OS DLL imports only.
- Deterministic PE build identity.
- Correct `.tls$` accounting.
- Win64 unwind registration.
- Restricted token, Job Object and process-handle isolation.

The existing release import audit is at `.github/workflows/release.yml:493–514`. Extend it to the new children and explicitly review any newly required Windows system DLL.

## 12.5 Full CTest and bootstrap sequence

POSIX:

```bash
ctest --test-dir "$BUILD" \
  --parallel 2 \
  -LE release_bootstrap \
  --no-tests=error \
  --output-on-failure

ctest --test-dir "$BUILD" \
  -L release_bootstrap \
  --no-tests=error \
  --output-on-failure

bash scripts/verify_bootstrap.sh "$BUILD"

bash scripts/verify_stage1_parity.sh "$BUILD" \
  --gate=zerokir
```

Windows:

```powershell
ctest --test-dir $Build `
  --parallel 4 `
  -LE release_bootstrap `
  --no-tests=error `
  --output-on-failure

ctest --test-dir $Build `
  -L release_bootstrap `
  --no-tests=error `
  --output-on-failure

pwsh -File scripts/verify_bootstrap.ps1 -BuildDir $Build
```

The current CMake release-bootstrap registration is at `cmake/KovaTestRegistration.cmake:525–530`.

Add the new cumulative execution labels:

```bash
ctest --test-dir "$BUILD" \
  -L '^v2-(ct|runner|hotpatch|security|endurance|schema|query|pgo)$' \
  --no-tests=error \
  --output-on-failure
```

These are proposed permanent feature labels, separate from the wave-specific labels in §9.

Require the harness to enumerate each label independently and reject an empty required category.

## 12.6 Parallel lane matrix

| Gate | M | W | LG | LM | LA |
|---|:---:|:---:|:---:|:---:|:---:|
| Source and toolchain identity | ✓ | ✓ | ✓ | ✓ | ✓ |
| Direct Stage-0 build | ✓ | ✓ | ✓ | ✓ | ✓ |
| Portable seed build | ✓ | ✓ | ✓ | ✓ | ✓ |
| Full CTest | ✓ | ✓ | ✓ | ✓ | ✓ |
| Stage-2/3 fixed point | ✓ | ✓ | ✓ | ✓ | ✓ |
| Stage-0 dependency audit | ✓ | ✓ | ✓ | ✓ | ✓ |
| 13 automated ratchets | ✓ | ✓ | ✓ | ✓ | ✓ |
| 19 mutation differential | ✓ | ✓ | ✓ | ✓ | ✓ |
| CT sandbox and fuel parity | ✓ | ✓ | ✓ | ✓ | ✓ |
| Real clean Runner | ✓ | ✓ | ✓ | ✓ | ✓ |
| Live patch transaction tests | ✓ | ✓ | ✓ | ✓ | ✓ |
| ISA and ABI fixup coverage | ✓ | ✓ | ✓ | ✓ | ✓ |
| KPGO A/B/C/D | ✓ | ✓ | ✓ | ✓ | ✓ |
| Native PMU evidence | ✓ | ✓ | ✓* | ✓* | ✓ |
| RSS/endurance | ✓ | ✓ | ✓ | ✓ | ✓ |
| Production package | ✓ | ✓ | supplemental | ✓ | ✓ |
| Relocated installation smoke | ✓ | ✓ | ✓ | ✓ | ✓ |

`*` requires an alternate suitable native Linux x64 host whenever the Colab session cannot expose the required PMU events.

Run the macOS, Windows and Linux lanes concurrently against a common frozen source SHA. The Linux glibc and musl builds use separate build and artifact directories.

## 12.7 Failure handling

On any lane failure:

1. Complete independent unaffected test categories.
2. Identify infrastructure failures that mask downstream tests.
3. Rerun timed-out cases individually with `-j 1`.
4. Restore the failed entry probe.
5. Rerun the entire previously masked category.
6. Group failures by compiler, runtime, platform, test harness or resource contention.
7. Apply fixes in the corresponding exclusive owner track.
8. Produce a new integration commit.
9. Revalidate affected native lanes and all cumulative release gates against the new SHA.

A targeted smoke test after a masking failure is insufficient for final certification.

Do not merge evidence from different source SHAs into a single green release receipt.

## 12.8 Packaging and relocated smoke

POSIX production package command:

```bash
bash scripts/package_release.sh \
  "$BUILD" \
  0.5.3 \
  "$RELEASE_TARGET"
```

Windows:

```powershell
& scripts/package_release.ps1 `
  $Build `
  "0.5.3" `
  "windows-x86_64"
```

Both packagers must install:

```text
bin/kova
bin/kova-obsd
libexec/kova/ct_worker
libexec/kova/runner
lib/libkova_rt.a
lib/libkova_rt_core.a
lib/libkova_crypto_rt.a
std/
include/
LICENSE
```

Use platform suffixes and applicable additional existing runtime archives.

Discover children relative to the installed compiler through a verified installation manifest. Never search an untrusted workspace or arbitrary environment `PATH` for them.

Validate the four production archives using SHA-256 and canonical manifests. The current archive aggregation is anchored at `.github/workflows/release.yml:600–636`.

After qualification:

```bash
scripts/publish_dist.sh \
  --check \
  "$DIST_REPO" \
  stable \
  0.5.3 \
  "$FINAL_SHA" \
  release
```

This is the verification mode of the release tooling.

Exercise relocated installation:

```bash
sh scripts/install.sh \
  --asset-dir "$ASSETS" \
  --version 0.5.3 \
  --prefix "$PREFIX"

"$PREFIX/bin/kova" --version
```

Then create an isolated smoke workspace and run offline initialization, fetch, check, build, test, daemon operation, confined comptime and real Runner execution.

The pinned release pipeline exercises installed-package behavior at `.github/workflows/release.yml:638–659` and Debian/Alpine SDK smoke at lines 684–687.

Add:

```bash
KOVA_VERSION=0.5.3 \
bash scripts/smoke_baremetal_sdk.sh "$PWD/release"
```

The verifier must confirm that relocating the SDK leaves no dependency on the original checkout or build-tree absolute paths.

## 12.9 Release receipts

Each native lane writes an immutable machine-readable receipt.

```json
{
  "schema": "kova.release-cert.v2",
  "release": "0.5.3",
  "source_sha": "<40 lowercase hex>",
  "source_tree_digest": "<sha256>",
  "bootstrap_checkpoint": "<nightly tag>",
  "bootstrap_digest": "<sha256>",
  "portable_seed_digest": "<sha256>",
  "platform": "<platform>",
  "toolchain_digest": "<sha256>",
  "compiler_digest": "<sha256>",
  "ct_worker_digest": "<sha256>",
  "runner_digest": "<sha256>",
  "runtime_abi_digest": "<sha256>",
  "ratchets": {},
  "tests": {
    "discovered": 0,
    "passed": 0,
    "failed": 0,
    "unexpected_skips": 0
  },
  "bootstrap": {
    "direct": false,
    "portable": false,
    "stage23_cbpir": false,
    "stage23_archive": false,
    "stage23_executable": false,
    "stage0_audit": false
  },
  "performance": {},
  "security": {},
  "packages": [],
  "status": "pending"
}
```

The collector validates:

```bash
python3 -B scripts/v2/collect_receipts.py \
  --matrix scripts/v2/matrix.json \
  --revision "$FINAL_SHA" \
  --release 0.5.3 \
  --input "$RECEIPT_ROOT" \
  --require-all \
  --output "$RECEIPT_ROOT/release.json"
```

Reject:

- Missing native targets.
- Mismatched source commits.
- Missing or stale bootstrap identities.
- Unverified artifact digests.
- Empty required test categories.
- Incomplete training profiles.
- Unexpected test skips.
- Missing PMU qualification evidence.
- Missing required OS confinement.
- Any failed ratchet.
- A release package differing from its qualified binary receipt.

---

# 13. Breaking deletion inventory

The integrated release must remove the following production paths.

| Retired mechanism | Replacement |
|---|---|
| CTJ1 encoding and decoding | CTJ2 |
| Optional native callback and bootstrap invocation stub | Injected interpreter or supervised broker |
| Independent HIR step counter | `CtFuelSchedule.v2` |
| `LinuxPrctlRlimit` accepted as strict CT isolation | Verified seccomp-BPF plus Landlock |
| Windows sandbox stub | Restricted token, container and Job Object |
| Native compiled addresses crossing daemon IPC | Stable graph identities and worker-local image IDs |
| Legacy LLVM JITLink hotpatch publication | Unified child image loader |
| Broker-side final executable relocation | Child-owned final-address fixups |
| Sequential mutable function-slot publication | Atomic immutable generation root |
| Synthetic `PersistentTestHost` bytecode | Real compiled test entry thunks |
| `KTH1 LOAD_ALL_AND_RUN` synthetic program | KRJ2 typed execution manifest |
| Ordinary execution reusing dirty process state | Fresh unexecuted generation |
| Whole-package semantic compatibility materialization | Definition-level providers |
| Serialized detachment of in-process query results | Independently owned `FrozenIsland` products |
| Whole-program PIR scanning before all-hit CAS | `CguPlanSummary` |
| Unconditional LLVM machine initialization in Direct linking | Lightweight `LinkTarget` |
| Synthetic single-source self-PGO | Weighted six-lane training |
| Production Python schema-generation dependency | Kova-native schema generator |
| `20261224` bootstrap selection | Single Wave 9C checkpoint |
| `0.5.0` source rewrite paths and obsolete seed shims | New portable seed and current native ABI |

A retired mechanism fails R13 if it remains reachable from production entry points, even when hidden behind a disabled feature flag.

Keep independent historical test fixtures only where they provide useful differential or rejection evidence.

---

# 14. Final acceptance and release decision

The complete `0.5.3` candidate is releasable when the following conjunction is true.

```text
release_ready =
    all_SDD01_through_SDD06_contracts_integrated
    AND one_verified_Wave9C_checkpoint
    AND new_portable_seed_validated
    AND legacy_bootstrap_adapters_removed
    AND Stage1_L1_allowlist_exact
    AND Stage2_equals_Stage3
    AND Stage0_dependency_audit_passed
    AND all_13_ratchets_green
    AND all_19_mutations_equivalent
    AND all_8_pure_kernels_verified
    AND CTJ2_confinement_and_fuel_parity_green
    AND clean_generation_isolation_green
    AND real_test_execution_green
    AND transactional_live_reload_green
    AND direct_backend_and_linker_gates_green
    AND KPGO_ThinLTO_variant_D_qualified
    AND compiler_specialization_gates_green
    AND latency_RSS_endurance_gates_green
    AND native_platform_receipts_complete
    AND release_bundle_verified
    AND human_review_accepted
```

The final integration produces one SHA-bound release review and one integration PR. Any subsequent source modification invalidates the affected qualification receipts.

**The intended final system is `v0.5.3` with an AOT-optimized self-hosted compiler, persistent immutable query infrastructure, genuinely confined warm CT execution, fresh pre-warmed Runner processes, explicit transactional live reload, and a clean bootstrap floor.**

The pinned repository has useful foundations for every major component. The most consequential implementation dependencies identified during this inspection are the nightly branch restriction, the incomplete Linux and Windows confinement backends, the 16 MiB executable-arena ceiling, sequential runtime slot publication, the synthetic test-host probe and the disconnected PGO reporting path. The wave plan assigns each of these a concrete owner and acceptance gate. No performance, bootstrap or platform result described here has been claimed as already passing.