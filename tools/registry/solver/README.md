# Kova Registry Dependency Solver

`tools/registry/solver/` is a deterministic, dependency-free resolver for
`kova.registry.index/v1` snapshots. It consumes the strict
`tools/registry/index_format` model and SemVer implementation and performs no
network or filesystem access from the library API.

The shared index codec also accepts legacy `kovar.registry.index/v1` documents;
resolve them through the same entry points.

The resolver prefers the highest compatible published version, skips yanked
versions unless they are pinned, locked, or explicitly allowed, and emits a
stable PubGrub-style incompatibility chain when no solution exists. Package,
version, dependency, source, and candidate order never affect the selected
versions or the rendered conflict explanation.

## Python API

Add the repository root to `sys.path`, then:

```python
from pathlib import Path

from tools.registry.index_format import parse_snapshot
from tools.registry.solver import solve

snapshot = parse_snapshot(Path("index.json").read_bytes())
resolution = solve(
    snapshot,
    {"http_client": "^1.4", "json_core": ">=2,<3"},
    pinned={"json_core": "2.1.0"},
    locked={"http_client": "1.4.3"},
)

assert resolution["json_core"] == "2.1.0"
assert resolution.versions == dict(resolution)
assert not resolution.render().endswith("\n")
```

The primary entry points are:

- `solve(snapshot, requirements, **options) -> Resolution`
- `Solver(snapshot, **options).solve(requirements)`
- `resolve` and `solve_snapshot`, aliases of `solve`
- `PubGrubSolver` and `RegistrySolver`, aliases of `Solver`

`Resolution` implements `Mapping[str, str]` where each value is the selected
version. It also exposes sorted `selections`, `packages`, `versions`, and
`features` views, plus `to_json()` and `render()` for canonical text output.
Each `Selection` retains the original `PackageRecord` and the sorted union of
features requested for that package.

## Resolution algorithm

Root requirements are incompatibilities that force their target ranges.
Choosing a package version adds one incompatibility for each active
dependency, immediately narrowing the depended-on package's finite version
domain. Decisions always try the most-preferred compatible version first.

At a dead end, the solver records the conflicting incompatibility and the
decision provenance that led to it. Alternatives are retried only when they can
affect that conflict. If every candidate is exhausted, the nodes are linked
into a deterministic derivation tree with requirement leaves, decision nodes,
and a terminal no-version, missing-package, yanked-only, or cycle cause.

## Root requirements

`requirements` accepts:

- a mapping from package name to a requirement string;
- a mapping to `{"requirement": "...", "features": ["..."]}`;
- a mapping to an index-format `Dependency`, `PackageRequest`, `Selection`, or
  `PackageRecord` (the latter two mean an exact version);
- an iterable of `Dependency`, `PackageRequest`, `(name, requirement)` pairs,
  or `name@requirement` strings;
- a single `Dependency`, `PackageRequest`, or `name@requirement` string.

`PackageRequest(name, requirement="*", features=())` is the simplest explicit
constructor. Requirement syntax and normalization are owned by
`index_format.VersionRequirement`.

## Selection policy

- Candidate versions are ordered by SemVer precedence, with build metadata as
  the deterministic final tie-break.
- Requirement comparators use SemVer precedence directly. Build metadata is
  ignored by ordinary comparisons and must match when a requirement names it
  explicitly.
- A pin is an exact, mandatory constraint. A pinned yanked version is allowed.
- A lock is a preference, not a hard constraint. A locked yanked version is
  allowed, but an incompatible or unpublished lock falls back to normal
  selection.
- `allow_yanked=True` allows every yanked version. A package name allows all of
  that package's yanked versions. `name@version` and `(name, version)` allow
  one exact version. A mapping or iterable of those forms is accepted.
- Allowed yanked versions are fallback candidates after compatible non-yanked
  versions. Pins and locks are the explicit exceptions that may select a
  yanked version ahead of a non-yanked one.
- An exact requirement alone does not allow a yanked version.
- Feature requests are additive and their sorted union is recorded for the
  selected package. The snapshot format does not carry feature definitions, so
  feature activation cannot add or remove dependencies.
- `dependency_groups=("normal",)` is the default. `dev` and `build` can be
  included with the `dependency_groups`, `include_dev`, or `include_build`
  options.
- Dependency cycles are rejected by default. `allow_cycles=True` permits a
  consistent cycle and returns the selected graph.

`max_steps` bounds exponential searches and defaults to `100000`. Exceeding it
raises `SolverLimitError` rather than looping indefinitely.

## Failures

Malformed snapshots raise `InvalidSnapshotError`. Malformed requirements,
pins, locks, features, or options raise `InvalidRequestError`. Resolution
failures derive from `SolveError`:

- `UnsatisfiableError` carries `.explanation`, `.conflict`, and
  `.incompatibilities`;
- `MissingPackageError` identifies a required package or pinned version that is
  not published;
- `DependencyCycleError` identifies a cycle that blocks every candidate.

`str(error)` is the canonical explanation. `error.explanation.render()` adds a
final newline, while `error.explanation.to_mapping()` exposes the structured
incompatibility tree. The tree includes requirement leaves and decision nodes;
the same snapshot always produces byte-identical text.

## CLI

```bash
python3 -B -m tools.registry.solver index.json \
  --require 'app=^1.0' \
  --lock 'shared=2.1.0' \
  --pin 'runtime=1.4.3' \
  --features 'app=cli,tls' \
  --format text
```

Use `--require`, `--pin`, `--lock`, `--allow-yanked`, and `--features` more
than once as needed. `--format json` emits canonical JSON, `-o` writes to a
file, and `-` reads a JSON or NDJSON snapshot from stdin. Resolution failures
exit with status `1` and print the explanation to stderr.

## Acceptance gate

```bash
tests/dwu/053/run_tests.sh
```

The suite covers diamonds, backtracking, locked and yanked versions, feature
unions, cycle and missing-package failures, shuffled snapshot input, canonical
index-format round-trips, and byte-identical selections and conflict
explanations. It uses only the Python standard library, writes temporary files
outside the worktree, and runs with bytecode generation disabled.
