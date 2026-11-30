# Keel target descriptors and toolchain identity (v1, v0.5.0 contract)

This directory is the canonical, file-only contract for the targets Keel
advertises in v0.5.0. It fixes the compiler, linker, runtime, sysroot, CRT,
ABI, pointer model, asset inventory, and executable gates for every target.
It does not claim that a toolchain has passed those gates; it defines the
evidence that a toolchain must produce.

The key words MUST, MUST NOT, SHOULD, and MAY are to be interpreted as
normative requirements.

## Canonical target set

| Target | Kind | ABI | Pointer | Linker | C runtime and linkage | Execution gate |
| --- | --- | --- | ---: | --- | --- | --- |
| `x86_64-unknown-linux-musl` | native | SysV AMD64 / `sysv-musl` | 64 | embedded `ld.lld` 23 | musl 1.2.5, static | Linux x86-64 |
| `aarch64-unknown-linux-musl` | native | AAPCS64 / `aapcs64-musl` | 64 | embedded `ld.lld` 23 | musl 1.2.5, static | Linux AArch64 |
| `x86_64-apple-darwin` | native | Darwin AMD64 / `darwin` | 64 | embedded `ld64.lld` 23 | libSystem 14.0, dynamic | macOS x86-64 |
| `aarch64-apple-darwin` | native | Darwin AAPCS64 / `darwin-aapcs64` | 64 | embedded `ld64.lld` 23 | libSystem 14.0, dynamic | macOS arm64 |
| `x86_64-unknown-linux-gnu` | native | SysV AMD64 / `sysv-gnu` | 64 | embedded `ld.lld` 23 | glibc 2.17+, dynamic | Linux x86-64 |
| `x86_64-pc-windows-msvc` | native | Microsoft x64 / `msvc` | 64 | embedded `lld-link` 23 | UCRT 10.0+, dynamic | Windows x86-64 |
| `wasm32-wasip2` | wasm | WASI Preview 2 / `wasip2` | 32 | embedded `wasm-ld` 23 | wasi-libc, static | Node.js V8 |

`targets/*.json` names are canonical target IDs. The short spellings in
`aliases` are accepted inputs but MUST normalize to the canonical descriptor.
`wasm32-wasip2` normalizes to LLVM's `wasm32-unknown-wasip2` spelling.

## Descriptor invariants

Every [target descriptor](schema/target-descriptor.schema.json) MUST include:

- `compiler`: `keelc` 0.5.0 or newer, LLVM 23 or newer, the target backend,
  CPU, required features, and a SHA-256 identity over the exact compiler
  executable bytes. The version and digest probes are part of the action key.
  Capture group 1 of `version_pattern` extracts the version from the CLI
  banner, including Stage-1 banners. Compare it with `minimum_version` using
  semantic-version precedence, which ignores build metadata.
- `linker`: an explicit LLD identity and driver, selection mode, linkage,
  PIE mode, required and forbidden flags, and whether a system linker may be
  used. System fallback is forbidden for every v1 target so a successful
  qualification cannot silently change link semantics.
- `runtime`: `keel.runtime.v1`, Keel ABI version 2, KIR version 2, exact
  archive names, target-scoped search locations, digest requirements, and
  required symbols. A host archive or an archive from another target MUST NOT
  satisfy a cross target.
- `arch` and `abi`: pointer width and alignment, endianness, LLVM data layout,
  calling convention, C ABI, target ABI, C `char` signedness, `long` and
  `wchar_t` widths, and the Keel ABI 2 / KIR 2 versions.
- `platform.sysroot_id`, `platform.crt_id`, and `platform.libc`: stable
  identities for the target sysroot, startup objects, and C runtime. The
  `sdk.assets` inventory then binds those identities to exact relative roles.
- `abi.compatibility_fingerprint`: the stable 64-bit target identity produced
  by the same length-prefixed field encoding as
  `keel::codegen::target_abi_fingerprint`. The verifier recomputes each pinned
  value from the descriptor and can compare it with the compiler's
  `keel.abi.fingerprint` module flag for the exact `llvm_triple`.
  The backend uses an empty LLVM environment string for WASI Preview 2,
  recorded as `abi.fingerprint_abi`. Filesystem roots and SDK paths MUST NOT
  participate.
- `gates`: one reference source, one expected-result file, and build, link, and
  execute gates. A descriptor without an executable gate is incomplete.

The pointer representation itself is part of the Keel ABI: 8 bytes on 64-bit
targets and 4 bytes on `wasm32-wasip2`. The natural alignment of `usize` follows
the target data layout.

## Relocatable SDK contract

The two musl descriptors use a relocatable target SDK. A root supplied through
`--target-sdk` or `KEEL_TARGET_SDK` MUST point at the bundle directory that
contains `keel-target-sdk.lock.json`. Compiler-relative candidates are resolved
from the compiler executable's directory. Sources have strict priority:
explicit flag, environment, then compiler-relative. Once a source is selected,
an invalid bundle is a hard failure; the resolver MUST NOT fall through to a
lower-priority root. Host-wide variables and probes such as `SYSROOT`,
`LIBRARY_PATH`, `C_INCLUDE_PATH`, `SDKROOT`, `LIB`, and `xcrun` MUST NOT
satisfy a musl target.

The [SDK lock schema](schema/sdk-lock.schema.json) pins:

- the canonical target and bundle IDs;
- every required role and relative path;
- each file or directory's SHA-256 and size;
- a canonical `sha256-tree-v1` digest over the sorted asset records.

A directory asset's digest covers its sorted recursive file records. Each
lock path MUST match the descriptor's path for that role. The verifier rejects
duplicate and aliased paths, missing or extra roles, digest drift, absolute
paths, `..` components, symlinks escaping the bundle, and directory symlinks
within directory assets. Relocating the same bundle to another absolute root
MUST preserve the tree digest and every asset digest. The lock MUST NOT contain
the original root.

