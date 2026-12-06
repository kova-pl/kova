# Kova

[Kova](https://github.com/kova-pl/kova) is a systems programming language focused on ownership and memory safety, structured concurrency, and a self-hosted native/Wasm compiler toolchain.

> **Experimental / pre-1.0:** Kova is under active early development. The language, compiler, standard library, tooling, and binary formats may change without notice. Kova is not production-ready.

## Getting started

Install Kova from [Kova Releases](https://github.com/kova-pl/kova/releases), which provides prebuilt toolchains.

The repository checkout includes legacy installers for the older Keel `keelc` compiler: [`scripts/install.sh`](./scripts/install.sh) for macOS and Linux, and [`scripts/install.ps1`](./scripts/install.ps1) for Windows. These installers default to Keel `v0.2.0` and do not install Kova.

CI workflows can use the [`kova-pl/setup-kova`](https://github.com/kova-pl/setup-kova) GitHub Action to install, verify, and cache a Kova toolchain.

## License

Original Kova code is dual-licensed under the [Apache License, Version 2.0](./LICENSE-APACHE) or the [MIT License](./LICENSE-MIT), at your option (`Apache-2.0 OR MIT`). See [LICENSE](./LICENSE) for details.
