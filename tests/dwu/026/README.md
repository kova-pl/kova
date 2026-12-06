# DWU-026: CTest suite registration and inventory gate

The shared `E(core-ctest-entry)` owner must add this line to the root
`CMakeLists.txt`, after `enable_testing()` and the core test registrations:

```cmake
include("${CMAKE_CURRENT_SOURCE_DIR}/cmake/dwu_tests/register.cmake")
```

Alternatively, `add_subdirectory(cmake/dwu_tests)` registers the same tests.
Use exactly one entry point. The root edit is outside this DWU's write set.
The module uses the existing `_keel_public_exe`, or an explicit
`KEEL_DWU_COMPILER`, and passes that exact compiler through `KEELC` to every
registered suite. Python and Bash are required; missing dependencies fail
configure.

`cmake/dwu_tests/suites.json` is the checked-in inventory. Every numbered
`tests/dwu` directory must have an entry, and every declared runner must
exist. DWU-006 and DWU-009 run their standalone Keel programs; DWU-015 and
DWU-026 use Python unittest discovery. DWU-027 is explicitly external:
its native sanitizer test is registered by the dedicated sanitizer presets.
All other entries run their existing shell acceptance scripts.

The module registers `keel_dwu_<id>` and `keel_dwu_manifest`. The latter
compares the manifest with real CTest JSON discovery, rejecting missing,
unexpected, duplicate, or disabled DWU entries and an empty inventory.
Duplicate names anywhere in the CTest tree also fail the comparison.
Each command must invoke this gate with the matching source, manifest, and
suite ID (or build directory for the manifest audit).
Runner exit failures and output reporting zero discovered tests fail the
suite. Every shell runner must also report a positive execution count or a
completion line: `Ran N tests`, `N tests passed`, `[PASS] name`, `PASS name`,
a line ending in `PASS`, a `fixtures passed` or `checks passed` summary, or
`Passed N transcripts` (with N greater than zero). Silent success and progress
output alone fail. Each suite gets its own temporary directory and a
600-second timeout.

Run the regression suite without LLVM or a compiler build:

```sh
python3 -B tests/dwu/026/test_registration.py
```

After the shared entry point is integrated, the host runs the release
configure/build/test acceptance command. To audit registration separately:

```sh
ctest --preset macos-arm64-release -N
python3 -B cmake/dwu_tests/gate.py --source-dir . --build-dir build/macos-arm64-release
ctest --preset macos-arm64-release --no-tests=error --output-on-failure
```

`ctest -N` alone is a listing, not an assertion. The standalone gate catches
an omitted module even when no DWU test is registered. Use `--no-tests=error`
for filtered invocations: a filter excluding every test cannot execute an
in-graph inventory check. The shared preset owner can enforce the same rule
with `execution.noTestsAction: "error"` in each release/debug test preset.
