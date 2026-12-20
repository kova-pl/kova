# Compiler v2 stage contracts

[Interfaces.tsv](Interfaces.tsv) freezes the callable Kova signatures and the
owner of each result. [v2_contracts.kova](../../compiler/v2_contracts.kova)
defines the shared tables, handles and configuration.
[v2_program.kova](../../compiler/v2_program.kova) owns the verified product.
[Target-API.tsv](Target-API.tsv) remains a broader design inventory. Its
`in`, `take`, `R[T]` and legacy bridge entries have no role in the v2 ABI.

The first executable profile has one argument-free `main` returning an
`i64` expression of integer literals, parentheses, addition, subtraction and
multiplication. An overflowing intermediate result rejects the build. The direct profile targets x86-64 Linux ELF and Windows COFF.
Other shapes require explicit support through every affected stage. The
legacy compiler may still implement other commands outside this route.

```text
source -> HIR -> V2TypedHir -> lowering -> V2PirImage -> structural checks
                    |                                         |
                    |                                   optimization
                    v                                         |
            V2AnalysisSnapshot                        final verification
                    |                                         |
          IDE revision queries                     Stage1VerifiedProgram
                                                              |
                                                  close frontend arena
                                                              |
                                         +--------------------+----------------+
                                         |                                     |
                                formal verification                 plan CGU and look up cache
                                                                          | miss
                                                               LLVM IR or Direct machine code
                                                                          |
                                                             stage object -> link if needed
                                                                          |
                                                              publish -> commit cache
```

KIR is an explicit debug export. Shared stages never parse or retain KIR
forms, LKP, LLVM IR or Direct MIR. A private backend adapter may translate a
verified program into its own representation. KPIR is the storage format.
A decoded module still needs complete validation against the matching ABI
and read evidence before it can enter this pipeline.

## Module heads and driver calls

Paths below are relative to `compiler/`. Each owner edits its implementation,
private helpers and focused tests. Changes to shared fields or call signatures
also update the manifest and its tests.

| Owner | Files | Input and output | Rejection or observable result |
|---|---|---|---|
| Integration | `v2_driver.kova`, `kova_s1_{frontend,codegen,driver}.kova`, `v2_program.kova`, build manifests | Resolve request settings once. Capture at the typed sink, run the pipeline and return CLI status | A failed capture, verify, emit or publish cannot produce a successful build record |
| Contracts and memory | `v2_contracts.kova`, `v2_memory.kova` | Typed managers and lexical allocation domains | Reject allocation failure and preserve borrowed depfile storage |
| Frontend | `v2_frontend.kova`, `hir*.kova` parser capture and declaration tables | `v2_capture_typed_hir` projects the checked body table, borrowed entry signature, source sites, effects and reads | Reject incomplete executable facts. Keep all seven legacy scopes inside the frontend callback |
| IDE | `v2_ide.kova`, `driver_lsp_semantic.kova` | Freeze indexed sites at a revision. Query by path and half-open byte position | Reject stale revisions. Mark the definition and hover subset incomplete until reference indexing is available |
| Lowering | `v2_lower.kova`, `pir_abi_image.kova` | `v2_lower` builds the ABI once in the program arena, retains only read dependencies and writes self-contained pools in stable declaration order and detaches metadata | No unresolved references, missing bodies or silently discarded executable facts |
| Optimizer | `v2_optimize.kova`, `pir/pir_opt*.kova` | Validate, borrow exclusively, transform and return the change count | O0 has zero changes. A changed body needs a fresh digest and final verification |
| Verifier | `v2_verify.kova`, `pir/pir_publish.kova` | Validate pools, semantics and ABI. Consume the image to produce one verified owner | Reject damaged operands, stale body hashes, invalid targets and unsupported profiles |
| Formal verification | `v2_formal.kova` | Inspect immutable verified pools and return the number of established obligations | Exact evaluation checks the closed integer computation, including intermediates. Unmodeled behavior must fail closed |
| CGU and cache | `v2_cache.kova`, `pir/kpir_*.kova` | Plan one contiguous pod range, materialize a hit or commit a staged object | Missing or corrupt cache data is a miss. Staging I/O failures propagate |
| LLVM | `v2_llvm.kova`, LLVM-private lowering | Borrow the verified program, unit, config and worker service. Emit to a fresh path | Verify the selected native ABI and release private LLVM handles on every exit |
| Direct | `v2_direct.kova`, target writers | Preflight without side effects. Emit only a supported object to staging | DirectStrict rejects unsupported targets or options without fallback |
| Link and publish | `v2_artifact.kova`, host linker services | Consume a staged object with ordered link options. Publish a checked artifact by atomic replacement | Preserve previous output on failure and keep the staged object until cache commit |

`v2_finish_image` calls `v2_lower`, `v2_optimize` and `v2_verify` in order.
The optimizer borrows the image even on failure, so its caller drops the
image on that exit. The verifier takes ownership on **both** exits. On
success the same handles move into the program. The driver drops the program
once after all readers finish. A check-only request can stop after verification.
An IDE request freezes directly from HIR and never initializes an emitter.

