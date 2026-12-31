# Manager provider certificates

For each verification target, including a client selected with `--fn`, the
driver resolves reachable Manager operations from the frozen semantic graph.
The target owns an RFC 0064 package graph and evidence registry. The verifier
imports `stage1.verify.proof_encap` from the sealed dependency at `680b44516`.
Manager contracts grant no ambient allocation authority. The existing
`MemManager` sealing and provider authorization checks still apply.

## What the verifier accepts

1. `resolve_managers` builds descriptors from typed contracts, starting with
   providers that have no outstanding dependencies. It records cleanup plans,
   transfer checks and unsafe refinement gaps. Missing descriptors, ambiguous
   operations and cyclic provider dependencies fail closed.
2. Translation builds the S1 verification conditions for the target and its
   providers. Before solving, `prepare_managers` binds the proof mode, bounds,
   policy and trusted-premise receipts to the dependency digest. A predicted
   evidence digest identifies a claim. Only the solver path can attest it.
3. `discharge_managers` requires complete, proved outcomes for the fresh
   bundle, including provider entry consistency and postconditions. It checks
   the provider checklist, attests and inserts each provider, then attests
   the conditional client theorem. Only `is_accepted` on the RFC 0064
   decision permits consumption of the guarantee.

The verifier reports accepted operations in `manager_certificates` in
`kova verify --json`. Export-only runs issue no attestations. Receipt checks
rerun Manager discharge because unsigned receipts cannot establish authority. A failed, unknown or incomplete provider cannot certify a caller.

| Evidence | Contract use | Optimization |
| --- | --- | --- |
| Exact or unrestricted inductive Mode A | Accepted closure | Eligible after site checks |
| Bounded Mode A | Within proved bounds | Disabled |
| Reviewed primitive premise | Requires an approved policy and local refinement | Disabled |
| Unreviewed or propagated private premise, builtin assumption, revoked policy | Denied | Disabled |

Bounded loop proofs require a discharged unroll guard. The current translation
records the unroll limit in `max_steps` and zero in the other three finite
dimensions. RFC 0064 checks pages, generations, threads and steps together.
Direct integer input limits in `@requires` (for example `steps <= 12`)
on `pages`, `generations`, `threads` and `steps` specify required coverage.
The driver also accepts nonnegative minimums via `KOVA_VERIFY_MANAGER_PAGES`,
`KOVA_VERIFY_MANAGER_GENERATIONS`, `KOVA_VERIFY_MANAGER_THREADS` and
`KOVA_VERIFY_MANAGER_STEPS`. These demands cannot expand solver coverage.
`manager_tcb` records premise provenance
and dependent verification conditions even when the verifier rejects a premise.
Source annotations and cache bytes cannot supply review approval.

## Trusted review store

The operator supplies an absolute directory in `KOVA_MANAGER_REVIEW_STORE`
and independently pins the lowercase SHA-256 of `reviews.v1` in
`KOVA_MANAGER_REVIEW_SHA256`. The file starts with the line
`kova.manager.reviews.v1`. Each subsequent line contains one lowercase
64-digit `review_key`, a space and a human review identifier (1–128 ASCII
letters, digits, dots, hyphens or underscores). Every line ends in LF.
Duplicate keys and malformed records invalidate the file. The key in
`manager_tcb` binds the dependent VCs as well as the premise, site, policy,
implementation and target. Only the operator's pin confers trust. A reviewed
provider remains PREMISED and cannot lend its private premise to a caller.

## Identity and cache invalidation

The public contract digest covers typed predicates, ownership, transitions,
framing and logical imports. The client theorem traversal stops at provider
edges. S1 uses recursive contracts as modular summaries. For ordinary
calls it evaluates bodies, so the theorem also binds the resolved implementation
digest of each evaluated provider. Client evidence binds the theorem to the assumptions, context and
bounds. A private edit behind a modular summary can preserve both client digests while changing
the implementation and refinement evidence. The provider must be proved again.

Manager targets bypass ordinary function and solver cache hits. The proof
session persists a separate `kova.manager.proof.v1` record for each target.
The record contains the canonical client and provider certificates and an
ordered premise array. A warm `manager_cache_hits` count means a record
matched independent live attestations. Corrupt or obsolete local records are
replaced only after successful discharge. Receipts contain `manager_proofs`
and `manager_tcb` arrays. Missing or mismatched arrays invalidate replay. The final
function and verification-condition keys incorporate the live dependency
digest, including implementation, cleanup, policy, target, verification
semantics, bounds and expected provider evidence. Receipts bind this digest
too. Before solving a changed graph, the driver revokes the affected sites in
`VerifiedFactTable` and removes the corresponding optimization reports.
Publication requires the accepted function key and optimization permission.
Downstream plan and CBPIR cache management belongs to the query layer.

`manager_certificate_io` checks canonical RFC 0064 JSON against independently
resolved implementations and registry attestations. Matching one provider
does not establish the transitive closure. The client decision controls use.

| Decision | Cache action |
| --- | --- |
| Accepted | Retain |
| Suspended, including missing evidence or insufficient bounds | Retain the conditional theorem and withhold the guarantee |
| Changed contract or incompatible context | Regenerate |
| Invalid evidence or malformed wire data | Quarantine |
| Dependency cycle | Reject |

## Transfers

The handoff checker models reservation, armed cleanup, a transaction owner,
and commit or rollback. Pool moves require disjoint storage, and a permit
transfer must settle worker cleanup before accounting is released. The live HIR checker models exclusive integer cells. A pool
slot has a nonzero generation and no leases. Detach retires the generation.
Insertion starts with an uninitialized slot and publishes its initialized bit.
A scope permit must be accounted, released and then settled. The checker
forks traces at early errors, suspension and traps, using the enclosing cleanup
plans. An error after staging must clear the receiver while the source is
still live. Unsupported control flow, implicit drop and callbacks with
unmodeled ownership fail admission. These checks cover scalar authority
transitions only. They grant no authority over raw heap storage.

## Regression coverage

With the sealed dependency and its test in the build source tree, set
`KOVA_BIN` to the rebuilt compiler and put Z3 on `PATH`. Run from that tree.

```sh
"$KOVA_BIN" test tests/wave053/mgr_s2/certificates_test.kova --opt=0
python3 tests/wave053/mgr_s2/test_provider.py
python3 tests/wave053/mgr_s1/test_manager.py
"$KOVA_BIN" test tests/verify/rfc0064_proof_encap_test.kova --opt=0
```
