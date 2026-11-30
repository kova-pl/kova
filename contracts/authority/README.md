# Kovar authority contract

Status: v0.5.0 reference contract. This directory is standalone: it defines the
authority model and executable fixtures without changing the compiler or
runtime outside `contracts/authority/`.

The contract unifies `fs`, `net`, `proc`, and `env` authority for:

- static `kovar.mod` requirements;
- host runtime grants;
- scoped attenuation and delegation;
- explicit, structured denials;
- `kovar test` over MCP, WASI host imports, native UI brokers, and browser VFS.

The JSON schemas are normative for the interchange representation. The Keel
literal form is illustrated in
[`examples/workspace_app.kovar.mod`](examples/workspace_app.kovar.mod).
[`authority.py`](authority.py) is the executable reference evaluator and
[`verify.py`](verify.py) is its deterministic conformance suite.
Schemas use checkout-relative `$ref` targets (and no absolute `$id`) so they
resolve offline without fetching `keel.dev`.

## One capability model

Every operation is normalized to one capability atom:

```text
Capability = (domain, action, scoped-resource)
```

| Domain | Actions | Scoped resource |
| --- | --- | --- |
| `fs` | `read`, `write` | absolute path, or a terminal `/**` subtree |
| `net` | `connect`, `listen`, `resolve` | host / CIDR with a required port for `connect` and `listen` |
| `proc` | `spawn` | bare program name, absolute path, or `/path/**` |
| `env` | `read` | case-sensitive key, `*`, or a prefix ending in `*` |

Actions are atomic. In particular, `fs.write` does not imply `fs.read`, and
`net.listen` is not implied by `net.connect`.

The resource syntax is deliberately small so subset checking is deterministic
and fail-closed:

- FS patterns are canonical absolute POSIX paths. Only one terminal `/**`
  wildcard is accepted; `.`, `..`, empty segments, embedded `*`, and backslashes
  are rejected. `/workspace/**` covers `/workspace/src/**`, but not
  `/etc/passwd`.
- A DNS host pattern is exact, `*`, or a single-label `*.example.com` wildcard.
  A wildcard does not cover the apex domain or deeper wildcard patterns.
- CIDRs use the Python `ipaddress` canonical form. A host IP literal is covered
  by a CIDR only when the address is in that network. The `*` host selector
  covers both IPv4 and IPv6 CIDRs at the same port.
- `proc` never performs PATH resolution during authorization. A grant for
  `/usr/bin/**` does not cover `/bin/sh`; a bare grant such as `git` covers only
  the same bare name.
- Environment keys are case-sensitive. `IMAGE_*` covers `IMAGE_TAG` and
  `IMAGE_*`, but not `HOME`.

The effective authority is always an allow-set minus explicit denies. A deny
intersects both concrete requests and broad requirements; it is never bypassed
by a wider allow. At the same port, `*` intersects every CIDR. A single-label
host wildcard intersects an IPv4 CIDR if an address in that CIDR matches the
wildcard's suffix, as `203.0.113.7` matches `*.0.113.7`.

## `kovar.mod` declarations

Each package declares only its direct scoped requirements. The `capabilities`
array is the package's transitive domain closure and is checked against its
dependency subtree.

```keel
.{
    schema: "kovar.mod/v1",
    name: "workspace_app",
    version: "0.5.0",
    capabilities: [.fs, .net, .proc, .env],
    requires: .{
        fs: [.{ actions: [.read], paths: ["/workspace/src/**"] },],
        net: [.{
            actions: [.connect],
            hosts: ["api.kavar.dev"],
            ports: [443],
        },],
    },
    deps: .{
        codec: .{ package: "image_codec", version: "1.2.0" },
        helper: .{ package: "build_helper", version: "0.3.0" },
    },
}
```

Rules:

1. `requires` contains direct requirements only. It is never a place to
   silently inherit a dependency's scopes.
2. `capabilities` must exactly equal the union of the package's direct domains
   and the transitive domains of all reachable dependencies.
3. A dependency's finer-grained requirements remain part of the aggregate
   scoped set; ancestor manifests do not have to repeat path/host selectors.
4. Unknown domains, actions, scope fields, duplicate actions, dependency
   cycles, missing dependency nodes, and mismatched resolved dependency
   versions are hard errors.
5. `ffi` and `unsafe` are outside this authority model. They remain separate
   compiler/supply-chain capabilities and must not be conflated with host
   authority.

The machine-readable schema is
[`kovar.mod.schema.json`](kovar.mod.schema.json).

## Transitive aggregation: `kovar audit` and compile check

`audit_package_graph()` performs a deterministic post-order traversal:

