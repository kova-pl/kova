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

[Kova](https://github.com/kova-pl/kova) is a systems programming language designed for agents — explicit, deterministic, and native-fast — focused on ownership and memory safety, structured concurrency, and a self-hosted native/Wasm compiler toolchain.

> **Experimental / pre-1.0:** Kova is under active early development. The language, compiler, standard library, tooling, and binary formats may change without notice. Kova is not production-ready.

## Getting started

Install Kova from [Kova Releases](https://github.com/kova-pl/kova/releases), which provides prebuilt toolchains.

CI workflows can use the [`kova-pl/setup-kova`](https://github.com/kova-pl/setup-kova) GitHub Action to install, verify, and cache a Kova toolchain.

## Governance & Licensing

Original Kova code and documentation are available under [Apache 2.0](./LICENSE-APACHE) or [MIT](./LICENSE-MIT) at your option (`Apache-2.0 OR MIT`). See [LICENSE](./LICENSE).
See the [governance](https://github.com/kova-pl/.github/blob/main/GOVERNANCE.md), [contribution guide](https://github.com/kova-pl/.github/blob/main/CONTRIBUTING.md), [AI policy](https://github.com/kova-pl/.github/blob/main/AI_POLICY.md), and [trademark and brand artwork policy](https://github.com/kova-pl/.github/blob/main/TRADEMARK.md).

## Agent Skills

Official Kova Agent Skills are maintained in `skills/` and can be referenced directly in-repo or installed under `~/.agents/skills/<name>/SKILL.md`:

- [`skills/kova/SKILL.md`](./skills/kova/SKILL.md) — Compact Kova standard library reference checked against `std/` by `scripts/check_skill_drift.py`.
- [`skills/kova-idiomatic/SKILL.md`](./skills/kova-idiomatic/SKILL.md) — Idiomatic Kova ownership, slices, collections, derives, scoped arenas, zero-allocation encodings, and `kova query` lookup guide.
- [`skills/kova-perf-systems/SKILL.md`](./skills/kova-perf-systems/SKILL.md) — Systems performance playbook covering the hot-loop 4-piece kit, SIMD, multiversioning, `std.par`, disassembly/PMU triage, and fair A/B benchmarking.
