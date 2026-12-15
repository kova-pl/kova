# Compiler rewrite experiment

This directory has no import edge from the production compiler. It preserves the existing CLI and the bootstrap seed. The reference revision is 813560b7757974f99e0bba8cd746c916c444ee4c.

## Contracts

- Field-Owners.tsv traces the 311 fields from 45dbf2fe to the slab or substate in 813560b, then proposes a responsible domain. Ownership needs review before changing drop sites.
- Target-API.tsv lists proposed operations. The in, mut and take notation specifies read, exclusive write and transfer. These are design signatures and include types that have yet to be implemented.
- Leaf.signatures defines the exact ten isolated Kova functions in core.kova. The functions consume already classified facts. They cannot prove that the frontend has no outstanding borrows, or that a cache entry has been verified.

## Reproduction

From this directory, run the following commands with Python 3 and a working Kova toolchain.

```sh
KOVA=/absolute/path/to/kova python3 verify.py
python3 inventory.py ../..
```

The verifier checks signatures, builds temporary programs in default and release modes and executes 227 assertions per program. The inventory command creates Compiler-Inventory.tsv locally. This lexical report includes fixtures and external declarations. Treat every match as a review candidate. The report is not a type checker or a call graph.

## Integration boundary

Keep the old compiler for differential tests. Select a single production entry only after state isolation, cross-stage lifetime, capability parity, deterministic diagnostics, resource accounting and bootstrap reproducibility have been verified. See candidate integration below for the two copied, parity-checked functions.

## Candidate integration

The local candidate routes comment and template location tracking through
rewrite_line_position and the LLVM PIR eligibility gate through
rewrite_select_input. Other policy functions remain isolated. To compare
the extracted production functions with 813560b, run:

```sh
KOVA=/absolute/path/to/kova python3 differential.py
```

This fixes scanner input and supplies the environment switch as a field.
It does not execute the complete lexer, code generator or CLI. The raw
inputs are byte classes, not Unicode display columns.

## Import ownership pilot

Run `KOVA=/absolute/path/to/kova python3 imports.py` to exercise the
production table operations on a test allocation with a typed pointer.
The probe interleaves 257 source bindings, lazy imports and test cases,
then appends 257 generated bindings and checks their order. It replaces
the slab lookup and reduces TestTodoCase to its index. The production
adapter mutates individual fields in place. The existing LSP cleanup
and caller-owned test manifest retain their original lifetimes.
