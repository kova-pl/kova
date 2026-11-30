# Native C runtime SDK

This SDK packages the native runtime object targets into `libkeel_runtime.a`
(`keel_runtime.lib` on MSVC), with the C11 umbrella header
`<keel/runtime_sdk.h>` and the `KeelRuntime::Runtime` CMake target. It requires
the same native toolchain as the compiler build. Wasm archives and the
compiler/KIR ABI version are separate contracts.

The shared build owner can add `add_subdirectory(sdk/runtime)` after defining
the native runtime object targets and enabling testing. Alternatively, configure
the existing project with
`-DCMAKE_PROJECT_keelc_INCLUDE=/absolute/path/to/sdk/runtime/register.cmake`.
The latter defers SDK registration until the runtime and test infrastructure
exist. If another project hook is already in use, include `register.cmake` from
that hook instead of replacing it. The unmodified root presets do not register
this directory automatically.

Build the `keel_runtime_sdk` target before installing the `RuntimeSDK`
component:

```sh
cmake --build "$build" --target keel_runtime_sdk
cmake --install "$build" --prefix "$prefix" --component RuntimeSDK
```

The SDK installs the allocator, memory, value and collection headers from the
same checkout used to compile the runtime. Internal, scheduler and platform
headers are outside this SDK surface. Link this archive once; it already
contains the native runtime objects also found in `keel_rt`.

A consuming CMake project uses:

```cmake
find_package(KeelRuntime 1 REQUIRED CONFIG)
target_link_libraries(my_app PRIVATE KeelRuntime::Runtime)
```

Supply the installed prefix through `CMAKE_PREFIX_PATH`. The package supplies
system link dependencies and checks SHA-256 digests for the archive and each
public header before importing the target. Headers and digests are captured
when the archive is built; installation uses that snapshot even if source
headers have since changed. Rebuild the SDK to publish header changes. With a
custom library directory, set `KeelRuntime_DIR` to
`<prefix>/<libdir>/cmake/KeelRuntime`. Move the entire installation to
relocate it. Copying an archive or header from another installation without its
matching package files is rejected. These digests detect accidental mixing;
they are not a signature or an authenticity guarantee. Install include and
library directories must be relative to the prefix.

Configuration exports retained in one prefix each keep their build-time pairing
manifest. Package configuration verifies every exported archive against the
shared installed headers, regardless of which configuration the consumer selects.
Release and Debug can share a prefix only when their header snapshots match;
otherwise install them into separate prefixes or rebuild with matching headers.

`keel_runtime_sdk_abi()` returns borrowed immutable process-lifetime metadata.
First compare `abi_version` with `KEEL_RUNTIME_SDK_ABI_VERSION` (currently 1)
and `descriptor_size` with `sizeof(keel_runtime_sdk_abi_t)`. Only then inspect
the target pointer size, value sizes, alignments and field offsets. The query
describes the compiled archive rather than computing layouts in the caller.
An incompatible descriptor change requires an SDK ABI version bump.

Ownership follows the underlying APIs:

- Pair allocator storage with the same allocator's `free`, size and alignment.
- Destroy each owned Bytes or typed-buffer handle once. Data pointers borrow
  storage until mutation or destruction. An owned slice has independent storage.
- String values borrow their arena, or contain inline bytes, or refer to static
  storage. `keel_str_retain`/`keel_str_release` do not extend arena lifetimes.
  Evacuate an arena string into another live arena before disposing its owner.
- Pair memory scope push/pop on the same execution. Dispose an arena only after
  its users finish; do not free its individual allocations with the system allocator.

The installed C acceptance probe is described in
[`tests/dwu/021/README.md`](../../tests/dwu/021/README.md).