```text
subtree(pkg) = direct_requirements(pkg)
             ∪ subtree(dep) for every dep in sorted(pkg.deps)
```

It returns:

- the topological package order, dependencies before consumers;
- per-package direct and aggregate domains;
- per-package direct and subtree capabilities;
- the root's aggregate capability and domain set;
- provenance rows naming the packages that declared each capability;
- `capability_aggregation_mismatch` diagnostics for every package whose
  `capabilities` tags differ from its transitive domain closure.

`compile_check()` then checks the aggregate scoped closure against one host
grant and one execution boundary. It fails on aggregation mismatch, unsupported
boundary actions, explicit denies intersecting a required scope, or missing host
coverage. `keel check`/`kovar check` should expose these as build errors;
`kovar audit` should emit the same report as structured JSON.

The reference graph in
[`fixtures/dependency_graph.json`](fixtures/dependency_graph.json) has a
grandchild (`pixel_core`) whose FS requirement is aggregated through
`image_codec` into `workspace_app`.

## Host grants and decision order

A host grant is the runtime ceiling. It also names the boundaries at which it
is valid; the same allow-list never applies at a boundary the grant did not
list.

```json
{
  "schema": "kovar.authority.grant/v1",
  "id": "reference-host",
  "boundaries": ["mcp_test", "wasi", "native_ui", "browser_vfs"],
  "allow": {
    "fs": [{"actions": ["read"], "paths": ["/workspace/**"]}],
    "env": [{"actions": ["read"], "keys": ["HOME", "CI"]}]
  },
  "deny": [
    {
      "id": "fs-secrets",
      "domain": "fs",
      "actions": ["read"],
      "paths": ["/workspace/secrets/**"],
      "reason": {
        "code": "explicit_denial",
        "message": "workspace secrets are never visible"
      }
    }
  ]
}
```

Every request is evaluated in this order:

1. **Static declaration**: the requesting package's own `requires` must cover
   the concrete operation.
2. **Boundary support**: the action must exist at that execution boundary.
3. **Explicit deny**: a matching deny always wins over any allow.
4. **Host coverage**: at least one allow must cover the action and resource.

The result contains `allowed`, the normalized capability, optional `grant_id`
and `deny_id`, a structured reason, and one audit event.

Stable denial codes:

| Code | Category | Meaning |
| --- | --- | --- |
| `static_requirement_missing` | `static` | `kovar.mod` did not declare this operation |
| `host_grant_missing` | `grant` | no grant for the boundary/domain |
| `action_not_granted` | `grant` | scope exists but the action does not |
| `scope_not_granted` | `grant` | action exists but the resource is outside the grant |
| `explicit_denial` | `policy` | a host deny matched |
| `sensitive_resource` | `policy` | a host deny matched a sensitive-resource rule |
| `host_policy` | `policy` | a host-specific policy denied the operation |
| `delegation_escalation` | `delegation` | requested authority exceeds the parent |
| `boundary_unavailable` | `boundary` | the boundary cannot express the operation |

## Attenuation and delegation

Attenuation is the subset operation:

```text
child ≤ parent  ⇔  ∀ c ∈ child.allow, ∃ p ∈ parent.allow : p covers c
```

Delegation applies exactly that relation to a child grant. It additionally
requires the child's claimed boundaries to be a subset of the parent's
boundaries. Therefore a delegate can:

- remove actions;
- replace a subtree/host/key pattern with a narrower one;
- add its own denies;
- reduce the boundary set.

It cannot add actions, widen resources, add boundaries, or reacquire any
capability intersected by a parent deny at any boundary retained by the child.
The effective grant inherits parent denies only at retained boundaries and
includes the child's own denies. The reference evaluator
reports `delegation_escalation` or `explicit_denial`; it never returns a
widened effective grant.

## Execution boundaries

The same evaluator and decision record are used at every boundary. Only the
adapter and the boundary support ceiling differ.

| Boundary | Adapter | Supported domains |
| --- | --- | --- |
| `mcp_test` | `kovar test` test profile over MCP. The daemon attaches package identity and test grants before dispatch; client-supplied claims are never authoritative. | `fs`, `net`, `proc`, `env` |
| `wasi` | WASI Preview 2 host imports. Preopens and mounted directories are FS scopes; sockets use the `net` scopes; env is a frozen snapshot; process spawn has no portable host import. | `fs`, `net`, `env` |
| `native_ui` | Native UI broker (MCP/WebMCP/AppIntents bridge). UI-level confirmation policy is additional to authority; the broker still calls the same evaluator before touching the OS. | `fs`, `net`, `proc`, `env` |
| `browser_vfs` | Browser VFS backend. FS paths are virtual mount paths such as `/workspace/...`; network goes through the fetch/WebSocket broker; env is an injected snapshot; process spawn and listening sockets do not exist. | `fs`, `net` (`connect`/`resolve`), `env` |

