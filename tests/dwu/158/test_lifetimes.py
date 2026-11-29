"""Component resource handle lifetime and ownership tests."""

from __future__ import annotations

import json
import unittest

import support

from wit_bindgen.lifetimes import (
    BorrowOutlivesOwnerError,
    DoubleDropError,
    LeakedBorrowError,
    LeakedOwnedHandleError,
    UnknownHandleError,
    UnknownResourceError,
    WrongOwnershipError,
    check_trace,
    parse_trace,
    validate_handle_table,
)


class LifetimeTraceTests(support.ToolTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.handles = json.loads(
            (
                support.GOLDEN_ROOT
                / "wasi-cli-command-0.2.0"
                / "handles.json"
            ).read_text(encoding="utf-8")
        )

    def trace(self, name: str) -> str:
        return (support.FIXTURES / name).read_text(encoding="utf-8")

    def test_valid_own_borrow_release_drop_trace(self) -> None:
        summary = check_trace(
            self.trace("valid_lifecycle.trace"),
            handles_document=self.handles,
        )
        self.assertEqual(
            summary.as_dict(ok=True),
            {
                "ok": True,
                "owned_acquired": 1,
                "owned_dropped": 1,
                "borrows_acquired": 1,
                "borrows_released": 1,
            },
        )

    def test_double_drop_is_rejected(self) -> None:
        with self.assertRaises(DoubleDropError) as raised:
            check_trace(
                self.trace("double_drop.trace"),
                handles_document=self.handles,
            )
        self.assertEqual(raised.exception.code, "double-drop")

    def test_leaked_owned_handle_is_rejected(self) -> None:
        with self.assertRaises(LeakedOwnedHandleError) as raised:
            check_trace(
                self.trace("leaked_owned.trace"),
                handles_document=self.handles,
            )
        self.assertEqual(raised.exception.code, "leaked-owned-handle")

    def test_borrow_outliving_owner_is_rejected(self) -> None:
        with self.assertRaises(BorrowOutlivesOwnerError) as raised:
            check_trace(
                self.trace("borrow_outlives_owner.trace"),
                handles_document=self.handles,
            )
        self.assertEqual(raised.exception.code, "borrow-outlives-owner")

    def test_borrow_handle_cannot_be_dropped(self) -> None:
        trace = (
            "own owner wasi:io@0.2.0/streams#output-stream\n"
            "borrow child owner\n"
            "drop child\n"
            "drop owner\n"
        )
        with self.assertRaises(WrongOwnershipError):
            check_trace(trace, handles_document=self.handles)

    def test_unknown_resource_is_rejected_with_handle_table(self) -> None:
        trace = "own h1 not-a-real-resource\n"
        with self.assertRaises(UnknownResourceError):
            check_trace(trace, handles_document=self.handles)

    def test_unknown_owner_is_rejected(self) -> None:
        trace = "borrow b1 missing\n"
        with self.assertRaises(UnknownHandleError):
            check_trace(trace)

    def test_borrow_release_twice_is_rejected(self) -> None:
        trace = "own h1\nborrow b1 h1\nrelease b1\nrelease b1\n"
        with self.assertRaises(UnknownHandleError):
            check_trace(trace)

    def test_live_borrow_at_end_is_not_silently_released(self) -> None:
        trace = "own h1\nborrow b1 h1\nrelease b1\nborrow b2 h1\n"
        with self.assertRaises(LeakedBorrowError):
            check_trace(trace)

    def test_parse_trace_reports_line_numbers(self) -> None:
        events = parse_trace("// comment\n\nown h1 // trailing\n")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].line, 3)

    def test_borrow_resource_mismatch_is_rejected(self) -> None:
        trace = (
            "own owner wasi:io@0.2.0/streams#output-stream\n"
            "borrow child owner wasi:io@0.2.0/streams#input-stream\n"
        )
        with self.assertRaises(WrongOwnershipError):
            check_trace(trace, handles_document=self.handles)

    def test_short_and_canonical_resource_names_canonicalize(self) -> None:
        trace = (
            "own owner output-stream\n"
            "borrow child owner output-stream\n"
            "release child\n"
            "drop owner\n"
        )
        summary = check_trace(trace, handles_document=self.handles)
        self.assertTrue(summary.as_dict(ok=True)["ok"])


