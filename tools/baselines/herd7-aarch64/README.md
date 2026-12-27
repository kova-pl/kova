# herd7 AArch64 environment lock

This optional baseline pins the executable and Armv8 AArch64 `.cat` model
inputs used to reproduce KOV-1895 visibility experiments. Normal builds and
tests never require or invoke herd7, and no build/test path downloads it.

## Manifest

`manifest-v1.json` locks:

- `herdtools7` tag `7.59` at commit `6a13e0317dd86e475fbda7ace20e49509e2060c3`
  (Git checkout reports that commit; a tarball build reports `Rev: exported`)
- the `aarch64.cat` entry point and all 13 transitive `include` files, each
  with its byte count and SHA-256 digest
- the exact `herd7 -version` and `herd7 -cat ... -o ...` invocation
- a 30-second CPU budget, 2 GiB address-space budget, and 45-second wall limit
- a JSON Lines raw-output schema that tags every record as `model` evidence

`schema-v1.json` defines the JSON report, including per-file model digests,
tool version, budget use, raw stdout/stderr line records, parsed `Observation`
outcomes, and the `evidence.kind: "model"` separation marker.

Pass an already-built herd7 to `run.py`. Model files can live in a staged copy
that preserves the relative include layout (for example
`herdtools7-7.59/herd/libdir`) or be selected with `--libdir`. The runner does
not install, fetch, or search the network.

```text
python -B tools/baselines/herd7-aarch64/run.py \
  --herd7 /path/to/herd7 --libdir /path/to/herdtools7/herd/libdir \
  --litmus tests/cli/herd7-aarch64/MP-dmb-sy.litmus --expect forbidden
```

`--expect forbidden` requires herd7's `Observation ... Never` result (zero
positive observation states). `--expect allowed` requires `Sometimes` or
`Always` (nonzero positive observation states). `--json` emits the report on
stdout and `--capture` writes it to a file. Exit codes are `0` for `ok`, `1`
for `bad_model`, `timeout`, or `parse_error`, `2` for command-line input
errors, and `3` for `missing_tool`.

## Status cases

| status | meaning |
| --- | --- |
| `ok` | the locked version runs, all model digests and include edges match, stdout parses, and the expected outcome passes |
| `missing_tool` | herd7 is absent, cannot be executed, or does not report the pinned version |
| `bad_model` | `.cat` or an include is missing, the include graph differs or escapes the model root, or a byte count/SHA-256 differs |
| `timeout` | herd7 exceeded CPU/wall timeout or the address-space limit on POSIX |
| `parse_error` | stdout is malformed/incomplete or the asserted `Never`/`Sometimes`/`Always` outcome fails |

## Budgets and evidence

The manifest records 30 CPU seconds, 2048 MiB, and a 45-second wall limit.
The wall limit is enforced on every host; POSIX hosts additionally apply
`RLIMIT_CPU` and `RLIMIT_AS`. Windows enforces the wall and serialized output
behavior and reports the configured memory cap but does not apply `RLIMIT_AS`.
All stdout/stderr records and the file-level capture carry `kind: "model"` and
`hardware_verified: false`; never merge them with hardware traces.

## Positive and negative self-checks

The fake herd7 shim covers both positive outcomes (`ok` allowed/forbidden) and
negative environment cases (`missing_tool`, tampered/missing/non-conforming
`.cat`, timeout, malformed stdout, nonzero exit, and stale outcome). It never
requires herd7 or the network:

```text
python -B -m unittest discover -s tests/cli/herd7-aarch64 -v
```

The same discovery command runs as CTest target `kova_herd7_aarch64_env_lock`.

Unchecked scope: obtaining/building herd7, hardware execution or hardware
telemetry, AArch64 compiler/linker behavior, and memory-model proofs beyond the
selected litmus file. This lock validates the model-run environment; it does
not establish an AArch64 hardware claim.
