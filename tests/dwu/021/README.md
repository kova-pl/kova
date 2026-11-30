# DWU-021: installed C runtime SDK probe

The test `keelc_runtime_sdk_installed` installs only the `RuntimeSDK` component
into a private temporary prefix, relocates it to a path containing a space, and
builds a separate strict C11 consumer using only the installed CMake package.
Its runtime checks remain enabled in Release builds.

The consumer compares the archive's ABI version, descriptor size, pointer
width, sizes, alignments and offsets against its installed headers. It also
checks the fixed 24-byte String/German Bytes layout, calls a returned allocator
vtable, grows and destroys an owned Bytes handle, reads an independent slice
after destroying its source, and evacuates a long String across arena lifetimes.
Audited allocation counts return to their initial values.

Three fresh consumer configurations must fail with a pairing diagnostic after
changing the umbrella header, changing the archive, or removing `rt_types.h`.
The harness removes its temporary installation and consumer builds on exit.

`keelc_runtime_sdk_pairing` exercises build-time header snapshots, changed build
artifacts, configuration-specific archive postfixes, custom include/library
directories, and relocation with Ninja and Ninja Multi-Config. Its small object
fixtures test packaging; the installed C probe above tests the real runtime.
Installing Release and then Debug into one prefix must preserve both usable
exports when their headers match. Both consumer configurations reject a
corrupted retained Release archive, differing header snapshots, or a missing
configuration pairing manifest.

The root build owner must register `sdk/runtime` (see its README). Within the
DWU write set, the hook provides an isolated verification command:

```sh
cmake --preset macos-arm64-release -B /tmp/keel-dwu021 \
  -DCMAKE_PROJECT_keelc_INCLUDE="$PWD/sdk/runtime/register.cmake"
cmake --build /tmp/keel-dwu021 --target keel_runtime_sdk
ctest --test-dir /tmp/keel-dwu021 \
  -R '^keelc_runtime_sdk_(installed|pairing)$' --output-on-failure --no-tests=error
```

After shared build integration, the host runs its full acceptance command:

```sh
cmake --preset macos-arm64-release
cmake --build --preset macos-arm64-release
ctest --preset macos-arm64-release --output-on-failure
```

Cross builds produce an SDK but do not register this native execution test.
The probe validates native C consumers; it does not claim Wasm ABI coverage.