class HandleTableTests(support.ToolTestCase):
    def test_every_generated_handle_table_is_structurally_valid(self) -> None:
        for path in sorted(support.GOLDEN_ROOT.glob("*/handles.json")):
            with self.subTest(path=path.parent.name):
                document = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(validate_handle_table(document), [])
                self.assertTrue(document["resources"])

    def test_resource_methods_reference_their_owner(self) -> None:
        for path in sorted(support.GOLDEN_ROOT.glob("*/handles.json")):
            document = json.loads(path.read_text(encoding="utf-8"))
            resource_ids = {item["id"] for item in document["resources"]}
            for function in document["functions"]:
                if function["resource"] is not None:
                    self.assertIn(function["resource"], resource_ids)
                    self.assertIn(function["kind"], {"method", "static", "constructor"})

    def test_own_and_borrow_c_types_are_distinct(self) -> None:
        document = json.loads(
            (
                support.GOLDEN_ROOT
                / "wasi-http-proxy-0.2.0"
                / "handles.json"
            ).read_text(encoding="utf-8")
        )
        for resource in document["resources"]:
            self.assertNotEqual(
                resource["own"]["c_type"],
                resource["borrow"]["c_type"],
            )
            self.assertEqual(resource["own"]["lowered_type"], "u32")
            self.assertEqual(resource["borrow"]["lowered_type"], "u32")

    def test_drop_symbols_are_unique_and_absent_for_borrows(self) -> None:
        for path in sorted(support.GOLDEN_ROOT.glob("*/handles.json")):
            document = json.loads(path.read_text(encoding="utf-8"))
            drops = [item["own"]["drop"] for item in document["resources"]]
            self.assertEqual(len(drops), len(set(drops)))
            self.assertTrue(all(drop for drop in drops))
            self.assertTrue(
                all(item["borrow"]["drop"] is None for item in document["resources"])
            )


class LifetimeCliTests(support.ToolTestCase):
    def test_cli_accepts_valid_trace_with_generated_table(self) -> None:
        result = support.run_cli(
            [
                "lifetime",
                "--trace",
                str(support.FIXTURES / "valid_lifecycle.trace"),
                "--handles",
                str(
                    support.GOLDEN_ROOT
                    / "wasi-cli-command-0.2.0"
                    / "handles.json"
                ),
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertTrue(value["ok"])
        self.assertEqual(value["owned_dropped"], 1)

    def test_cli_rejects_double_drop(self) -> None:
        result = support.run_cli(
            [
                "lifetime",
                "--trace",
                str(support.FIXTURES / "double_drop.trace"),
                "--handles",
                str(
                    support.GOLDEN_ROOT
                    / "wasi-cli-command-0.2.0"
                    / "handles.json"
                ),
            ]
        )
        self.assertEqual(result.returncode, 1)
        value = json.loads(result.stdout)
        self.assertFalse(value["ok"])
        self.assertEqual(value["error"], "double-drop")

    def test_cli_rejects_leaked_owned_handle(self) -> None:
        result = support.run_cli(
            [
                "lifetime",
                "--trace",
                str(support.FIXTURES / "leaked_owned.trace"),
            ]
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["error"], "leaked-owned-handle")

    def test_cli_rejects_borrow_that_outlives_owner(self) -> None:
        result = support.run_cli(
            [
                "lifetime",
                "--trace",
                str(support.FIXTURES / "borrow_outlives_owner.trace"),
            ]
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(
            json.loads(result.stdout)["error"],
            "borrow-outlives-owner",
        )


if __name__ == "__main__":
    unittest.main()
