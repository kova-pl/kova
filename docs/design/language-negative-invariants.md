# Kova language negative invariants

The CEO ratified these four permanent prohibitions by a 2–0 decision. Language proposals, compiler implementations, standard-library APIs, and tooling must preserve them. A verification acknowledgement can approve a specific source change within these rules. It cannot waive a prohibition.

## 1. Trait implementations are exhaustive

Trait default method bodies are prohibited. A trait declares its required methods, and each implementation provides every required method body. The compiler reports `E0723` for a missing method and rejects `@explicit` as a trait annotation. Shared behavior belongs in separately declared functions that implementations call explicitly. [Missing-method conformance case](../../tests/stage1_conformance/core_i6_neg_missing_method.kova)

## 2. Behavioral specifications are pure Kova

An external YAML behavioral specification DSL is prohibited. Write the behavioral oracle as a pure Kova `spec_*` predicate and exercise it from `@test` functions. The predicate expresses the full outcome contract, including tie-breaks and boundary inputs. The FV-T3 target walk specifies distance, signed-value order, and stable input order, and covers the full signed span beginning at `i64.MIN`. [FV-T3 and expected-failure conformance case](../../tests/conformance/spec_ratchet_e1905_p0.kova)

A pending contract test may state its reason with `@test("name", todo: "reason")`. The runner executes it in an isolated subprocess. A failing case is reported as `TODO/XFAIL`, and a passing case fails the run with `E0810` until `todo:` is removed. Production has no `@todo` annotation. The production placeholder is the diverging `std.todo(...) -> !` call.

## 3. Parameter declarations stay free of hand-written 4D annotations

Hand-written four-dimensional parameter annotations are prohibited. Parameter declarations express the callable contract through normal types, ownership, and capability signatures. Compiler analysis derives any additional per-parameter facts it needs. Tooling must preserve this rule for generated declarations and public interfaces.

## 4. The runtime owns scheduler selection

User-pluggable `pick_next` hooks and equivalent scheduler policy interfaces are prohibited. The runtime owns task selection and its fairness, progress, and locality invariants. Fixed lanes, when used, remain governed by runtime policy. Applications express admission and backpressure through explicit capabilities and bounded work. [Fixed scheduler lanes RFC](../rfcs/fixed_scheduler_lanes_research.md)

## Authority and representation

Private fields protect the representation and invariants of a pure-value struct. Constructors and operations can validate its contents, and ordinary value copies preserve the value semantics. A pure value conveys no resource authority by virtue of having private fields. [Qualified package imports and private fields](../architecture/qualified-package-imports.md)

An `@unique` linear resource carries authority to act on a resource. It originates at an authorized issuer, transfers by move, and is released or consumed according to its ownership contract. An application that needs authority receives the capability explicitly. Copying identifiers or constructing matching value fields cannot mint that authority.

## Verification changes

`kova check --ci-governance [--base-ref <ref>]` compares source verification with the base revision. It reports `E1905` for removed or renamed tests, narrowed `@cfg` test coverage, green tests reclassified as TODO, lost contract predicates (including on deleted declarations), and net increases in escape hatches. Both `@test` functions and quoted `test` blocks are covered. Each base test variant must have a current variant with the same or fewer target predicates. Adding a new TODO test and graduating a TODO test to green are permitted. The ratchet recognizes preserved contract predicates and added conjunctions. Other predicate rewrites require review because arbitrary implication is outside the source check.

An approving human can add a fresh `// @governance-ack: <approver and reason>` comment to the changed source file. The acknowledgement applies to regressions in that file for the reviewed revision comparison. For a deleted file, use the existing trusted acknowledgement evidence with the file path as its scope. The trusted digest covers the tracked diff. Untracked replacements, including ignored files at deleted paths, require their own review. A trusted acknowledgement for aggregate escape counts requires the tracked diff to cover every compared source. A comment already present in the base does not authorize another change.
