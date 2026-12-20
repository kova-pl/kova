# Standalone collection clocks

The standalone Wasm collections archive provides the same simulation clock
and random stream as the native runtime through [rt.debug.sim](../debug/sim.kova).
A nonzero handle must point to a valid simulation record in linear memory.
Both calls update its replay transcript without reading the host clock.

A zero handle selects live mode. On `wasm32-wasip2`, the runtime reads
`wasi:clocks/monotonic-clock@0.2.0.now` in nanoseconds. A module retaining
that code needs the import even when its observers remain disabled.

Bare `wasm32-unknown-unknown` and `wasm64-unknown-unknown` have no system
clock. They keep zero clock imports by default. A live clock or clock-seeded
random request traps unless the host links a strong definition of
`uint64_t keel_monotonic_now_ns(void)` via `--link-lib=provider.o`.
Disabled collection observers
must never make such a request. The random stream is not cryptographic.

The standalone [Node tests](../../tests/wasm/test_wasm_cli.mjs) exercise
both modes. Layered Wasm bundles have a separate runtime contract.
