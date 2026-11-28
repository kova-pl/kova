"""Order-independence and byte-for-byte determinism tests."""

from __future__ import annotations

import json
import random
import unittest

import support
from tools.registry.index_format import (
    parse_snapshot,
    serialize_snapshot,
)
from tools.registry.solver import UnsatisfiableError, solve


def shuffled_json(value: object, rng: random.Random) -> object:
    if isinstance(value, dict):
        items = list(value.items())
        rng.shuffle(items)
        return {
            key: shuffled_json(item, rng)
            for key, item in items
        }
    if isinstance(value, list):
        values = [shuffled_json(item, rng) for item in value]
        rng.shuffle(values)
        return values
    return value


def shuffled_snapshot(snapshot, seed: int):
    mapping = json.loads(serialize_snapshot(snapshot))
    shuffled = shuffled_json(mapping, random.Random(seed))
    return parse_snapshot(json.dumps(shuffled, ensure_ascii=False))


class DeterminismTests(unittest.TestCase):
    def test_shuffled_index_produces_identical_selection_bytes(self) -> None:
        base = support.ecosystem_snapshot()
        expected = solve(
            base,
            {"app": "^1"},
            locked={"shared": "1.5.0"},
        )
        expected_render = expected.render().encode("utf-8")
        expected_json = expected.to_json().encode("utf-8")

        for seed in range(10):
            with self.subTest(seed=seed):
                actual = solve(
                    shuffled_snapshot(base, seed),
                    {"app": "^1"},
                    locked={"shared": "1.5.0"},
                )
                self.assertEqual(actual.render().encode("utf-8"), expected_render)
                self.assertEqual(actual.to_json().encode("utf-8"), expected_json)
                self.assertEqual(actual.to_mapping(), expected.to_mapping())

    def test_shuffled_index_produces_identical_conflict_bytes(self) -> None:
        base = support.unsatisfiable_snapshot()
        with self.assertRaises(UnsatisfiableError) as raised:
            solve(base, {"app": "^1"})
        expected = raised.exception.explanation.render().encode("utf-8")
        expected_mapping = json.dumps(
            raised.exception.explanation.to_mapping(),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

        for seed in range(10):
            with self.subTest(seed=seed):
                with self.assertRaises(UnsatisfiableError) as current:
                    solve(shuffled_snapshot(base, seed), {"app": "^1"})
                explanation = current.exception.explanation
                self.assertEqual(
                    explanation.render().encode("utf-8"),
                    expected,
                )
                self.assertEqual(
                    json.dumps(
                        explanation.to_mapping(),
                        sort_keys=True,
                        separators=(",", ":"),
                    ).encode("utf-8"),
                    expected_mapping,
                )

    def test_requirement_mapping_order_is_irrelevant(self) -> None:
        snapshot = support.snapshot(
            support.package("root", "1.0.0"),
            support.package("z", "1.0.0"),
            support.package("a", "1.0.0"),
        )
        first = solve(snapshot, {"root": "*", "z": "*", "a": "*"})
        second = solve(snapshot, {"a": "*", "root": "*", "z": "*"})
        self.assertEqual(first.render(), second.render())

    def test_locked_and_pinned_mapping_order_is_irrelevant(self) -> None:
        snapshot = support.ecosystem_snapshot()
        first = solve(
            snapshot,
            {"app": "^1"},
            locked={"shared": "1.5.0", "left": "1.0.0"},
            pinned={"right": "1.0.0"},
        )
        second = solve(
            snapshot,
            {"app": "^1"},
            locked={"left": "1.0.0", "shared": "1.5.0"},
            pinned={"right": "1.0.0"},
        )
        self.assertEqual(first.render().encode(), second.render().encode())


if __name__ == "__main__":
    unittest.main()
