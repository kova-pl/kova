## APPLIES_WHEN

Changing the Wasm runtime, observation or crypto runtime, `std/core/`, or layered Wasm codegen.

## INVARIANTS & FORBIDDEN_ANTIPATTERNS

- Sum the separate gzip sizes of `keel_rt_core` and `std_core` from the layered browser import map. The ceiling is 8,192 B and the target is 7,800 B or less. A 2.5 KB standalone build measures a different closure with app-specific pruning. Always measure the shared L0 modules.
- CMake packs the portable crypto operators into `libkeel_rt_math_wasm32_pic.a`. Follow the archive and its digest in `compiler/host_wasm_emit.kova` and the `std.crypto` link and export ownership in `compiler/host_codegen_backend.kova`. Keep `keel_rt_crypto_*` exports out of both L0 modules. Exercise the linked operations and the host entropy import through the loader.

## CANONICAL_COMMANDS

Set `base` to the review base and `b` to the build directory configured with the pinned sdk-v2 LLVM and LLD packages.

```sh
cmake --build "$b" --target kova keel_rt_wasm
KOVA_GATE_BUILD_DIR="$b" python3 scripts/pre_merge_deliverable_gate.py --base "$base" --head HEAD --json
node tests/wasm/test_wasm_cli.mjs layered-1 "$b/kova"
```

For a build with the public binary in `self-hosted-bin/`, give its absolute path to the Node command.

## EXIT_CHECKLIST

- Record both module sizes and their gzip sum. Investigate any warning above 7,800 B.
- Verify layered SHA-512, zeroize, AES-GCM and entropy handling through the loader.
