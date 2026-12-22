<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/brand/kova-wordmark-dark.svg" />
    <source media="(prefers-color-scheme: light)" srcset="./assets/brand/kova-wordmark-light.svg" />
    <img alt="Kova" src="./assets/brand/kova-wordmark-light.svg" height="72" />
  </picture>
</p>

<p align="center">
  <strong>The systems language designed for agents.</strong><br />
  <sub>Explicit · Deterministic · Native-fast</sub>
</p>

[Kova](https://github.com/kova-pl/kova) is a systems programming language designed for both humans and coding agents — combining explicit ownership, uncolored structured concurrency, static effect guarantees, and a sub-second incremental compiler toolchain.

> **Experimental / pre-1.0:** Kova is under active early development. The language, compiler, standard library, tooling, and binary formats may change without notice. Kova is not yet recommended for production use.

## At a Glance

```kova
package main

import std.bytes.bytesize.{ByteSize}
import std.io.{println}
import std.mem.{ArenaMgr}
import std.task.{TaskMgr, TaskScope}
import std.time.{Deadline, Duration}

@no_suspend
fn format_metric(label: String, ms: i64) -> String {
    return f"{label}: {ms}ms"
}

fn main() -> Result[void, String] {
    let arena = ArenaMgr.new(ByteSize.b((64 * 1024 * 1024) as u64))
    defer arena.destroy()

    let mgr = TaskMgr.new(4)
    defer mgr.destroy()

    let scope = TaskScope.new(mgr, Deadline.after(Duration.from_secs(5)))
    defer scope.destroy()

    let _ = scope.spawn(move || { println(format_metric("probe", 12)) })
    let _ = scope.join()
    return Ok(void)
}
```

## Core Features

- **Explicit Ownership & 3-Tier Memory**: Pure value types by default, `@unique` linear resources with `defer`/`errdefer`, scoped `ArenaMgr` regions (`with (mem: ...)`), and `Result`/`?` error handling with cold diagnostic records.
- **Uncolored Concurrency & Static Effects**: Structured `TaskMgr`/`TaskScope`, byte-bounded channels (`ByteBoundedChannel`), and compiler-enforced `@pure`, `@no_alloc`, `@no_suspend`, and `@io` effect boundaries (preventing lock-held suspension bugs at compile time).
- **Sub-Second Incremental Toolchain**: `.bmeta` package interface firewall, in-memory LLVM + direct backend, cross-project Global CAS (`kova cache`), and warm `kova daemon` with Arena-isolated `kova lsp`.
- **Agent-Native Engineering**: Zero-guess symbol discovery (`kova query --json`), compact diagnostics (`kova check --format=agent`, `<= 1024 B`), effect-drift auditing (`kova diff effects`), function-level RTS/TIA, and deterministic simulation (`std.testing.sim`).
- **Native, C ABI & Wasm Targets**: Built-in C header generation (`kova emit-header --emit-layout-asserts --check`), `kova bindgen`, and layered freestanding/Wasm builds.

## Getting Started

Install prebuilt toolchains from [Kova Releases](https://github.com/kova-pl/kova/releases).

For CI workflows, use the [`kova-pl/setup-kova`](https://github.com/kova-pl/setup-kova) GitHub Action to install, verify, and cache a Kova toolchain.

Read the full language manual (*Kova 语言程序设计*) in [`kova-pl/docs`](https://github.com/kova-pl/docs).

## Governance & Licensing

Original Kova code and documentation are available under [Apache 2.0](./LICENSE-APACHE) or [MIT](./LICENSE-MIT) at your option (`Apache-2.0 OR MIT`). See [LICENSE](./LICENSE).
See the [governance](https://github.com/kova-pl/.github/blob/main/GOVERNANCE.md), [contribution guide](https://github.com/kova-pl/.github/blob/main/CONTRIBUTING.md), [AI policy](https://github.com/kova-pl/.github/blob/main/AI_POLICY.md), and [trademark and brand artwork policy](https://github.com/kova-pl/.github/blob/main/TRADEMARK.md).