The static musl inventory is fixed to the startup objects (`crt1.o`, `crti.o`,
`crtn.o`, `crtbegin.o`, `crtend.o`), static `libc.a` and `libm.a`, the
target-specific Clang builtins archive, and the SDK headers. The Keel runtime
archive is supplied by the compiler package and is also digest-bound.
Startup objects and members of regular `ar` archives MUST be little-endian
ELF64 relocatable objects for the descriptor's architecture. The musl
`libm.a` compatibility archive MAY be empty.

### Static musl gate

A musl executable gate passes only when:

- the linker invocation includes `-static` and `--no-pie`, and excludes any
  dynamic-interpreter option;
- the artifact is little-endian ELF64 with the target machine (`EM_X86_64` or
  `EM_AARCH64`) and `ET_EXEC`;
- there is no `PT_INTERP`, no dynamic section, and no `DT_NEEDED` entry;
- all C runtime symbols come from the SDK's static archives;
- linking never reads a host macOS, Linux, or Windows target SDK; and
- the reference executable starts and exits with status 0 under the target
  Linux runner.

The aarch64 gate requires an AArch64 Linux runner or emulator; the x86-64 gate
requires an x86-64 Linux runner. Neither may be marked executable merely
because the host can compile the object.

## Host/target matrix

[host-target-matrix.json](host-target-matrix.json) is the only support matrix.
It contains four build hosts:

- `x86_64-apple-darwin`
- `aarch64-apple-darwin`
- `x86_64-unknown-linux-gnu`
- `x86_64-pc-windows-msvc`

Each host has a native row for its own target, cross rows for both static musl
targets, and a cross row for `wasm32-wasip2`. Musl execution is always assigned
to a Linux runner of the matching architecture. WASI execution uses the
checked-in Node.js/V8 harness. Native rows build and execute on the same host.
The verifier rejects missing, duplicate, or extra rows, native execution for a
cross musl target, a host-SDK shortcut, or a descriptor/runner mismatch.

## Reference executable fixture

[reference.keel](fixtures/reference.keel) is the common executable probe. It
uses `@cfg` to select the target architecture and OS, checks `usize` size and
alignment, checks the 64-bit scalar layout, and returns 0. It deliberately uses
no I/O so the WASI probe has no accidental host imports.

[reference.expected.json](fixtures/reference.expected.json) pins the expected
architecture, OS, pointer width, endianness, artifact format, exit status, and
WASI export result for every target. Each descriptor's `gates.build.command`
binds `{keelc}`, the target, the fixture, and the output. The resulting artifact
must satisfy the descriptor's `gates.link.assertions`, then the execution gate.

The WASI executable gate uses [run_wasm.mjs](fixtures/run_wasm.mjs), which
requires zero imports, invokes `keel_fn_main`, and requires the expected return
value. A module with unintended host imports fails before execution.

## Verification

The default verifier is hermetic. It needs only Python 3.11+ and does not use a
host C compiler, target SDK, LLVM, QEMU, or network access:

```sh
python3 contracts/targets/verify.py
python3 contracts/targets/verify.py --verbose
python3 contracts/targets/verify.py --json
python3 contracts/targets/verify.py --artifacts /path/to/artifacts
./contracts/targets/run_tests.sh
```

`verify.py` validates all JSON Schemas, canonical IDs, aliases, ABI
fingerprints, toolchain and runtime identities, static-musl assertions,
reference expectations, and host-matrix consistency. It also creates two
independent synthetic copies of each musl SDK and proves relocation invariance,
then exercises digest drift, missing roles, path traversal, and host-SDK
fallback rejection. The tests also cover role remapping, wrong-architecture
assets, and directory symlinks. Temporary trees are removed before exit.

`--keelc <path>` runs the version probe. `--llvm-ir <dir>` compares compiler
evidence stored at `<dir>/<target>/reference.ll` with the descriptor. Emit
textual LLVM IR for the reference fixture using the descriptor's `llvm_triple`.
The verifier checks the triple and the attached 64-bit module flag, including
LLVM's signed rendering of the value. Use `--target` to select specific targets.

`--artifacts <dir>` additionally inspects built outputs at
`<dir>/<target>/reference` (`reference.exe` on Windows, `reference.wasm` on
WASI). Use `--target <target>` more than once to audit a subset. The inspector
parses ELF program and dynamic headers, Mach-O load commands, PE32+ headers and
imports, and WASM import/export sections. The Windows gate requires a dynamic
UCRT import via `ucrtbase.dll`, `ucrtbased.dll` for debug CRT builds, or an
`api-ms-win-crt-*.dll` API set. The WASI gate requires `keel_fn_main` to be a
function export.

```sh
python3 contracts/targets/verify.py \
  --artifacts /path/to/artifacts \
  --target aarch64-apple-darwin \
  --target wasm32-wasip2
```

The WASI artifact can be executed independently with:

```sh
node contracts/targets/fixtures/run_wasm.mjs \
  /path/to/artifacts/wasm32-wasip2/reference.wasm \
  --export keel_fn_main --expect-return 0
```

A production qualification runner consumes the descriptor rather than
re-deriving policy: it resolves the digest-bound SDK, builds the reference
fixture with the pinned `keelc` and embedded LLD, checks the ELF/WASM
assertions, and invokes the declared runner. Qualification evidence belongs in
the release system; the contract only fixes the inputs and pass conditions.

The current repository's runtime archives and local CMake build are not target
SDK evidence. Missing musl assets must fail closed, never fall back to the host
target SDK.
