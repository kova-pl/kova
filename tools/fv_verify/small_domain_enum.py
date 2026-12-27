#!/usr/bin/env python3
"""Independent small-domain explicit state/edge enumerator and mutation oracle.

This module performs bounded Python BFS only. It intentionally does not import,
invoke, or reproduce any production compiler, Z3 runner, SMT encoder, or TLC
implementation. Bounded observations are never unbounded proofs.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import hashlib
import itertools
import json
from pathlib import Path
import sys
from typing import Callable


ROOT = Path(__file__).resolve().parents[2]
BASELINE_DIR = ROOT / "tests" / "fixtures" / "bmc_small_domain"
SCHEMA = "kova.bmc.small_domain.v1"
DISCLAIMER = "Bounded results are not unbounded proofs."
MUTATION_KINDS = ("missing_state_update", "missing_guard", "empty_initial_state_set")

State = tuple[int, ...]
Guard = Callable[[State], bool]
Update = Callable[[State], State]


class ValidationError(ValueError):
    """The reference model or an explicit transition is structurally invalid."""


class EnumerationError(RuntimeError):
    """A bounded explicit enumeration cannot proceed soundly."""


class OracleError(RuntimeError):
    """A requested mutation survived the differential oracle."""


@dataclass(frozen=True)
class Variable:
    id: str
    minimum: int
    maximum: int


@dataclass(frozen=True)
class Transition:
    id: str
    action: str
    guard: Guard
    update: Update
    guard_text: str
    update_text: str


@dataclass(frozen=True)
class SafetyProperty:
    id: str
    description: str
    allowed: Guard


@dataclass(frozen=True)
class WitnessProperty:
    id: str
    description: str
    target: Guard


@dataclass(frozen=True)
class Mutation:
    id: str
    kind: str
    target_transition: str | None = None


@dataclass(frozen=True)
class Model:
    name: str
    summary: str
    variables: tuple[Variable, ...]
    initial_states: tuple[State, ...]
    max_depth: int
    transitions: tuple[Transition, ...]
    safety_properties: tuple[SafetyProperty, ...]
    witness_properties: tuple[WitnessProperty, ...]
    mutations: tuple[Mutation, ...]


def _counter_model() -> Model:
    return Model(
        name="counter",
        summary="Bounded counter with guarded increment, decrement, and wrap-at-bound.",
        variables=(Variable("count", 0, 3),),
        initial_states=((0,),),
        max_depth=3,
        transitions=(
            Transition(
                "increment_guarded",
                "increment",
                lambda state: state[0] < 3,
                lambda state: (state[0] + 1,),
                "count < 3",
                "count := count + 1",
            ),
            Transition(
                "decrement_positive_guarded",
                "decrement",
                lambda state: state[0] > 0,
                lambda state: (state[0] - 1,),
                "count > 0",
                "count := count - 1",
            ),
            Transition(
                "reset_at_bound_guarded",
                "reset",
                lambda state: state[0] == 3,
                lambda state: (0,),
                "count == 3",
                "count := 0",
            ),
        ),
        safety_properties=(
            SafetyProperty("count_below_three", "count < 3", lambda state: state[0] < 3),
            SafetyProperty("count_nonnegative", "count >= 0", lambda state: state[0] >= 0),
        ),
        witness_properties=(
            WitnessProperty("bound_reachable", "count == 3", lambda state: state[0] == 3),
        ),
        mutations=(
            Mutation("missing_state_update:increment_guarded", "missing_state_update", "increment_guarded"),
            Mutation("missing_guard:reset_at_bound_guarded", "missing_guard", "reset_at_bound_guarded"),
            Mutation("empty_initial_state_set:counter", "empty_initial_state_set"),
        ),
    )


def _capacity_1_pool_model() -> Model:
    return Model(
        name="capacity_1_pool",
        summary="Capacity-1 resource pool with waiter enqueue, acquire, and release.",
        variables=(Variable("used", 0, 1), Variable("waiters", 0, 2)),
        initial_states=((0, 0),),
        max_depth=3,
        transitions=(
            Transition(
                "enqueue_guarded",
                "enqueue",
                lambda state: state[0] == 0 and state[1] < 1,
                lambda state: (0, state[1] + 1),
                "used == 0 && waiters < 1",
                "waiters := waiters + 1",
            ),
            Transition(
                "release_guarded",
                "release",
                lambda state: state[0] == 1,
                lambda state: (0, state[1]),
                "used == 1",
                "used := 0",
            ),
            Transition(
                "acquire_guarded",
                "acquire",
                lambda state: state[0] == 0 and state[1] > 0,
                lambda state: (1, state[1] - 1),
                "used == 0 && waiters > 0",
                "used := 1; waiters := waiters - 1",
            ),
        ),
        safety_properties=(
            SafetyProperty(
                "no_idle_waiter",
                "not (used == 0 && waiters > 0)",
                lambda state: not (state[0] == 0 and state[1] > 0),
            ),
            SafetyProperty(
                "capacity_bounds",
                "used <= 1 && waiters <= 2",
                lambda state: state[0] <= 1 and state[1] <= 2,
            ),
        ),
        witness_properties=(
            WitnessProperty(
                "acquired_without_waiter",
                "used == 1 && waiters == 0",
                lambda state: state[0] == 1 and state[1] == 0,
            ),
        ),
        mutations=(
            Mutation("missing_state_update:acquire_guarded", "missing_state_update", "acquire_guarded"),
            Mutation("missing_guard:release_guarded", "missing_guard", "release_guarded"),
            Mutation("empty_initial_state_set:capacity_1_pool", "empty_initial_state_set"),
        ),
    )


def _early_termination_graph_model() -> Model:
    return Model(
        name="early_termination_graph",
        summary="Transition graph distinguishing early exit from completed Phase-3 termination.",
        variables=(Variable("phase", 0, 3), Variable("done", 0, 1)),
        initial_states=((0, 0),),
        max_depth=3,
        transitions=(
            Transition(
                "early_exit_guarded",
                "early_exit",
                lambda state: state[1] == 0 and state[0] == 1,
                lambda state: (1, 1),
                "done == 0 && phase == 1",
                "done := 1",
            ),
            Transition(
                "advance_guarded",
                "advance",
                lambda state: state[1] == 0 and state[0] < 2,
                lambda state: (state[0] + 1, 0),
                "done == 0 && phase < 2",
                "phase := phase + 1",
            ),
            Transition(
                "finish_guarded",
                "finish",
                lambda state: state[1] == 0 and state[0] == 2,
                lambda state: (3, 1),
                "done == 0 && phase == 2",
                "phase := 3; done := 1",
            ),
            Transition(
                "reset_guarded",
                "reset",
                lambda state: state[1] == 1 and state[0] == 3,
                lambda state: (0, 0),
                "done == 1 && phase == 3",
                "phase := 0; done := 0",
            ),
        ),
        safety_properties=(
            SafetyProperty(
                "completion_barrier",
                "not (done == 1 && phase < 2)",
                lambda state: not (state[1] == 1 and state[0] < 2),
            ),
            SafetyProperty(
                "phase_bounds",
                "0 <= phase <= 3",
                lambda state: 0 <= state[0] <= 3,
            ),
        ),
        witness_properties=(
            WitnessProperty(
                "completed",
                "done == 1 && phase == 3",
                lambda state: state[1] == 1 and state[0] == 3,
            ),
        ),
        mutations=(
            Mutation("missing_state_update:early_exit_guarded", "missing_state_update", "early_exit_guarded"),
            Mutation("missing_guard:finish_guarded", "missing_guard", "finish_guarded"),
            Mutation("empty_initial_state_set:early_termination_graph", "empty_initial_state_set"),
        ),
    )


MODELS: dict[str, Model] = {
    model.name: model
    for model in (_counter_model(), _capacity_1_pool_model(), _early_termination_graph_model())
}
MODEL_NAMES = tuple(MODELS)


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n"


def _digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _validate_model(model: Model, *, allow_empty_initial: bool = False) -> None:
    if not model.name or model.max_depth < 0:
        raise ValidationError("model name must be nonempty and max_depth must be nonnegative")
    names = [variable.id for variable in model.variables]
    if not names or len(names) != len(set(names)):
        raise ValidationError(f"{model.name}: variables must have unique nonempty IDs")
    for variable in model.variables:
        if variable.minimum > variable.maximum:
            raise ValidationError(
                f"{model.name}: invalid bounds for {variable.id}: "
                f"{variable.minimum} > {variable.maximum}"
            )
    if not model.initial_states and not allow_empty_initial:
        raise ValidationError(f"{model.name}: reference models require a nonempty initial-state set")
    for state in model.initial_states:
        _validate_state(model, state, "initial state")
    transition_ids = [transition.id for transition in model.transitions]
    if len(transition_ids) != len(set(transition_ids)):
        raise ValidationError(f"{model.name}: transition IDs must be unique")
    domain_size = 1
    for variable in model.variables:
        domain_size *= variable.maximum - variable.minimum + 1
    if domain_size > 100_000:
        raise ValidationError(f"{model.name}: domain too large for explicit validation")
    for values in itertools.product(*(range(v.minimum, v.maximum + 1) for v in model.variables)):
        for transition in model.transitions:
            if transition.guard(values):
                _validate_state(
                    model,
                    transition.update(values),
                    f"transition {transition.id} target from {values}",
                )
    property_ids = [item.id for item in model.safety_properties + model.witness_properties]
    if len(property_ids) != len(set(property_ids)):
        raise ValidationError(f"{model.name}: property IDs must be unique")
    mutation_ids = [mutation.id for mutation in model.mutations]
    if len(mutation_ids) != len(set(mutation_ids)):
        raise ValidationError(f"{model.name}: mutation IDs must be unique")
    if {mutation.kind for mutation in model.mutations} != set(MUTATION_KINDS):
        raise ValidationError(f"{model.name}: one mutation of every supported kind is required")


def _validate_state(model: Model, state: State, context: str) -> None:
    if len(state) != len(model.variables):
        raise EnumerationError(f"{model.name}: {context}: expected {len(model.variables)} values")
    for variable, value in zip(model.variables, state):
        if not variable.minimum <= value <= variable.maximum:
            raise EnumerationError(
                f"{model.name}: {context}: {variable.id}={value} outside "
                f"[{variable.minimum}, {variable.maximum}]"
            )


def _state_json(model: Model, state: State) -> dict[str, int]:
    return {variable.id: value for variable, value in zip(model.variables, state)}


def _transition_json(model: Model, transition: Transition, source: State, target: State) -> dict[str, object]:
    return {
        "action": transition.action,
        "from": _state_json(model, source),
        "id": transition.id,
        "to": _state_json(model, target),
    }


def _edge_key(edge: dict[str, object]) -> str:
    return canonical_json(edge)


def _trace(model: Model, state: State, parents: dict[State, tuple[State, Transition]]) -> dict[str, object]:
    edges: list[dict[str, object]] = []
    states: list[dict[str, int]] = [_state_json(model, state)]
    cursor = state
    while cursor in parents:
        previous, transition = parents[cursor]
        edges.append(_transition_json(model, transition, previous, cursor))
        states.append(_state_json(model, previous))
        cursor = previous
    edges.reverse()
    states.reverse()
    return {
        "edge_count": len(edges),
        "edges": edges,
        "states": states,
    }


def enumerate_model(model: Model, *, allow_empty_initial: bool = False) -> dict[str, object]:
    """Return a deterministic bounded observation without solver or compiler calls."""
    _validate_model(model, allow_empty_initial=allow_empty_initial)
    initial = tuple(sorted(set(model.initial_states)))
    distances = {state: 0 for state in initial}
    parents: dict[State, tuple[State, Transition]] = {}
    depth_records: list[dict[str, object]] = []
    edge_count = 0

    for depth in range(model.max_depth + 1):
        frontier = sorted(state for state, distance in distances.items() if distance == depth)
        edges: list[dict[str, object]] = []
        if depth < model.max_depth:
            for source in frontier:
                for transition in model.transitions:
                    if not transition.guard(source):
                        continue
                    target = transition.update(source)
                    _validate_state(model, target, f"transition {transition.id} target")
                    edge = _transition_json(model, transition, source, target)
                    edges.append(edge)
                    if target not in distances:
                        distances[target] = depth + 1
                        parents[target] = (source, transition)
        edges.sort(key=_edge_key)
        edge_count += len(edges)
        reachable = sorted(state for state, distance in distances.items() if distance <= depth)
        depth_records.append(
            {
                "depth": depth,
                "edges": edges,
                "frontier_states": [_state_json(model, state) for state in frontier],
                "reachable_states": [_state_json(model, state) for state in reachable],
            }
        )

    safety_results: list[dict[str, object]] = []
    for property in model.safety_properties:
        failures = [(distances[state], state) for state in distances if not property.allowed(state)]
        if not failures:
            safety_results.append(
                {
                    "description": property.description,
                    "first_failure_depth": None,
                    "id": property.id,
                    "status": "safe_within_bound",
                    "trace": None,
                }
            )
            continue
        first_depth, first_state = min(failures, key=lambda item: (item[0], item[1]))
        safety_results.append(
            {
                "description": property.description,
                "first_failure_depth": first_depth,
                "id": property.id,
                "status": "violated",
                "trace": _trace(model, first_state, parents),
            }
        )

    witness_results: list[dict[str, object]] = []
    for property in model.witness_properties:
        targets = sorted(
            (distances[state], state) for state in distances if property.target(state)
        )
        if not targets:
            witness_results.append(
                {
                    "description": property.description,
                    "id": property.id,
                    "status": "not_reached_within_bound",
                    "trace": None,
                }
            )
            continue
        first_depth, first_state = targets[0]
        witness_results.append(
            {
                "description": property.description,
                "id": property.id,
                "status": "reachable",
                "trace": _trace(model, first_state, parents),
            }
        )

    return {
        "counts": {
            "edge_count": edge_count,
            "initial_state_count": len(initial),
            "reachable_state_count": len(distances),
        },
        "depths": depth_records,
        "initial_states": [_state_json(model, state) for state in initial],
        "model": model.name,
        "safety_properties": safety_results,
        "witness_properties": witness_results,
    }


def _contract(model: Model) -> dict[str, object]:
    return {
        "initial_states": [_state_json(model, state) for state in model.initial_states],
        "max_depth": model.max_depth,
        "mutations": [
            {
                "id": mutation.id,
                "kind": mutation.kind,
                "target_transition": mutation.target_transition,
            }
            for mutation in model.mutations
        ],
        "name": model.name,
        "safety_properties": [
            {"description": item.description, "id": item.id}
            for item in model.safety_properties
        ],
        "summary": model.summary,
        "transitions": [
            {
                "action": transition.action,
                "guard": transition.guard_text,
                "id": transition.id,
                "update": transition.update_text,
            }
            for transition in model.transitions
        ],
        "variables": [
            {"id": variable.id, "max": variable.maximum, "min": variable.minimum}
            for variable in model.variables
        ],
        "witness_properties": [
            {"description": item.description, "id": item.id}
            for item in model.witness_properties
        ],
    }


def apply_mutation(model: Model, mutation: Mutation) -> Model:
    if mutation.kind == "empty_initial_state_set":
        return replace(model, initial_states=())
    target = next(
        (transition for transition in model.transitions if transition.id == mutation.target_transition),
        None,
    )
    if target is None:
        raise ValidationError(f"{model.name}: unknown mutation target {mutation.target_transition}")
    if mutation.kind == "missing_guard":
        replacement = replace(target, guard=lambda _state: True, guard_text="true (guard removed)")
    elif mutation.kind == "missing_state_update":
        replacement = replace(
            target,
            update=lambda state: state,
            update_text="no-op (state update removed)",
        )
    else:
        raise ValidationError(f"unsupported mutation kind: {mutation.kind}")
    transitions = tuple(
        replacement if transition.id == target.id else transition
        for transition in model.transitions
    )
    return replace(model, transitions=transitions)


def _differences(left: object, right: object, path: str = "$", found: list[str] | None = None, limit: int = 12) -> list[str]:
    if found is None:
        found = []
    if len(found) >= limit:
        return found
    if type(left) is not type(right):
        found.append(f"{path}: type {type(left).__name__} != {type(right).__name__}")
        return found
    if isinstance(left, dict):
        left_keys = set(left)
        right_keys = set(right)
        for key in sorted(left_keys - right_keys):
            found.append(f"{path}.{key}: missing from mutant")
            if len(found) >= limit:
                return found
        for key in sorted(right_keys - left_keys):
            found.append(f"{path}.{key}: unexpected in mutant")
            if len(found) >= limit:
                return found
        for key in sorted(left_keys & right_keys):
            _differences(left[key], right[key], f"{path}.{key}", found, limit)
            if len(found) >= limit:
                return found
        return found
    if isinstance(left, list):
        if len(left) != len(right):
            found.append(f"{path}: length {len(left)} != {len(right)}")
        for index, (left_item, right_item) in enumerate(zip(left, right)):
            _differences(left_item, right_item, f"{path}[{index}]", found, limit)
            if len(found) >= limit:
                return found
        return found
    if left != right:
        found.append(f"{path}: {left!r} != {right!r}")
    return found


def _mutation_evidence(model: Model, baseline: dict[str, object], mutation: Mutation) -> dict[str, object]:
    mutant_model = apply_mutation(model, mutation)
    try:
        mutant_observation = enumerate_model(mutant_model, allow_empty_initial=True)
    except EnumerationError as exc:
        raise OracleError(
            f"{model.name}/{mutation.id}: mutated model could not be enumerated: {exc}"
        ) from exc
    differences = _differences(baseline, mutant_observation)
    if not differences:
        raise OracleError(f"{model.name}/{mutation.id}: mutation survived the differential oracle")
    return {
        "baseline_counts": baseline["counts"],
        "baseline_sha256": _digest(baseline),
        "difference_paths": differences,
        "id": mutation.id,
        "killed": True,
        "kind": mutation.kind,
        "mutant_counts": mutant_observation["counts"],
        "mutant_sha256": _digest(mutant_observation),
        "target_transition": mutation.target_transition,
    }


def build_document(model: Model) -> dict[str, object]:
    observation = enumerate_model(model)
    mutation_kills = [
        _mutation_evidence(model, observation, mutation)
        for mutation in model.mutations
    ]
    return {
        "check": {
            "disclaimer": DISCLAIMER,
            "is_unbounded_proof": False,
            "kind": "explicit_bounded_enumeration",
            "max_depth": model.max_depth,
            "proof_scope": "bounded_only",
            "solver": "none",
        },
        "model": _contract(model),
        "mutation_kills": mutation_kills,
        "observation": observation,
        "schema": SCHEMA,
    }


def baseline_path(model_name: str) -> Path:
    return BASELINE_DIR / f"{model_name}.json"


def check_baselines(directory: Path = BASELINE_DIR) -> list[str]:
    mismatches: list[str] = []
    for name, model in MODELS.items():
        path = directory / f"{name}.json"
        if not path.is_file():
            mismatches.append(f"{name}: missing {path}")
            continue
        expected = json.loads(path.read_text(encoding="utf-8"))
        actual = build_document(model)
        if actual != expected:
            differences = _differences(expected, actual)
            mismatches.append(f"{name}: frozen baseline mismatch: {differences}")
    return mismatches


def freeze_baselines(directory: Path = BASELINE_DIR) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for name, model in MODELS.items():
        content = canonical_json(build_document(model)).encode("utf-8")
        (directory / f"{name}.json").write_bytes(content)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    check = commands.add_parser("check", help="recompute and compare all frozen baselines")
    check.add_argument("--baseline-dir", type=Path, default=BASELINE_DIR)

    freeze = commands.add_parser("freeze", help="deterministically rewrite all frozen baselines")
    freeze.add_argument("--baseline-dir", type=Path, default=BASELINE_DIR)

    emit = commands.add_parser("emit", help="emit one canonical baseline document")
    emit.add_argument("model", choices=MODEL_NAMES)

    kills = commands.add_parser("kill-report", help="print the mutation-kill evidence")
    kills.add_argument("model", choices=MODEL_NAMES)

    args = parser.parse_args(argv)
    try:
        if args.command == "check":
            mismatches = check_baselines(args.baseline_dir)
            if mismatches:
                for mismatch in mismatches:
                    print(mismatch, file=sys.stderr)
                return 1
            print(f"checked {len(MODELS)} baselines: {len(MODELS)}/{len(MODELS)} match (100%)")
            return 0
        if args.command == "freeze":
            freeze_baselines(args.baseline_dir)
            print(f"froze {len(MODELS)} baselines in {args.baseline_dir}")
            return 0
        if args.command == "emit":
            sys.stdout.buffer.write(canonical_json(build_document(MODELS[args.model])).encode("utf-8"))
            return 0
        if args.command == "kill-report":
            document = build_document(MODELS[args.model])
            print(canonical_json(document["mutation_kills"]), end="")
            return 0
    except (OSError, UnicodeError, ValidationError, OracleError, json.JSONDecodeError) as exc:
        print(f"small-domain enumeration failed: {exc}", file=sys.stderr)
        return 1
    raise AssertionError(f"unhandled command: {args.command}")


if __name__ == "__main__":
    sys.exit(main())
