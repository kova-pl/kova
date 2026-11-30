# Standard-library fixture registration

`register.cmake` adds four CTest cases that run the tracked standard-library
demos and compare their stdout byte-for-byte with the sibling `.stdout` files:

- `std_core_backend_demo`
- `std_ergonomics_demo`
- `std_net_demo`
- `std_services_demo`

The shared CTest entry point can include this module after `enable_testing()`,
or use `add_subdirectory(tests/fixture_registration)`. The repository-root
edit belongs to the shared entry-point owner. When included from the root, the
module uses `_keel_public_exe`; isolated projects can set
`FIXTURE_REGISTRATION_COMPILER` and `FIXTURE_REGISTRATION_SOURCE_DIR`.

The directory is also a standalone CTest project:

```sh
cmake -S tests/fixture_registration -B /tmp/keel-fixture-registration \
    -DKEELC_BIN=/path/to/keelc
ctest --test-dir /tmp/keel-fixture-registration --output-on-failure
```

Each case invokes `keelc run` from the source root with a private `TMPDIR`,
`TMP`, `TEMP`, `KEEL_CACHE_DIR`, `KEEL_LOCAL_CACHE_DIR`, and
`KEEL_GLOBAL_CACHE_DIR`. Non-zero compiler exits and stdout mismatches fail
with the captured output and a unified diff. The four fixture sources and
expected output files are not modified.

Run the registration regression suite without a compiler build:

```sh
python3 -B tests/fixture_registration/test_registration.py
```
