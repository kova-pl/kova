"""Bounded evidence is compared to fresh runs only, never a proof cache hit."""
import hashlib
import json

from .bmc_model import canonicalize


def encode(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encode(value).encode("utf-8")).hexdigest()


def receipt(schedule, depth, results, *, solver, environment, assumptions, dependencies):
    context = dict(backend="z3-bmc", version=1, requested_depth=depth,
                   model=digest(canonicalize(schedule.model)), inputs=digest(schedule.inputs),
                   targets={k: sorted(v) for k, v in schedule.targets.items()},
                   solver=solver, environment=environment, assumptions=assumptions,
                   dependencies=dependencies)
    rows = []
    complete = (bool(schedule.targets) and results.keys() == schedule.targets.keys()
                and type(depth) is int and 0 <= depth <= schedule.model["check"]["max_steps"]
                and bool(solver and environment and dependencies))
    for goal in sorted(schedule.targets):
        result = results.get(goal, {})
        done = result.get("completed_depth")
        empty = result.get("empty_frontier")
        covered = (result.get("status") == "bounded_safe" and type(done) is int
                   and 0 <= done <= depth and "path" not in result
                   and ((done == depth and empty is None)
                        or (type(empty) is int and done + 1 == empty <= depth)))
        complete = complete and covered
        rows.append(dict(goal=goal, requested_depth=depth, completed_depth=done,
                         empty_frontier=empty, covered=covered, status=result.get("status", "missing")))
    return dict(schema="kova.bmc.receipt.v1", proof_scope="bounded_only", proved=False,
                may_eliminate_checks=False, context=context, coverage=rows,
                status="bounded_safe" if complete else "incomplete",
                cache_key=digest([context, rows]))


def matches(previous, fresh):
    return (fresh.get("schema") == "kova.bmc.receipt.v1" and fresh.get("status") == "bounded_safe"
            and fresh.get("proved") is False and fresh.get("may_eliminate_checks") is False
            and bool(fresh.get("coverage")) and all(r["covered"] for r in fresh["coverage"])
            and encode(previous) == encode(fresh))
