# Kovar package authority

This Python 3.10+ module implements the Kovar v0.5.0 authority contract using the standard library. It accepts a resolved graph as JSON or a root `kovar.mod` and its resolved dependency manifests. Each manifest can use the JSON representation or the Keel record literal shown in the contract. [Authority contract](../../contracts/authority/README.md)

## Standalone commands

Run these from the repository root.

```sh
python3 -B compiler/package-authority audit \
  --graph contracts/authority/fixtures/dependency_graph.json

python3 -B compiler/package-authority check \
  --graph contracts/authority/fixtures/dependency_graph.json \
  --grant contracts/authority/fixtures/host_grant.json --boundary native_ui

python3 -B compiler/package-authority ceiling \
  --grant contracts/authority/fixtures/host_grant.json --boundary browser_vfs
```

For manifest inputs, replace `--graph GRAPH` with `--manifest ROOT` and one `--dependency FILE` per resolved package. The checker visits reachable dependencies in alias order and reports every package's direct requirements, subtree closure, and declared domains. Provenance identifies the packages that directly declared each normalized atom.

Use `authorize --manifest FILE --grant GRANT --request REQUEST` for a concrete request and `delegate --parent GRANT --requested GRANT --boundary BOUNDARY` to check a proposed delegation. Each command writes canonical JSON on stdout. Exit status 0 indicates success. Exit status 1 indicates a denial or failed check with the corresponding record. Invalid inputs and graph errors produce a diagnostic on stderr and exit status 2.

## Library entry points

Add `compiler/package-authority` to the Python import path and import `package_authority`.

- `manifest_from_file`, `graph_from_file`, `graph_from_manifests`, and `grant_from_file` load local inputs. File readers enforce the interchange shape. In-memory `from_dict` methods support the executable reference's normalized input forms by default and accept `strict=True` for schema-shaped inputs.
- `audit_package_graph` computes the transitive report. `compile_check` returns the report, structured build issues, and the audit event stream for the selected grant and boundary.
- `evaluate_request` validates a concrete request against the supplied manifest and grant. Hosts supply the trusted package identity and boundary. Pass a shared `AuditLog` to sequence events across requests. Policy messages and identifiers are public audit metadata supplied by the host.
- `capability_set_subset(parent, child)` checks scoped coverage. `delegate_grant` checks boundary attenuation and parent denies, then returns the effective `Grant` on success.
- `runtime_ceiling(grant, boundary)` sets each runtime bit when at least one concrete resource remains authorized for that action at the boundary. The mapper accounts for the union of relevant denies. Each runtime operation still requires the scoped authorization decision.

Run the contract and differential checks with `bash tests/v2/156/run_tests.sh`.