The driver checks program identity before routing. Only a preflight
`unsupported:` result can redirect permissive Direct to LLVM. Change the
backend and toolchain identity before computing the CGU key. Corrupt input,
failed emission, and link or publication errors terminate the request.
A final Wasm module must bypass native linking when that profile is added.
Run and test status belong to the runner after successful publication.

## Storage and borrowing

The owner column uses `caller`, `driver`, `frontend`, `snapshot`, `program` and
`staging` for result lifetimes. `borrow` permits inspection for one call.
`exclusive` permits one writer for the call. `transfer` invalidates the input
at call entry. `close` is the last use of an owned value. These are call
contracts for the current handle-backed seed. Copying a struct does not
create a second right to release its underlying storage.

| Domain | What stays live | End of lifetime |
|---|---|---|
| Request | Immutable config, output paths, diagnostics, pending depfile and reader journals | Resolve pending outputs and stop all work before closing request storage |
| `V2FrontendMgr` | Parser tables, HIR bodies and their local IDs. Typed HIR owns its sites and effects and borrows the entry signature, bodies, digests and reads | Drop the typed view inside the callback. Retire parser-owned rows, then close immediately after verification or snapshot capture |
| `V2AnalysisMgr` | The snapshot owns copied site strings, offsets and revision | Drop snapshot rows, then close its manager after the last query |
| `V2ProgramMgr` | Detached declaration strings, signatures, file map, read digests and program identity. `PirModule` separately owns its pools | Drop the program before closing the manager. A borrowed arena remains with its caller |
| `V2WorkerMgr` | Private emitter work, temporary result strings, link inputs and staging | Finish publication and optional cache commit, release external resources and remove staging before closing. Detach results that need to outlive the worker |

Use `with (mem: manager.arena)` around allocations. Only the owning variable
is passed to `v2_close_*(mut manager)`. The active bit guards repeated close
on that variable. A copied manager has its own bit and aliases the arena.
The program is immutable after publication. `read_pools()` borrows data,
while `pools()` and `store_pools()` invalidate publication. Readers must never
retain a view after `stage1_destroy_program`.

## Initial PIR and identity

The ABI primitive table assigns `i64` slot 5. PIR uses local operand IDs.
In the initial profile, operand 0 is the `i64` type, 1 is `fn()->i64`, 2 is
the symbol `main`, 3 is an eight-byte little-endian literal, and 4 references
SSA value 0. A single straight-line pod defines values in instruction order
using `PIR_CONST`, `PIR_ADD`, `PIR_SUB` and `PIR_MUL`. Each arithmetic
operand refers to a prior definition. The sole terminator is `PIR_RETURN`.
LLVM emits these operations as SSA. Direct folds the closed computation to
one immediate. Neither backend can rely on parser storage. For content
operands, `lo` is the byte offset and `hi` is the byte count. A value operand
uses `lo` as its local ID and zero for `hi`.

* `v2_program_identity` fingerprints schema and semantic versions, target,
  ABI, CPU/features, libc and coroutine mode with byte-length framing.
* `v2_verified_identity` binds that digest to actual body content, primitive
  ABI slots and declaration reads. The first profile has a fixed signature.
  Before admitting general types, TLS, imports, debug metadata or additional
  symbols, validate and fingerprint every relevant field and its references.
* CGU identity also covers the actual compiler, runtime, toolchain, backend,
  unit range and code generation options. `freestanding_archive` is a mode.
  An unknown toolchain disables object reuse. A persistent key must cover
  source paths when the object embeds those paths.
* `V2Artifact.digest` is lowercase BLAKE3 hex over file contents. Publish
  outputs before committing a cache reference. A failed optional cache
  commit cannot invalidate an already published artifact.

## Executable checks

Run from the repository root with a prepared CMake build. Set `KOVA_BUILD`
to select an alternate build directory for the seed probes.

```sh
python3 experiments/compiler-rewrite/boundaries.py
python3 experiments/compiler-rewrite/interfaces_probe.py
```

The first command checks the manifest, dependency boundaries and publication
visibility in source. The second prepares an isolated portable seed tree and
builds four callers. One checks target identity, including ambiguous separators
and non-ASCII labels. The other creates synthetic typed HIR, exercises real
lowering, optimization and verification, closes the frontend and checks an
arena reference becomes invalid. After allocation churn it reads metadata,
a declaration digest, a formal proof and IDE answers. The other two exercise
IDE snapshots and owned, borrowed and size-limited memory managers. It also checks incomplete
HIR, malformed returns, changed ABI, stale revisions and revoked publication.

The CLI tests in `tests/cli/test_v2_pipeline.py` compile source at O0 and O2,
execute native LLVM programs, inspect ELF and COFF instructions, compare cold
and warm objects, corrupt cache references and inject publication failures.
The tests also distinguish strict Direct rejection from permissive fallback.
Full IDE routing and original-source bootstrap are separate acceptance gates.
