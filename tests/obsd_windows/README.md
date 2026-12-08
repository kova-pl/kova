# DWU-081: Windows mTLS execution gate

`kova_obsd_windows_mtls_gate` runs DWU-054's native runtime probe and real TLS suite.
It authenticates the shared C++ client, opens and closes a lease, and checks
missing, untrusted, expired, wrong-CN, duplicate-CN and wrong-EKU credentials.
It also checks token/build-ID denial, server identity verification, TLS version,
framing, shutdown, listener restart and Unicode DLL deployment. Certificates
and private keys are generated in a temporary directory, then removed.

The standalone build needs CMake, a C11/C++23 compiler (an MSVC developer shell
on Windows), Python with TLS support, and OpenSSL 3's CLI and matching runtime
DLL pair. It does not need LLVM or the compiler bootstrap. Provision OpenSSL
before configuring; place its architecture-matching `libcrypto-3*.dll` and
`libssl-3*.dll` pair beside `obsd_windows_probe.exe`, or in the trusted OpenSSL
installation directory supported by DWU-054. PATH alone does not configure
the runtime DLL loader. Missing dependencies or unavailable loopback sockets
fail the test.

## Required CI owner action

The CI owner must add a required Windows job (or unconditional steps in the
existing required `windows-x64` job). After provisioning those dependencies,
run this in PowerShell with an isolated build directory:

```powershell
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$build = Join-Path $env:RUNNER_TEMP 'obsd-windows-081'
cmake -S tests/obsd_windows -B $build -G Ninja -DCMAKE_BUILD_TYPE=Release
if ($LASTEXITCODE -ne 0) { throw 'obsd configure failed' }
cmake --build $build
if ($LASTEXITCODE -ne 0) { throw 'obsd build failed' }
python -B tests/obsd_windows/gate.py --build-dir $build --require-windows
if ($LASTEXITCODE -ne 0) { throw 'obsd mTLS execution gate failed' }
```

For an OpenSSL installation outside discovery paths, pass
`-DOPENSSL_EXECUTABLE=<absolute-path-to-openssl.exe>` to configure and copy
the matching DLL pair beside the built executable before running the gate.
For a multi-configuration generator, build with `--config Release`, put DLLs
beside the executable in `Release/`, and pass `--config Release` to the gate.
Publish `<build>/obsd_mtls.junit.xml` as the test artifact. The gate requires
one enabled registration invoking this runner, one executed case, no failures
or skips, and completion of the control/rejection suite on native Windows.
CTest discovery alone is not execution evidence. Do not use `continue-on-error`,
an optional/manual trigger, or a platform skip for the required job.

## Shared CMake owner action

`E(obsd-ctest-registration)` can register the same test in the root build,
after `enable_testing()`, with:

```cmake
if(WIN32)
    include("${CMAKE_CURRENT_SOURCE_DIR}/tests/obsd_windows/register.cmake")
endif()
```

Use this include once. The existing UNIX-only `kova_obsd_mtls_tests` tests
the POSIX daemon; its Windows skip branch does not satisfy DWU-081.
The shared CMake graph, presets, workflow and branch protection are outside
this unit's exclusive write set and still require their owners' integration.
Files live outside the numbered DWU directories so the DWU-026 manifest is
not expanded implicitly.

## Local verification

```sh
python3 -B tests/obsd_windows/test_gate.py
cmake -S tests/obsd_windows -B /tmp/obsd-081 -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build /tmp/obsd-081
python3 -B tests/obsd_windows/gate.py --build-dir /tmp/obsd-081
```

POSIX builds exercise DWU-054's Windows transport engine for development.
Only `--require-windows` on Windows satisfies the Windows acceptance gate.
The host separately runs the prescribed macOS release acceptance command.
