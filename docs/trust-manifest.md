# Public API trust paths (RFC 0055)

Run from the repository with a built compiler.

```sh
python3 scripts/trust_manifest.py --kova build/kova
python3 scripts/trust_manifest.py --kova build/kova --json
python3 scripts/trust_manifest.py --kova build/kova --api std.io.ArenaDmaBuffer.new
```

The optional exporter covers the native constructors for an arena DMA buffer
and a scheduler semaphore. It runs outside compilation. The v1 JSON document
contains one entry per selected API. Each path starts at its public symbol.
Look up each `via` identity in `symbols` for its inspect declaration and
signature. Path lines locate the manager expression or FFI call. Native
locations point to source definitions, without asserting which binary was
linked. Release paths describe subsequent cleanup, separate from construction.

The path selection and manual obligations come from source review. The tool
checks declarations with `kova inspect ai-context --doc-tags --format=json`
and checks source fragments for drift. Those checks cannot establish complete
call coverage or correct behavior. A missing or ambiguous reviewed declaration
fails export. External behavior lacks verified summaries, so each such edge
has an unknown item and the API remains incomplete. The export makes no
claim about other APIs, target-specific implementations or proof of safety.
