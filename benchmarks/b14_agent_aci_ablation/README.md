# B14 · Agent ACI and P0 12-primitive REPL ablation

Dedicated benchmark evaluating the 12 core Stage-1 semantic REPL primitives
against CLI text search/edit and one-tool-per-turn symbol protocols on a
multi-package Keel business workspace.

## Scope and primitives

`repl_engine.py` implements the P0 12-primitive REPL facade (`k`) backed by
`keelc check --emit-sema-json`, `keelc fmt --stdin`, and `keelc test --json`,
matching the progressive-disclosure TypeScript contract in `keel-repl.d.ts`:

1. `k.info(...targets)` — Tier 0/1/2 on-demand `.d.ts` contract disclosure
2. `k.vars()` / `k.clear(name?)` — persisted session bindings across cells
3. `k.sym.outline(scope?, opts?)` — package/file signature skeleton enriched
   with Stage-1 inferred suspension, allocation, and transitive `context.get`
   slot reads
4. `k.sym.slice(symbol, hops?)` — 1-hop cross-package self-contained slice
   (target source, referenced `struct`/`enum`/`trait` definitions, direct
   callee summaries, and inline `test` blocks)
5. `k.hir.refs(target, opts?)` — MVS-classified reference graph (`read`,
   `mutate`, `construct`, `wildcard_match`)
6. `k.hir.impls(traitOrType)` — cross-package `trait` to concrete `impl`
   bindings and method signatures
7. `k.tx.begin(label?)` — snapshot-pinned in-memory `OverlayTx` (`diff()`,
   `rollback()`)
8. `tx.patch(symbol, oldSnippet, newSnippet)` / `tx.replace(symbol, code)` —
   symbol-scoped AST edit normalized via `keelc fmt --stdin`
9. `tx.check()` — differential Stage-1 diagnostic gate in scratch memory
   without modifying workspace files on failure
10. `tx.commit(opts?)` — atomic multi-file rename commit with index reload
11. `k.refactor.rename(tx, target, newName)` — byte-accurate Stage-1 reference
    rename staged into `OverlayTx` without touching comments or string literals
12. `k.verify.testAffected(symbols?)` — reverse call-graph and reference
    closure test selector over `keelc test --json`

## Arms and enterprise workflows

`workloads.py` generates a deterministic multi-package commerce and settlement
workspace (`core_types`, four `PaymentChannel` implementations, `pricing_rules`,
`ledger_repo`, `billing_invoice`, `risk_reserve`, `settlement_svc`, `main`, and
configurable read-heavy `analytics_XX` modules) and runs six workflows across
four arms:

- Arms:
  - `T0_cli_grep_edit` — regex search, full-file reads, substring edits, full
    workspace test sweep
  - `T1_serena_classic` — classic LSP `find_symbol`, unclassified references,
    full-body `replace_symbol_body`, full workspace test sweep
  - `T2_enriched_tools` — Stage-1 semantic queries and snippet patch exposed as
    individual JSON tool turns
  - `T4_keel_repl` — metered Python REPL prototype composing the P0 12
    primitives inside multi-file `OverlayTx` transactions
  - `T5_keelc_mcp_native` — built-in `keelc mcp --line-json` daemon executing
    metered TypeScript cells over the 7-facade / 34-primitive Stage-1 HIR
    `AnalyzerArena` overlay and single-link multi-file `keelc test`
- Workflows (each scored by both public package tests and a hidden holdout
  `.keel` test oracle):
  - `W1_local_fee_tweak` — boundary condition patch inside a 50+ line tiered
    fee function
  - `W2_cross_pkg_slice` — cross-package payout bug fix via 1-hop slice
  - `W3_enum_wildcard_evolution` — adding `OrderStatus.Disputed` where two
    downstream modules hide `_ =>` catch-all arms among read-only `analytics_*`
    matches
  - `W4_implicit_context_cron` — nightly job calling `book_net_settlement`,
    which transitively reads `context.get(TENANT)` with an `orelse 0` fallback
  - `W5_trait_sig_multi_pkg` — coordinated `PaymentChannel.refund` signature
    change across trait, four implementations, caller, and unit tests
  - `W6_semantic_rename_selective_test` — renaming `calc_vip_rebate` across
    packages while keeping audit string literals intact and skipping unaffected
    analytics test files

## Run

```sh
python3 benchmarks/b14_agent_aci_ablation/run.py \
  --keelc /Users/jihuayu/code/keel/build/keelc \
  --smoke --out-dir /tmp/bench-smoke-b14

python3 benchmarks/b14_agent_aci_ablation/run.py \
  --verify-sync --out-dir /tmp/bench-smoke-b14

python3 -m unittest benchmarks/b14_agent_aci_ablation/test_run.py
```

Full mode defaults to `--analytics-packages 16` and `--rounds 3` with one
warmup round. `--smoke` runs one round with 4 analytics packages and zero
warmup.

## Files

- `keel-repl.d.ts` — TypeScript progressive-disclosure contract served by `k.info`
- `repl_engine.py` — Stage-1 semantic index, `OverlayTx`, metered REPL sandbox,
  and 12 core primitives
- `workloads.py` — workspace generator, 6 enterprise workflows, holdout
  oracles, and 4-arm ablation driver
- `run.py` — CLI entry point, provenance capture, and locked atomic report
  publishing
- `test_run.py` — unit and live Stage-1 integration tests
