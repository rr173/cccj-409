"""Domain/persistence tests for the royalty finance subsystem.

The tests drive the real :class:`ProjectionStore` (simulated console, frames
and screen confirmations) and the :class:`FinanceStore` against one SQLite
database, covering:

* contract registration on immutable line UIDs, including line movement
  across versions and the delete/re-insert new-identity rule;
* half-open advance timing, zero-duration jumps and re-played time;
* per-frame confirmation gating and same-line de-duplication across screens;
* first-bill progress locking, late-confirmation re-billing and immutable
  historical bills;
* integer-cent distribution with fractional remainder / lexicographic ties;
* payment capacity, bank settlement semantics, refunds and the recoverable
* amount;
* per-session request id idempotency and conflicts;
* restart durability and concurrent serialization.
"""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from subtitle_archive.finance import FinanceStore, distribute_budget  # noqa: E402
from subtitle_archive.projection import ProjectionStore  # noqa: E402
from subtitle_archive.store import ArchiveStore  # noqa: E402

LINES = [f"财务测试第 {i:02d} 行 字幕原文" for i in range(1, 13)]


class FinanceDomainTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.temp.name) / "finance.db")
        self.archive = ArchiveStore(self.db_path)
        self.archive.import_play(play_id="fin", title="财务剧", lines=LINES)
        self.projection = ProjectionStore(self.db_path, meter=self.archive.meter)
        self.finance = FinanceStore(self.db_path, meter=self.archive.meter)

    def tearDown(self) -> None:
        self.temp.cleanup()

    # ------------------------------------------------------------- fixtures

    def register_sheet(
        self,
        sheet_id: str = "sheet-a",
        *,
        screens: Optional[List[str]] = None,
        cues: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        screens = screens or ["S1", "S2"]
        cues = cues if cues is not None else [
            {"cue_id": "a1", "screen": "S1", "start_ms": 0, "end_ms": 3000,
             "start_line": 1, "end_line": 2},
            {"cue_id": "a2", "screen": "S1", "start_ms": 3000, "end_ms": 6000,
             "start_line": 3, "end_line": 4},
            {"cue_id": "b1", "screen": "S2", "start_ms": 1000, "end_ms": 4000,
             "start_line": 5, "end_line": 5},
        ]
        self.projection.register_sheet(
            {
                "sheet_id": sheet_id,
                "play_id": "fin",
                "version": 1,
                "screens": screens,
                "cues": cues,
            }
        )

    def open_session(self, session_id: str = "show", sheet_id: str = "sheet-a"
                     ) -> None:
        self.projection.open_session(
            {"session_id": session_id, "sheet_id": sheet_id}
        )

    def advance(self, session_id: str, request_id: str, cv: int, delta: int
                ) -> Dict[str, Any]:
        payload, _ = self.projection.apply_control(
            session_id, "advance",
            {"request_id": request_id, "control_version": cv, "delta_ms": delta},
        )
        return payload

    def jump(self, session_id: str, request_id: str, cv: int, to_ms: int
             ) -> Dict[str, Any]:
        payload, _ = self.projection.apply_control(
            session_id, "jump",
            {"request_id": request_id, "control_version": cv, "to_ms": to_ms},
        )
        return payload

    def confirm(self, session_id: str, screen_id: str, frame_seq: int) -> None:
        self.projection.confirm_frame(session_id, screen_id, frame_seq)

    def contract(
        self,
        session_id: str,
        request_id: str,
        budget: int,
        assignments: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        payload, replayed = self.finance.register_contract(
            session_id,
            {"request_id": request_id, "budget_cents": budget,
             "assignments": assignments},
        )
        self.assertFalse(replayed)
        return payload

    def bill(self, session_id: str, request_id: str) -> Dict[str, Any]:
        payload, replayed = self.finance.issue_bill(
            session_id, {"request_id": request_id}
        )
        self.assertFalse(replayed)
        return payload["bill"]

    # ---------------------------------------------------------- pure helpers

    def test_distribute_budget_rules(self) -> None:
        shares, allocated = distribute_budget(1000, {"A": 8000, "B": 4000})
        self.assertTrue(allocated)
        self.assertEqual(sum(shares.values()), 1000)
        self.assertEqual(shares, {"A": 667, "B": 333})

        # Equal remainders resolved by owner id lexicographic order.
        shares, allocated = distribute_budget(10, {"C": 1, "A": 1, "B": 1})
        self.assertTrue(allocated)
        self.assertEqual(sum(shares.values()), 10)
        self.assertEqual(shares, {"A": 4, "B": 3, "C": 3})

        # Zero total weight: budget is not allocated.
        shares, allocated = distribute_budget(99, {"A": 0, "B": 0})
        self.assertFalse(allocated)
        self.assertEqual(shares, {"A": 0, "B": 0})
        self.assertEqual(sum(shares.values()), 0)

        # Every cent is distributed even with awkward integer weights.
        shares, allocated = distribute_budget(7, {"A": 1, "B": 1, "C": 1})
        self.assertTrue(allocated)
        self.assertEqual(sum(shares.values()), 7)

    # ------------------------------------------------------------ contracts

    def test_contract_resolves_lines_to_uids_and_rejects_double_owner(self) -> None:
        self.register_sheet()
        self.open_session()
        payload = self.contract(
            "show", "c-1", 1000,
            [
                {"owner_id": "A", "lines": [
                    {"version": 1, "line": 1}, {"version": 1, "line": 2}]},
                {"owner_id": "B", "lines": [{"version": 1, "line": 5}]},
            ],
        )
        contract = payload["contract"]
        self.assertTrue(payload["created"])
        self.assertEqual(contract["budget_cents"], 1000)
        self.assertEqual(contract["owner_ids"], ["A", "B"])
        uids = {item["line"]: item["line_uid"] for item in contract["ownership"]}
        self.assertEqual(len(uids), 3)

        from subtitle_archive.errors import ValidationError
        with self.assertRaises(ValidationError):
            self.contract(
                "show", "c-2", 1000,
                [{"owner_id": "A", "lines": [{"version": 1, "line": 1}]},
                 {"owner_id": "B", "lines": [{"version": 1, "line": 1}]}],
            )

        # Non-positive budgets are rejected.
        with self.assertRaises(ValidationError):
            self.contract(
                "show", "c-3", 0,
                [{"owner_id": "A", "lines": [{"version": 1, "line": 1}]}],
            )

        # Unknown line / version rejected.
        with self.assertRaises(ValidationError):
            self.contract(
                "show", "c-4", 1000,
                [{"owner_id": "A", "lines": [{"version": 1, "line": 999}]}],
            )

    def test_contract_is_fixed_but_identical_resend_is_idempotent(self) -> None:
        self.register_sheet()
        self.open_session()
        assignments = [
            {"owner_id": "A", "lines": [{"version": 1, "line": 1}]},
        ]
        first, replayed = self.finance.register_contract(
            "show", {"request_id": "c-1", "budget_cents": 500,
                     "assignments": assignments}
        )
        self.assertFalse(replayed)
        self.assertTrue(first["created"])
        again, replayed = self.finance.register_contract(
            "show", {"request_id": "c-1", "budget_cents": 500,
                     "assignments": assignments}
        )
        self.assertTrue(replayed)
        self.assertEqual(again, first)

        # Same request id, different parameters -> conflict.
        from subtitle_archive.errors import ConflictError
        with self.assertRaises(ConflictError):
            self.finance.register_contract(
                "show", {"request_id": "c-1", "budget_cents": 501,
                         "assignments": assignments}
            )
        # A different request id that tries to change the fixed contract.
        with self.assertRaises(ConflictError):
            self.finance.register_contract(
                "show", {"request_id": "c-2", "budget_cents": 501,
                         "assignments": assignments}
            )

    def test_ownership_follows_uid_across_version_but_not_reinserted_text(self
                                                                          ) -> None:
        # Publish v2: insert a line at the top (old lines shift by one).
        staged = self.archive.stage_correction(
            "fin", operation="insert", base_version=1, before_line=1,
            lines=["新版插入行 字幕"],
        )
        self.archive.publish_correction(staged["correction_id"])
        # Publish v3: delete the original first line (now line 2) and insert
        # identical text back -> brand new UID.
        original_text = LINES[0]
        staged = self.archive.stage_correction(
            "fin", operation="replace", base_version=2,
            start_line=2, end_line=2, lines=[original_text],
        )
        self.archive.publish_correction(staged["correction_id"])

        # Owner A buys v1 line 1 (the original first line).
        self.register_sheet()
        self.open_session()
        self.contract(
            "show", "c-1", 1000,
            [{"owner_id": "A", "lines": [{"version": 1, "line": 1}]}],
        )
        contract = self.finance.get_contract("show")["contract"]
        owned_uid = contract["ownership"][0]["line_uid"]

        # In v2 the same UID moved to line 2.
        v2_line = self.archive.get_line("fin", 2, 2)
        self.assertEqual(v2_line["line_uid"], owned_uid)
        # In v3 line 2 shows identical text but a different UID.
        v3_line = self.archive.get_line("fin", 3, 2)
        self.assertEqual(v3_line["text"], original_text)
        self.assertNotEqual(v3_line["line_uid"], owned_uid)

    # ------------------------------------------------------- weighting/bills

    def _two_screen_show(self) -> None:
        self.register_sheet()
        self.open_session()
        # frame 2 @1000 (S2 starts), frame 3 @3000 (S1 changes),
        # frame 4 @4000 (S2 ends), frame 5 @6000 (S1 ends).
        self.advance("show", "op-1", 0, 1000)
        self.advance("show", "op-2", 1, 2000)
        self.advance("show", "op-3", 2, 3000)

    def test_weights_half_open_segments_confirmation_gating_and_dedup(self) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 1000,
            [
                {"owner_id": "A", "lines": [
                    {"version": 1, "line": 1}, {"version": 1, "line": 2},
                    {"version": 1, "line": 3}, {"version": 1, "line": 4}]},
                {"owner_id": "B", "lines": [{"version": 1, "line": 5}]},
            ],
        )
        # Only S1 confirms every frame.  S2 stays silent, so B earns nothing.
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)

        first = self.bill("show", "b-1")
        self.assertTrue(first["allocated"])
        # Weight is the sum over ALL owned lines: four lines each accruing
        # their own 3000 ms of confirmed screen time -> 12000 ms.
        self.assertEqual(first["total_weight"], 12000)
        self.assertEqual(first["weights"], {"A": 12000, "B": 0})
        # A owns all confirmed screen time -> whole budget.
        self.assertEqual(first["shares_cents"], {"A": 1000, "B": 0})
        self.assertEqual(first["deltas_cents"], {"A": 1000, "B": 0})

        # Evidence retains every adopted frame and per-screen confirmation.
        basis_frames = {f["frame_seq"]: f for f in first["basis"]["frames"]}
        self.assertEqual(basis_frames[1]["active_ms"], 1000)
        self.assertEqual(basis_frames[2]["active_ms"], 2000)
        self.assertEqual(basis_frames[3]["active_ms"], 1000)
        self.assertEqual(basis_frames[4]["active_ms"], 2000)
        self.assertEqual(basis_frames[5]["active_ms"], 0)
        self.assertIsNone(basis_frames[1]["confirmations"]["S2"])
        self.assertIsNotNone(basis_frames[1]["confirmations"]["S1"])
        # Lock metadata captured on the first bill.
        self.assertEqual(first["lock"]["clock_ms"], 6000)
        self.assertEqual(first["lock"]["frame_seq"], 5)
        self.assertEqual(first["lock"]["control_version"], 3)

        # Late S2 confirmation then a re-bill: B now owns the S2 line.
        self.confirm("show", "S2", 2)
        self.confirm("show", "S2", 3)
        second = self.bill("show", "b-2")
        # S2 active for frames 2 ([1000,3000)=2000) and 3 ([3000,4000)=1000).
        self.assertEqual(second["weights"], {"A": 12000, "B": 3000})
        self.assertEqual(sum(second["shares_cents"].values()), 1000)
        self.assertEqual(second["shares_cents"], {"A": 800, "B": 200})
        self.assertEqual(second["deltas_cents"], {"A": -200, "B": 200})

        # The first historical bill is unchanged.
        stored_first = self.finance.get_bill("show", 1)["bill"]
        self.assertEqual(stored_first["weights"], {"A": 12000, "B": 0})
        self.assertEqual(stored_first["shares_cents"], {"A": 1000, "B": 0})

    def test_first_bill_locks_progress_later_showtime_never_counts(self) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 1000,
            [{"owner_id": "A", "lines": [{"version": 1, "line": 1}]}],
        )
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)
        first = self.bill("show", "b-1")
        # One owned line shown for 3000 ms across the confirmed segments.
        self.assertEqual(first["total_weight"], 3000)

        # The show continues after the lock; even fresh confirmations on new
        # frames are outside the locked range and never enter the books.
        self.jump("show", "op-4", 3, 9000)  # frame 6, zero duration
        self.confirm("show", "S1", 6)
        second = self.bill("show", "b-2")
        self.assertEqual(second["lock"]["frame_seq"], 5)
        self.assertEqual(second["lock"]["clock_ms"], 6000)
        self.assertEqual(second["total_weight"], 3000)
        self.assertEqual(second["shares_cents"], first["shares_cents"])
        self.assertEqual(second["deltas_cents"], {"A": 0})
    def test_jump_has_no_duration_but_replayed_time_counts_again(self) -> None:
        self.register_sheet(
            "jump-sheet",
            screens=["S1"],
            cues=[
                {"cue_id": "j1", "screen": "S1", "start_ms": 0,
                 "end_ms": 3000, "start_line": 1, "end_line": 1},
                {"cue_id": "j2", "screen": "S1", "start_ms": 3000,
                 "end_ms": 6000, "start_line": 2, "end_line": 2},
            ],
        )
        self.open_session("jump-show", "jump-sheet")
        # Boundary-aligned moves so every frame number is deterministic:
        # frame1 open@0, frame2 advance@3000, frame3 jump@1000, frame4 @3000.
        self.advance("jump-show", "op-1", 0, 3000)
        self.jump("jump-show", "op-2", 1, 1000)
        self.advance("jump-show", "op-3", 2, 2000)
        self.contract(
            "jump-show", "c-1", 100,
            [{"owner_id": "A", "lines": [
                {"version": 1, "line": 1}, {"version": 1, "line": 2}]}],
        )
        for seq in (1, 2, 3, 4):
            self.confirm("jump-show", "S1", seq)
        bill = self.bill("jump-show", "b-1")
        # Line 1: frame1 [0,3000)=3000 plus frame3 [1000,3000)=2000 -> 5000;
        # line 2: frame4 [3000,3000)=0.  The jump itself added no duration, but
        # the re-played millisecond range counts again under the new frames.
        line_evidence = {
            item["line"]: item["counted_ms"]
            for item in bill["basis"]["lines"]
        }
        self.assertEqual(line_evidence[1], 5000)
        self.assertEqual(line_evidence[2], 0)
        self.assertEqual(bill["total_weight"], 5000)

    def test_same_line_on_two_confirmed_screens_counts_once_per_frame(self) -> None:
        self.register_sheet(
            "dup-sheet",
            screens=["S1", "S2"],
            cues=[
                {"cue_id": "d1", "screen": "S1", "start_ms": 0,
                 "end_ms": 2000, "start_line": 1, "end_line": 1},
                {"cue_id": "d2", "screen": "S2", "start_ms": 0,
                 "end_ms": 2000, "start_line": 1, "end_line": 1},
            ],
        )
        self.open_session("dup-show", "dup-sheet")
        self.advance("dup-show", "op-1", 0, 2000)  # frame2 @2000
        self.contract(
            "dup-show", "c-1", 100,
            [{"owner_id": "A", "lines": [{"version": 1, "line": 1}]}],
        )
        # Both screens confirm both frames.
        for screen in ("S1", "S2"):
            for seq in (1, 2):
                self.confirm("dup-show", screen, seq)
        bill = self.bill("dup-show", "b-1")
        # 2000 ms of unique line time, not 4000.
        self.assertEqual(bill["weights"], {"A": 2000})
        frame1 = next(
            f for f in bill["basis"]["frames"] if f["frame_seq"] == 1
        )
        self.assertEqual(frame1["counted_line_uids"], [
            item["line_uid"] for item in
            self.finance.get_contract("dup-show")["contract"]["ownership"]
        ])

    def test_unowned_lines_are_ignored_and_zero_weight_bill_unallocated(self
                                                                         ) -> None:
        self.register_sheet(
            "unowned-sheet",
            screens=["S1"],
            cues=[
                {"cue_id": "u1", "screen": "S1", "start_ms": 0,
                 "end_ms": 2000, "start_line": 1, "end_line": 2},
            ],
        )
        self.open_session("unowned-show", "unowned-sheet")
        self.advance("unowned-show", "op-1", 0, 2000)
        # No ownership at all.
        self.contract("unowned-show", "c-1", 500, [])
        bill = self.bill("unowned-show", "b-1")
        self.assertFalse(bill["allocated"])
        self.assertEqual(bill["total_weight"], 0)
        self.assertEqual(bill["shares_cents"], {})
        self.assertEqual(bill["deltas_cents"], {})

    # ------------------------------------------------------------- payments

    def test_payment_capacity_bank_results_and_clawback_refunds(self) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 1000,
            [
                {"owner_id": "A", "lines": [
                    {"version": 1, "line": 1}, {"version": 1, "line": 2},
                    {"version": 1, "line": 3}, {"version": 1, "line": 4}]},
                {"owner_id": "B", "lines": [{"version": 1, "line": 5}]},
            ],
        )
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)
        self.bill("show", "b-1")  # A:1000, B:0

        rec = self.finance.reconciliation("show")
        totals = {row["owner_id"]: row for row in rec["owners"]}
        self.assertEqual(totals["A"]["payable_cents"], 1000)
        self.assertEqual(totals["A"]["in_flight_cents"], 0)
        self.assertEqual(totals["A"]["recoverable_cents"], 0)

        from subtitle_archive.errors import ValidationError, NotFoundError
        # Overpaying is rejected.
        with self.assertRaises(ValidationError):
            self.finance.issue_payment(
                "show", {"request_id": "p-bad", "owner_id": "A",
                         "amount_cents": 1001}
            )
        # Unknown owner is a 404.
        with self.assertRaises(NotFoundError):
            self.finance.issue_payment(
                "show", {"request_id": "p-x", "owner_id": "ZZ",
                         "amount_cents": 1}
            )

        # Issue 600 (in flight consumes capacity immediately).
        pay, replayed = self.finance.issue_payment(
            "show", {"request_id": "p-1", "owner_id": "A",
                     "amount_cents": 600, "instruction_id": "pay-1"}
        )
        self.assertFalse(replayed)
        self.assertEqual(pay["instruction"]["status"], "in_flight")
        totals_a = self.finance.reconciliation("show")
        totals_a = next(
            row for row in totals_a["owners"] if row["owner_id"] == "A"
        )
        self.assertEqual(totals_a["in_flight_cents"], 600)
        self.assertEqual(totals_a["payable_cents"], 400)
        # Only 400 more can be issued while the first is in flight.
        with self.assertRaises(ValidationError):
            self.finance.issue_payment(
                "show", {"request_id": "p-2", "owner_id": "A",
                         "amount_cents": 401}
            )

        # Bank succeeds: the full 600 becomes net paid.
        settled, _ = self.finance.record_bank_result(
            "show", "pay-1",
            {"request_id": "bk-1", "result": "succeeded",
             "bank_reference": "BNK-OK-1"},
        )
        self.assertEqual(settled["instruction"]["status"], "succeeded")
        self.assertEqual(settled["owner_totals"]["net_paid_cents"], 600)
        self.assertEqual(settled["owner_totals"]["payable_cents"], 400)

        # A reversed/conflicting result is rejected.
        from subtitle_archive.errors import ConflictError
        with self.assertRaises(ConflictError):
            self.finance.record_bank_result(
                "show", "pay-1",
                {"request_id": "bk-2", "result": "failed"}
            )
        # Re-sending the same settled result with its original request id is a
        # replay; a different request id with the same result is also stable.
        again, replayed = self.finance.record_bank_result(
            "show", "pay-1",
            {"request_id": "bk-1", "result": "succeeded",
             "bank_reference": "BNK-OK-1"},
        )
        self.assertTrue(replayed)
        self.assertEqual(again["instruction"]["status"], "succeeded")

        # Pay the remaining 400, then let a late bank failure free the capacity.
        self.finance.issue_payment(
            "show", {"request_id": "p-3", "owner_id": "A",
                     "amount_cents": 400, "instruction_id": "pay-2"}
        )
        failed, _ = self.finance.record_bank_result(
            "show", "pay-2", {"request_id": "bk-3", "result": "failed"}
        )
        self.assertEqual(failed["instruction"]["status"], "failed")
        self.assertEqual(failed["owner_totals"]["net_paid_cents"], 600)
        self.assertEqual(failed["owner_totals"]["in_flight_cents"], 0)
        self.assertEqual(failed["owner_totals"]["payable_cents"], 400)

        # A new bill reduces A's entitlement below what was already paid.
        self.confirm("show", "S2", 2)
        self.confirm("show", "S2", 3)
        bill2 = self.bill("show", "b-2")
        # weights A=12000, B=3000 -> shares A=800, B=200.
        self.assertEqual(bill2["shares_cents"]["A"], 800)
        totals_a = self.finance.reconciliation("show")
        totals_a = next(
            row for row in totals_a["owners"] if row["owner_id"] == "A"
        )
        self.assertEqual(totals_a["entitlement_cents"], 800)
        self.assertEqual(totals_a["net_paid_cents"], 600)
        self.assertEqual(totals_a["recoverable_cents"], 0)
        self.assertEqual(totals_a["payable_cents"], 200)

        # Overpay beyond the new smaller balance is blocked.
        with self.assertRaises(ValidationError):
            self.finance.issue_payment(
                "show", {"request_id": "p-4", "owner_id": "A",
                         "amount_cents": 201}
            )

    def test_in_flight_money_is_never_net_paid_or_refundable(self) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 1000,
            [{"owner_id": "A", "lines": [
                {"version": 1, "line": 1}, {"version": 1, "line": 2}]}],
        )
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)
        self.bill("show", "b-1")  # A:1000
        self.finance.issue_payment(
            "show", {"request_id": "p-1", "owner_id": "A",
                     "amount_cents": 1000, "instruction_id": "pay-1"}
        )
        # In flight: capacity is consumed, but nothing is net paid yet and no
        # refund can be recorded because nothing is recoverable.
        totals_a = next(
            row for row in self.finance.reconciliation("show")["owners"]
            if row["owner_id"] == "A"
        )
        self.assertEqual(totals_a["net_paid_cents"], 0)
        self.assertEqual(totals_a["succeeded_cents"], 0)
        self.assertEqual(totals_a["in_flight_cents"], 1000)
        self.assertEqual(totals_a["payable_cents"], 0)
        self.assertEqual(totals_a["recoverable_cents"], 0)

        from subtitle_archive.errors import ValidationError
        with self.assertRaises(ValidationError):
            self.finance.record_refund(
                "show", {"request_id": "r-bad", "owner_id": "A",
                         "amount_cents": 1}
            )

        # The bank fails: capacity is released again, still nothing net paid.
        failed, _ = self.finance.record_bank_result(
            "show", "pay-1", {"request_id": "bk-1", "result": "failed"}
        )
        self.assertEqual(failed["owner_totals"]["in_flight_cents"], 0)
        self.assertEqual(failed["owner_totals"]["net_paid_cents"], 0)
        self.assertEqual(failed["owner_totals"]["payable_cents"], 1000)

    def test_late_bank_success_after_entitlement_drop_booked_in_full(self
                                                                      ) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 1000,
            [
                {"owner_id": "A", "lines": [
                    {"version": 1, "line": 1}, {"version": 1, "line": 2},
                    {"version": 1, "line": 3}, {"version": 1, "line": 4}]},
                {"owner_id": "B", "lines": [{"version": 1, "line": 5}]},
            ],
        )
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)
        self.bill("show", "b-1")  # A:1000, B:0

        # Issue the full balance while it is still available.
        self.finance.issue_payment(
            "show", {"request_id": "p-1", "owner_id": "A",
                     "amount_cents": 1000, "instruction_id": "pay-late"}
        )
        # While the instruction is still in flight, late S2 confirmations and
        # a new bill drop A's entitlement to 800.
        self.confirm("show", "S2", 2)
        self.confirm("show", "S2", 3)
        self.bill("show", "b-2")
        totals_a = next(
            row for row in self.finance.reconciliation("show")["owners"]
            if row["owner_id"] == "A"
        )
        self.assertEqual(totals_a["entitlement_cents"], 800)
        self.assertEqual(totals_a["in_flight_cents"], 1000)

        # The late success must still be booked at the original full amount.
        settled, _ = self.finance.record_bank_result(
            "show", "pay-late",
            {"request_id": "bk-1", "result": "succeeded",
             "bank_reference": "BNK-LATE"},
        )
        self.assertEqual(settled["instruction"]["amount_cents"], 1000)
        self.assertEqual(settled["instruction"]["status"], "succeeded")
        self.assertEqual(settled["owner_totals"]["net_paid_cents"], 1000)
        # The overpayment now shows up as the recoverable amount.
        self.assertEqual(settled["owner_totals"]["recoverable_cents"], 200)
        self.assertEqual(settled["owner_totals"]["payable_cents"], 0)

    def test_clawback_refund_flow_with_two_owners(self) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 1000,
            [
                {"owner_id": "A", "lines": [
                    {"version": 1, "line": 1}, {"version": 1, "line": 2},
                    {"version": 1, "line": 3}, {"version": 1, "line": 4}]},
                {"owner_id": "B", "lines": [{"version": 1, "line": 5}]},
            ],
        )
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)
        self.bill("show", "b-1")  # A:1000, B:0
        self.finance.issue_payment(
            "show", {"request_id": "p-1", "owner_id": "A",
                     "amount_cents": 1000, "instruction_id": "pay-1"}
        )
        self.finance.record_bank_result(
            "show", "pay-1", {"request_id": "bk-1", "result": "succeeded"}
        )
        # Late S2 confirmations give B weight; A drops to 800.
        self.confirm("show", "S2", 2)
        self.confirm("show", "S2", 3)
        self.bill("show", "b-2")
        totals_a = next(
            row for row in self.finance.reconciliation("show")["owners"]
            if row["owner_id"] == "A"
        )
        self.assertEqual(totals_a["entitlement_cents"], 800)
        self.assertEqual(totals_a["net_paid_cents"], 1000)
        self.assertEqual(totals_a["recoverable_cents"], 200)
        self.assertEqual(totals_a["payable_cents"], 0)

        from subtitle_archive.errors import ValidationError
        with self.assertRaises(ValidationError):
            self.finance.record_refund(
                "show", {"request_id": "r-too-big", "owner_id": "A",
                         "amount_cents": 201}
            )
        # Partial refunds are allowed and accumulate against the cap.
        refund1, _ = self.finance.record_refund(
            "show", {"request_id": "r-1", "owner_id": "A",
                     "amount_cents": 120, "refund_id": "ref-1",
                     "reference": "VOUCHER-1"}
        )
        self.assertEqual(refund1["refund"]["reference"], "VOUCHER-1")
        totals_a = refund1["owner_totals"]
        self.assertEqual(totals_a["refunded_cents"], 120)
        self.assertEqual(totals_a["net_paid_cents"], 880)
        self.assertEqual(totals_a["recoverable_cents"], 80)
        # Exactly the remaining recoverable amount is accepted.
        refund2, _ = self.finance.record_refund(
            "show", {"request_id": "r-2", "owner_id": "A",
                     "amount_cents": 80, "refund_id": "ref-2"}
        )
        self.assertEqual(refund2["owner_totals"]["recoverable_cents"], 0)
        self.assertEqual(refund2["owner_totals"]["net_paid_cents"], 800)
        self.assertEqual(len(self.finance.list_refunds("show")["refunds"]), 2)

    # ------------------------------------------------------ idempotency/lock

    def test_finance_request_id_conflicts_and_replays(self) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 100,
            [{"owner_id": "A", "lines": [{"version": 1, "line": 1}]}],
        )
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)
        self.bill("show", "b-1")

        first, _ = self.finance.issue_payment(
            "show", {"request_id": "shared", "owner_id": "A",
                     "amount_cents": 10, "instruction_id": "pay-x"}
        )
        replay, replayed = self.finance.issue_payment(
            "show", {"request_id": "shared", "owner_id": "A",
                     "amount_cents": 10, "instruction_id": "pay-x"}
        )
        self.assertTrue(replayed)
        self.assertEqual(replay, first)

        from subtitle_archive.errors import ConflictError
        with self.assertRaises(ConflictError):
            self.finance.issue_payment(
                "show", {"request_id": "shared", "owner_id": "A",
                         "amount_cents": 11, "instruction_id": "pay-y"}
            )
        # The reused id cannot switch operation either.
        with self.assertRaises(ConflictError):
            self.finance.issue_bill("show", {"request_id": "shared"})
        # Only one payment was actually created.
        payments = self.finance.list_payments("show")["instructions"]
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0]["instruction_id"], "pay-x")

    def test_restart_continues_the_books_and_ingests_late_reports(self) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 1000,
            [
                {"owner_id": "A", "lines": [
                    {"version": 1, "line": 1}, {"version": 1, "line": 2},
                    {"version": 1, "line": 3}, {"version": 1, "line": 4}]},
                {"owner_id": "B", "lines": [{"version": 1, "line": 5}]},
            ],
        )
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)
        self.bill("show", "b-1")
        self.finance.issue_payment(
            "show", {"request_id": "p-1", "owner_id": "A",
                     "amount_cents": 500, "instruction_id": "pay-1"}
        )

        # Simulate a service restart: brand new store instances, same DB file.
        restarted_projection = ProjectionStore(
            self.db_path, meter=self.archive.meter
        )
        restarted_finance = FinanceStore(
            self.db_path, meter=self.archive.meter
        )
        # A late confirmation and a re-bill still work against the lock.
        restarted_projection.confirm_frame("show", "S2", 2)
        bill2, replayed = restarted_finance.issue_bill(
            "show", {"request_id": "b-2"}
        )
        self.assertFalse(replayed)
        self.assertEqual(bill2["bill"]["weights"]["B"], 2000)
        # The in-flight instruction survived and the bank can now settle it.
        settled, _ = restarted_finance.record_bank_result(
            "show", "pay-1", {"request_id": "bk-1", "result": "succeeded"}
        )
        self.assertEqual(settled["instruction"]["status"], "succeeded")
        # Historical bill 1 is still the original snapshot.
        first = restarted_finance.get_bill("show", 1)["bill"]
        self.assertEqual(first["weights"], {"A": 12000, "B": 0})
        # Replaying an old finance request id returns the first result.
        replay, replayed = restarted_finance.issue_bill(
            "show", {"request_id": "b-2"}
        )
        self.assertTrue(replayed)
        self.assertEqual(replay, bill2)

    def test_concurrent_identical_finance_requests_collapse_to_one_effect(self
                                                                           ) -> None:
        self._two_screen_show()
        self.contract(
            "show", "c-1", 1000,
            [{"owner_id": "A", "lines": [{"version": 1, "line": 1}]}],
        )
        for seq in (1, 2, 3, 4, 5):
            self.confirm("show", "S1", seq)
        self.bill("show", "b-1")

        results: List[Any] = []
        barrier = threading.Barrier(8)
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            try:
                payload, replayed = self.finance.issue_payment(
                    "show",
                    {"request_id": "same", "owner_id": "A",
                     "amount_cents": 7, "instruction_id": "pay-c"},
                )
                with lock:
                    results.append(("ok", replayed, payload))
            except Exception as exc:  # noqa: BLE001
                with lock:
                    results.append(("err", str(exc)))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 8)
        self.assertTrue(all(kind == "ok" for kind, _, _ in results))
        self.assertEqual(sum(1 for _, replayed, _ in results if not replayed), 1)
        self.assertEqual(
            len(self.finance.list_payments("show")["instructions"]), 1
        )

    def test_sheet_switch_inside_locked_range_keeps_per_frame_accounting(self
                                                                          ) -> None:
        self.projection.register_sheet(
            {
                "sheet_id": "sw-a", "play_id": "fin", "version": 1,
                "screens": ["S1"],
                "cues": [
                    {"cue_id": "x1", "screen": "S1", "start_ms": 0,
                     "end_ms": 3000, "start_line": 1, "end_line": 1},
                ],
            }
        )
        self.projection.register_sheet(
            {
                "sheet_id": "sw-b", "play_id": "fin", "version": 1,
                "screens": ["S1"],
                "cues": [
                    {"cue_id": "y1", "screen": "S1", "start_ms": 3000,
                     "end_ms": 6000, "start_line": 2, "end_line": 2},
                ],
            }
        )
        self.projection.open_session(
            {"session_id": "sw-show", "sheet_id": "sw-a"}
        )
        self.projection.apply_control(
            "sw-show", "reserve",
            {"request_id": "rsv", "control_version": 0,
             "switch_at_ms": 3000, "sheet_id": "sw-b"},
        )
        result, _ = self.projection.apply_control(
            "sw-show", "advance",
            {"request_id": "adv", "control_version": 1, "delta_ms": 5000},
        )
        frame_count = result["session"]["frame_count"]
        for seq in range(1, frame_count + 1):
            self.confirm("sw-show", "S1", seq)
        self.finance.register_contract(
            "sw-show",
            {"request_id": "c-1", "budget_cents": 100, "assignments": [
                {"owner_id": "A", "lines": [{"version": 1, "line": 1}]},
                {"owner_id": "B", "lines": [{"version": 1, "line": 2}]},
            ]},
        )
        bill = self.bill("sw-show", "b-1")
        evidence = {
            item["line"]: item["counted_ms"]
            for item in bill["basis"]["lines"]
        }
        # Old sheet line 1 for [0,3000); switched-sheet line 2 for [3000,5000).
        self.assertEqual(evidence, {1: 3000, 2: 2000})
        self.assertEqual(bill["weights"], {"A": 3000, "B": 2000})
        self.assertEqual(sum(bill["shares_cents"].values()), 100)

    def test_billing_before_contract_or_session_is_rejected(self) -> None:
        from subtitle_archive.errors import ConflictError, NotFoundError
        with self.assertRaises(NotFoundError):
            self.finance.register_contract(
                "ghost", {"request_id": "c-1", "budget_cents": 10,
                          "assignments": []}
            )
        self.register_sheet()
        self.open_session("bare")
        with self.assertRaises(ConflictError):
            self.finance.issue_bill("bare", {"request_id": "b-1"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
