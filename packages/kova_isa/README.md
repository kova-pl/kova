# kova-isa (`x.isa`)

Pure-Kova 0.5.2 machine-code infrastructure: typed AArch64 and x86_64
encoders, bounded non-executable code buffers, checked relocations, generic
PC-indexed metadata, and fail-closed W^X executable memory publication.

## Layout

- `x/isa/core.kova` — targets, structured errors, bounded buffers, labels,
  relocations, and finalized code images.
- `x/isa/metadata.kova` — PC tables, frame layouts, stack maps, and unwind
  records.
- `x/isa/aarch64.kova` — typed AArch64 register and instruction emitter.
- `x/isa/x86_64.kova` — typed x86_64 register and instruction emitter.
- `x/isa/exec_mem.kova` — executable slab ownership and platform W^X
  publication.
- `x/isa/isa.kova` — public package facade.

Encoding-only consumers can import `x.isa` without allocating executable
memory.

## License

Dual-licensed under `Apache-2.0 OR MIT`.
