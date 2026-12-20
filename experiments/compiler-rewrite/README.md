# Kova compiler rewrite

The reference revision is 813560b7757974f99e0bba8cd746c916c444ee4c.
The candidate changes the production compiler in this checkout. The isolated
policy probes here do not certify its production behavior.

## Intended boundary

Typed HIR owns language meaning, types, resolved calls, ownership and cleanup
plans. IDE queries consume detached semantic facts. PIR represents executable
control flow, data dependencies, explicit lifetime actions and effects. The
verified image and its metadata must suffice for CGU partitioning, incremental
compilation, verification, LLVM and Direct after releasing the frontend arena.
KPIR is the wire format. KIR remains an explicit export and compatibility
format. LKP, LLVM IR and machine lowering belong inside adapters.

## Opt-in native PIR pipeline

Read [the module contracts](Interfaces.md) and [the signature manifest](Interfaces.tsv).
For a local smoke test from the repository root, run

```sh
d=$(mktemp -d)
echo 'fn main() -> i64 { return (5 + 4) * 6 - 12 }' > "$d/main.kova"
KOVA_PIR_PIPELINE=1 KOVA_STAGE_MEM_TRACE=1 build/kova build "$d/main.kova" --opt=2 -o "$d/main"
"$d/main" || test "$?" -eq 42
KOVA_PIR_PIPELINE=1 build/kova build "$d/main.kova" --emit-obj --backend=direct-strict --target=x86_64-unknown-linux-gnu -o "$d/main.o"
```

The opt-in route accepts a native build with explicit output, one no-argument
`main` returning an i64 expression over integer literals, parentheses and
checked addition, subtraction or multiplication. It rejects unsupported inputs.
After typed capture and verification, the driver releases frontend storage
before checking the closed expression and opening the selected code generator.
Direct supports x86-64 ELF and COFF and uses a single CGU cache. LLVM object
reuse is disabled until a reliable linked-toolchain identity is available.
Shared lowering consumes typed expression IDs. The parser still creates some
temporary text while constructing those facts. General control flow, calls,
ownership lowering, KPIR reload and the IDE service still need integration.

## Default pipeline and limits

- The integer slab is gone. Seven scope types expose typed records. The
  frontend collects declarations, drains a growing body queue, verifies
  effects and emits forms. Many recursive functions still take all seven
  scopes. The records still contain integer handles and six legacy collection
  adapters. A clean lexical inventory does not prove move safety.
- Stage1VerifiedProgram owns verified pools, ordered ABI declarations, TLS
  and dependency digests. PirAbiImage has no instruction or block storage.
  The driver destroys parser scratch before an emitter projects declarations.
  A cache read with missing evidence causes conservative invalidation. Pending
  reader snapshots are published only after successful request completion.
- Eligible strict x86-64 object builds can discard covered body forms and use
  typed HIR through the LKP adapter. The legacy parser still handles uncovered
  bodies and declarations. LLVM still needs an independently copied form
  stream to build its private nodes. Permissive Direct retains that stream for
  fallback. Other Direct targets, hotpatch and explicit exports still have
  legacy routes. The shared product alone cannot yet drive all emitters.
- Full target identity verification, a common CGU plan, formal verification
  backend, general HIR optimization, atomic publication of all artifacts and
  original-source bootstrap parity remain open.

## Reproduce

Run from the repository root with the CMake build in build/. The regression
suite requires Python with pytest, Node, CTest and a matching LLVM toolchain.

```sh
cmake --build build --target kova
bash experiments/compiler-rewrite/accept.sh
(cd build && python3 ../experiments/compiler-rewrite/inventory.py ..)
bash experiments/compiler-rewrite/verify-adapted.sh "$PWD/build/kova" --lsp
bash experiments/compiler-rewrite/verify-adapted.sh "$PWD/build/kova"
bash scripts/verify_bootstrap.sh "$PWD/build"
```

The native LSP fixture checks 47 allocation addresses over 32 lifecycles on
macOS. The POSIX cache test holds the collector pin separately from warm-hit
tests. The adapted bootstrap uses private portable sources, the archived
three-word Bytes ABI and a context compatibility archive. It checks zero
object hits and compares KIR, archives and binaries within one run. Only the
last command checks the original sources against the repository standard
library. Neither script promotes a seed.

Field-Owners.tsv records the 311 historical fields. Target-API.tsv contains
proposed signatures. Leaf.signatures describes ten isolated policies.
verify.py exercises 227 assertions per mode. differential.py compares scanner
ranges and input decisions with the reference revision. imports.py exercises
the extracted import table. declarations.py destroys the source arena before
projecting the captured ABI. inventory.py writes a lexical report to its
working directory and measures the number of distinct scopes per signature.

## M1 analysis dependency gate

Run `bash experiments/compiler-rewrite/accept-m1.sh` from the repository root.
It runs the graph regression fixtures and the actual compiler dependency
check before starting the M0 suite. Run `python3 experiments/compiler-rewrite/dependencies.py --json`
to export module names, local import edges, source lines and shortest
witness paths. An unresolved local import or any crossing fails the command.

The root set in `dependencies.py` covers typed HIR facts, CFG, semantic
analyses, verification and their shared checks. Add new analysis entry
points to the root set when creating a module outside a recognized directory.
The traversal follows every compiler-local intermediary, regardless of layer.
A path stops at its first driver, host or backend import. Fix that edge and
run the check again. Driver-side report adapters such as `analysis_export`
consume analysis in the other direction. They are outside the analysis roots.

This source check follows the compiler tree's import headers. It does not
reconstruct same-package calls without imports, generated modules, runtime
callbacks or external package internals. Those require semantic and native tests.
