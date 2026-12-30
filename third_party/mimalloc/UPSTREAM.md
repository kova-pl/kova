# Upstream Provenance: Microsoft `mimalloc`

- **Repository**: `https://github.com/microsoft/mimalloc`
- **Tag / Version**: `v2.2.3`
- **Commit**: `94036de6fe20bfd8a73d4a6d142fcf532ea604d9` (tag object `d8791e5336c6c31966c8514b22a890fa01754a4a`)
- **License**: `MIT` (compatible with Kova's `Apache-2.0 OR MIT` outbound license)
- **License File**: [LICENSE](LICENSE) (preserved verbatim)
- **Modifications**: None to source or header files. Only the minimal subset required for the `src/static.c` unity build is vendored (tests, docs, benchmarks, CMake/IDE files, and `src/prim/osx/alloc-override-zone.c` are excluded; Kova compiles with `-UMI_MALLOC_OVERRIDE -DMI_OVERRIDE=0 -DMI_OSX_ZONE=0 -DMI_SECURE=0 -DMI_DEBUG=0 -DMI_PADDING=0`). Note: `src/alloc-override.c` tests `#if defined(MI_MALLOC_OVERRIDE)`, so `MI_MALLOC_OVERRIDE` must remain undefined (never `-DMI_MALLOC_OVERRIDE=0`).

## Vendored Files

- `LICENSE`
- `include/mimalloc.h`, `include/mimalloc-stats.h`
- `include/mimalloc/{atomic,internal,prim,track,types}.h`
- `src/{alloc,alloc-aligned,alloc-override,alloc-posix,arena,arena-abandon,bitmap,free,heap,init,libc,options,os,page,page-queue,random,segment,segment-map,static,stats}.c`
- `src/bitmap.h`
- `src/prim/prim.c`
- `src/prim/{osx,unix,windows,wasi,emscripten}/prim.c`
