# RT-9 verification

The embedded SQL engine lives in `examples/sql_demo/`. It keeps the prepared
statement API, native-thread transaction ownership, and the KSL1 journal
format. Errors are returned through `SqlRuntimeErr.message`. The migration
uses existing platform file and synchronization calls and adds zero C helpers.

## C runtime LOC

Measured with `scripts/check_c_runtime_loc.py` against baseline `55492472`.

| Runtime scope | Before | After | Change |
| --- | ---: | ---: | ---: |
| C sources | 33,199 | 31,443 | −1,756 |
| Private headers and includes | 1,006 | 1,006 | 0 |
| Public headers | 5,042 | 4,986 | −56 |
| **Combined** | **39,247** | **37,435** | **−1,812** |

The 711-line C test was also removed. The strict de-C++ budget passed with
zero C++ LOC added.

## Verification

The isolated macOS arm64 Debug build used LLVM and LLD 23.1.6.
`KEEL_SOURCE_ROOT` was set for the out-of-tree CTest run.

| CTest | Result |
| --- | --- |
| `kova_std_sql_real_demo` | Passed |
| `kova_std_sql_comprehensive` | Passed |
| `kova_std_sql_compile_fail` | Passed |
| `kova_runtime_tests` | Passed |
| `kova_wasm_layered_node_tests` | Passed |

The migrated cases cover the SQL dialect, prepared bindings, cursor lifetime,
transaction isolation, rollback, reopen, torn frames, checksum rejection,
and POSIX partial-write recovery. The suite also passed with the memory
sanitizer and verified a legacy KSL1 frame byte for byte.

Stage-1 source and seed bitcode, the native and Wasm runtime archives, and
the linked SQL demo contained zero `keel_sql_*` symbols.

`scripts/verify_bootstrap.sh` verified byte-identical Stage-2 and Stage-3
KIR, objects, and executables. The Debug bootstrap used a 65,520 KiB stack
after the macOS default stack limit was reached. Frontend and codegen
caches were disabled for the fixed-point run.

| Artifact | Matching Stage-2 and Stage-3 SHA-256 |
| --- | --- |
| KIR | `e66957cc5b0256c921e2bdeba1db988626a367f9ef812496c28bedc42ee7b984` |
| Object | `6887d7096b218b962dc5274e475470f36677ee51502b0c9e2f7ad5f47df19c05` |
| Executable | `d1476f31d1d14fbe2792d1c60eb3fc33ac41650ae3e76b205640986f9544e8de` |

## Commits

- `c9ba48c6` feat(sql): port embedded SQL parsing to Kova
- `6875579f` feat(sql): add Kova table and cursor storage
- `62355af3` feat(sql): encode and recover KSL1 journals in Kova
- `ca556cd6` feat(sql): run the public SQL API on the Kova engine
- `5ce09585` test(sql): migrate dialect, WAL, and concurrency coverage to Kova
- `c18a01c7` refactor(runtime): remove the C SQL engine and test target
- `1af07855` fix(sql): keep SQL query helpers available on Wasm
- `934486a9` fix(sql): keep transaction ownership on native threads
- `a7bd243b` refactor(sql): reuse standard byte scanning and IEEE CRC-32
- `45fedc69` test(sql): check invalid handles and bindings at compile time
- `28b46430` test(sql): resolve stdlib in isolated build directories