Consequences:

- A browser VFS request never falls through to ambient browser filesystem or
  origin privileges.
- A WASI package that declares `proc` still receives
  `boundary_unavailable`; compilation for that target must fail earlier.
- A native UI broker cannot widen authority because a human confirmed an
  action. Confirmation can only allow an operation already inside the
  authority ceiling.
- `kovar test` does not become a privilege escalation path: test fixtures get
  the same scoped checks and the same denial reasons as production.

### Mapping to the current runtime ceiling

The existing runtime bitmask is the fast-path aggregate. Scoped selectors add
the broker/evaluator decision in front of it:

| Contract capability | Runtime bit |
| --- | --- |
| `fs.read` | `KEEL_CAP_FS_READ` |
| `fs.write` | `KEEL_CAP_FS_WRITE` |
| `net.connect`, `net.resolve` | `KEEL_CAP_NET_EGRESS` (plus the current egress allow-list slot) |
| `net.listen` | `KEEL_CAP_NET_LISTEN` |
| `proc.spawn` | `KEEL_CAP_SPAWN` |
| `env.read` | `KEEL_CAP_ENV` |

The scoped evaluator is authoritative; the runtime bits remain a defense-in-depth
check and must never be broader than the effective scoped grant.

## Audit records

Audit events are deterministic JSON. `sequence` starts at zero within an
evaluation run and increments in decision order. The core event intentionally
has no timestamp and no request payload; hosts may correlate it with their own
wall clock and trace IDs.

```json
{
  "schema": "kovar.authority.audit/v1",
  "sequence": 3,
  "kind": "authorization",
  "decision": "deny",
  "boundary": "wasi",
  "package": "build_helper",
  "capability": {
    "domain": "proc",
    "action": "spawn",
    "resource": {"type": "program", "program": "/usr/bin/git"}
  },
  "reason": {
    "code": "boundary_unavailable",
    "category": "boundary",
    "message": "proc.spawn is unavailable at the wasi boundary",
    "details": {"boundary": "wasi"}
  },
  "grant_id": "reference-host",
  "deny_id": null
}
```

Denial details must not echo secret values, environment values, file contents,
or process arguments. They may name package, domain, action, normalized
resource, boundary, grant ID, deny ID, and stable policy details.

Schemas:

- [`grant.schema.json`](grant.schema.json)
- [`request.schema.json`](request.schema.json)
- [`decision.schema.json`](decision.schema.json)
- [`audit-event.schema.json`](audit-event.schema.json)
- [`capability-map.schema.json`](capability-map.schema.json)

## Verification

```sh
python3 contracts/authority/verify.py
```

With Python's `jsonschema` package installed, run the Draft 2020-12 schema
tests:

```sh
python3 -m unittest discover -s contracts/authority -v
```

The suite proves:

- transitive aggregation through a grandchild dependency;
- exact coarse-domain closure checks and cycle/missing-dependency rejection;
- successful `fs`, `net`, `proc`, and `env` requests at every boundary that
  supports them;
- no ambient authority at `mcp_test`, `wasi`, `native_ui`, or `browser_vfs`;
- explicit denials overriding broad grants;
- `static_requirement_missing`, `host_grant_missing`,
  `action_not_granted`, `scope_not_granted`, `explicit_denial`, and
  `boundary_unavailable`;
- narrowing and six escalation/reacquisition attempts across all four domains;
- child-denial composition and parent-deny non-reacquisition on every retained
  boundary;
- boundary-scoped grants, wildcard/CIDR deny overlap, and concrete-root
  wildcard rejection;
- resolved dependency-version edge validation;
- stable decision/audit serialization across repeated runs.

Fixtures:

- [`fixtures/dependency_graph.json`](fixtures/dependency_graph.json)
- [`fixtures/probe_manifest.json`](fixtures/probe_manifest.json)
- [`fixtures/host_grant.json`](fixtures/host_grant.json)
- [`fixtures/requests.json`](fixtures/requests.json)
- [`fixtures/delegation.json`](fixtures/delegation.json)

## Non-goals

- This directory does not implement an OS sandbox. It defines the decision
  contract that native, WASI, MCP, and browser adapters must call.
- It does not replace `ffi`/`unsafe` supply-chain auditing.
- It does not define UI confirmation policy; native UI confirmation is an
  additional gate after authority.
- It does not use ambient environment variables, network access, process
  spawning, or temporary files in verification.
