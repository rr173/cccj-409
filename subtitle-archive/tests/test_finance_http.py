"""End-to-end HTTP tests for the royalty finance API.

A real ``ThreadingHTTPServer`` is bound to an ephemeral port in a background
thread, so these tests exercise JSON routing, status codes, idempotency
headers, restart durability and the complete billing/payment narrative over
actual HTTP.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from subtitle_archive.server import ArchiveHTTPServer, build_server  # noqa: E402
from subtitle_archive.store import ArchiveStore  # noqa: E402

PLAY_LINES = [f"财务 HTTP 第 {i} 行 字幕原文" for i in range(1, 13)]

SHEET_PAYLOAD: Dict[str, Any] = {
    "sheet_id": "fin-sheet",
    "play_id": "fin-play",
    "version": 1,
    "title": "财务提示单",
    "screens": ["S1", "S2"],
    "cues": [
        {"cue_id": "c1", "screen": "S1", "start_ms": 0, "end_ms": 3000,
         "start_line": 1, "end_line": 2},
        {"cue_id": "c2", "screen": "S1", "start_ms": 3000, "end_ms": 6000,
         "start_line": 3, "end_line": 4},
        {"cue_id": "c3", "screen": "S2", "start_ms": 1000, "end_ms": 4000,
         "start_line": 5, "end_line": 5},
    ],
}


class HttpFinanceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "finance-http.db"
        archive = ArchiveStore(self.db_path)
        archive.import_play(play_id="fin-play", title="财务剧", lines=PLAY_LINES)
        self.server: Optional[ArchiveHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self.start_server()
        # Projection fixtures shared by the narrative tests.
        self.request("POST", "/cue-sheets", SHEET_PAYLOAD)
        self.request(
            "POST", "/sessions",
            {"session_id": "fin-show", "sheet_id": "fin-sheet"},
        )

    def tearDown(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.temp.cleanup()

    def start_server(self) -> None:
        self.server = build_server(str(self.db_path), "127.0.0.1", 0)
        self.port = int(self.server.server_address[1])
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.thread.start()

    def restart_server(self) -> None:
        assert self.server is not None
        self.server.shutdown()
        self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)
        self.start_server()

    def request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as response:
                body = json.loads(response.read().decode("utf-8") or "{}")
                return response.status, body, dict(response.headers)
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                body = {"raw": raw.decode("utf-8", errors="replace")}
            return exc.code, body, dict(exc.headers)

    def advance(self, request_id: str, cv: int, delta: int) -> None:
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/clock/advance",
            {"request_id": request_id, "control_version": cv,
             "delta_ms": delta},
        )
        self.assertEqual(status, 200, body)

    def confirm(self, screen_id: str, frame_seq: int) -> None:
        status, body, _ = self.request(
            "POST", f"/sessions/fin-show/screens/{screen_id}/confirmations",
            {"frame_seq": frame_seq},
        )
        self.assertIn(status, (200, 201), body)

    # --------------------------------------------------------------- helpers

    def _register_contract(self, request_id: str = "ctr-1",
                           budget: int = 1000
                           ) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
        return self.request(
            "POST", "/sessions/fin-show/royalty-contract",
            {
                "request_id": request_id,
                "budget_cents": budget,
                "assignments": [
                    {"owner_id": "A", "lines": [
                        {"version": 1, "line": 1}, {"version": 1, "line": 2},
                        {"version": 1, "line": 3}, {"version": 1, "line": 4}]},
                    {"owner_id": "B", "lines": [{"version": 1, "line": 5}]},
                ],
            },
        )

    def _drive_show_and_confirm_s1(self) -> None:
        # Frames 2@1000, 3@3000, 4@4000, 5@6000 (clock ends at 6000).
        self.advance("op-1", 0, 1000)
        self.advance("op-2", 1, 2000)
        self.advance("op-3", 2, 3000)
        for seq in (1, 2, 3, 4, 5):
            self.confirm("S1", seq)

    # ---------------------------------------------------------------- tests

    def test_contract_routes_aliases_and_validation(self) -> None:
        status, body, headers = self._register_contract()
        self.assertEqual(status, 201, body)
        self.assertNotIn("X-Idempotent-Replay", headers)
        contract = body["contract"]
        self.assertEqual(contract["budget_cents"], 1000)
        self.assertEqual(contract["owner_ids"], ["A", "B"])
        self.assertEqual(len(contract["ownership"]), 5)
        self.assertIsNone(contract["lock"])

        # Identical resend: 200 + idempotent replay header, same payload.
        status, replay, headers = self._register_contract()
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "1")
        self.assertEqual(replay, body)

        # Read it back through the top-level finance alias.
        status, fetched, _ = self.request(
            "GET", "/finance/sessions/fin-show/contract"
        )
        self.assertEqual(status, 200)
        self.assertEqual(fetched["contract"]["budget_cents"], 1000)

        # Same request id, changed budget -> 409 conflict.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/royalty-contract",
            {"request_id": "ctr-1", "budget_cents": 999, "assignments": []},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "ConflictError")

        # Double-owner assignment -> 422.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/royalty-contract",
            {
                "request_id": "ctr-bad",
                "budget_cents": 1000,
                "assignments": [
                    {"owner_id": "A", "lines": [{"version": 1, "line": 1}]},
                    {"owner_id": "B", "lines": [{"version": 1, "line": 1}]},
                ],
            },
        )
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "ValidationError")

        # Non-positive budget -> 422.
        status, _, _ = self.request(
            "POST", "/sessions/fin-show/royalty-contract",
            {"request_id": "ctr-zero", "budget_cents": 0, "assignments": []},
        )
        self.assertEqual(status, 422)

        # Finance on an unknown session -> 404.
        status, body, _ = self.request(
            "POST", "/sessions/nope/royalty-contract",
            {"request_id": "x", "budget_cents": 10, "assignments": []},
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NotFoundError")

    def test_full_billing_payment_refund_lifecycle_over_http(self) -> None:
        self._drive_show_and_confirm_s1()
        self._register_contract()

        # First bill: only S1 confirmed, A owns all its lines -> whole budget.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-1"},
        )
        self.assertEqual(status, 201, body)
        first = body["bill"]
        self.assertEqual(first["bill_seq"], 1)
        self.assertEqual(first["weights"], {"A": 12000, "B": 0})
        self.assertEqual(first["shares_cents"], {"A": 1000, "B": 0})
        self.assertEqual(first["deltas_cents"], {"A": 1000, "B": 0})
        self.assertEqual(first["lock"]["clock_ms"], 6000)
        self.assertEqual(first["lock"]["frame_seq"], 5)
        # Evidence carries the adopted picture snapshots and confirmation map.
        evidence_frame = first["basis"]["frames"][0]
        self.assertIn("picture", evidence_frame)
        self.assertIn("S1", evidence_frame["confirmations"])
        self.assertEqual(evidence_frame["confirmations"]["S2"], None)

        # Reissue the same bill request id -> exact replay with header.
        status, replay, headers = self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "1")
        self.assertEqual(replay, body)

        # Reconciliation before any payments.
        status, rec, _ = self.request(
            "GET", "/sessions/fin-show/reconciliation"
        )
        self.assertEqual(status, 200)
        totals = {row["owner_id"]: row for row in rec["owners"]}
        self.assertEqual(totals["A"]["payable_cents"], 1000)
        self.assertEqual(totals["A"]["in_flight_cents"], 0)
        self.assertEqual(totals["A"]["recoverable_cents"], 0)
        self.assertEqual(rec["bill_count"], 1)

        # Over-capacity payment rejected (422).
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/payments",
            {"request_id": "pay-bad", "owner_id": "A",
             "amount_cents": 1001, "instruction_id": "pay-bad-id"},
        )
        self.assertEqual(status, 422, body)

        # Issue 1000, then the capacity is fully consumed in flight.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/payments",
            {"request_id": "pay-1", "owner_id": "A",
             "amount_cents": 1000, "instruction_id": "pay-1"},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["instruction"]["status"], "in_flight")
        status, rec, _ = self.request("GET", "/sessions/fin-show/reconciliation")
        totals = {row["owner_id"]: row for row in rec["owners"]}
        self.assertEqual(totals["A"]["in_flight_cents"], 1000)
        self.assertEqual(totals["A"]["payable_cents"], 0)

        # While in flight nothing is net paid; refunds are impossible.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/refunds",
            {"request_id": "ref-bad", "owner_id": "A", "amount_cents": 1},
        )
        self.assertEqual(status, 422)

        # Late S2 confirmations arrive; a second bill shifts the split.
        self.confirm("S2", 2)
        self.confirm("S2", 3)
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-2"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["bill"]["weights"], {"A": 12000, "B": 3000})
        self.assertEqual(body["bill"]["shares_cents"], {"A": 800, "B": 200})
        self.assertEqual(body["bill"]["deltas_cents"], {"A": -200, "B": 200})

        # The in-flight instruction waits for its original bank result; the
        # late success is still booked at the original 1000 cents.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/payments/pay-1/bank-result",
            {"request_id": "bk-1", "result": "succeeded",
             "bank_reference": "BNK-0001"},
        )
        self.assertIn(status, (200, 201), body)
        self.assertEqual(body["instruction"]["status"], "succeeded")
        self.assertEqual(body["owner_totals"]["net_paid_cents"], 1000)
        self.assertEqual(body["owner_totals"]["recoverable_cents"], 200)

        # A conflicting reversal is refused (409) and cannot flip the result.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/payments/pay-1/bank-result",
            {"request_id": "bk-2", "result": "failed"},
        )
        self.assertEqual(status, 409)

        # Refund the 200 overpayment in two partial vouchers.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/refunds",
            {"request_id": "ref-1", "owner_id": "A", "amount_cents": 150,
             "refund_id": "ref-1", "reference": "VOUCHER-A"},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["owner_totals"]["recoverable_cents"], 50)
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/refunds",
            {"request_id": "ref-2", "owner_id": "A", "amount_cents": 50,
             "refund_id": "ref-2"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(body["owner_totals"]["recoverable_cents"], 0)
        self.assertEqual(body["owner_totals"]["net_paid_cents"], 800)
        self.assertEqual(body["owner_totals"]["refunded_cents"], 200)

        # One more cent over the remaining cap is rejected.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/refunds",
            {"request_id": "ref-3", "owner_id": "A", "amount_cents": 1},
        )
        self.assertEqual(status, 422)

        # B can now be paid its 200; issuing and failing a bank result frees
        # the capacity again without touching net paid.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/payments",
            {"request_id": "pay-2", "owner_id": "B",
             "amount_cents": 200, "instruction_id": "pay-2"},
        )
        self.assertEqual(status, 201)
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/payments/pay-2/bank-result",
            {"request_id": "bk-3", "result": "failed"},
        )
        self.assertIn(status, (200, 201))
        self.assertEqual(body["instruction"]["status"], "failed")
        self.assertEqual(body["owner_totals"]["net_paid_cents"], 0)
        self.assertEqual(body["owner_totals"]["payable_cents"], 200)

        # Final reconciliation and historical bills are both readable; bill 1
        # remains the original immutable snapshot.
        status, rec, _ = self.request("GET", "/sessions/fin-show/reconciliation")
        self.assertEqual(status, 200)
        self.assertEqual(rec["bill_count"], 2)
        self.assertEqual(len(rec["instructions"]), 2)
        self.assertEqual(len(rec["refunds"]), 2)
        status, listing, _ = self.request(
            "GET", "/sessions/fin-show/royalty-bills"
        )
        self.assertEqual(status, 200)
        self.assertEqual([b["bill_seq"] for b in listing["bills"]], [1, 2])
        status, first_again, _ = self.request(
            "GET", "/sessions/fin-show/royalty-bills/1"
        )
        self.assertEqual(
            first_again["bill"]["shares_cents"], {"A": 1000, "B": 0}
        )
        status, payments, _ = self.request(
            "GET", "/sessions/fin-show/payments"
        )
        self.assertEqual(
            sorted(item["status"] for item in payments["instructions"]),
            ["failed", "succeeded"],
        )
        status, refunds, _ = self.request("GET", "/sessions/fin-show/refunds")
        self.assertEqual(
            [item["refund_id"] for item in refunds["refunds"]],
            ["ref-1", "ref-2"],
        )

    def test_zero_weight_first_bill_then_late_confirmation_allocation(self
                                                                        ) -> None:
        # Drive the show but confirm nothing before the first bill.
        self.advance("op-1", 0, 1000)
        self.advance("op-2", 1, 2000)
        self.advance("op-3", 2, 3000)
        self._register_contract(budget=250)

        status, body, _ = self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-empty"},
        )
        self.assertEqual(status, 201, body)
        bill = body["bill"]
        self.assertFalse(bill["allocated"])
        self.assertEqual(bill["total_weight"], 0)
        self.assertEqual(bill["shares_cents"], {"A": 0, "B": 0})

        # Late confirmation then a re-bill allocates the full budget within
        # the same locked range.
        for seq in (1, 2, 3, 4, 5):
            self.confirm("S1", seq)
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-filled"},
        )
        self.assertEqual(status, 201)
        bill = body["bill"]
        self.assertTrue(bill["allocated"])
        self.assertEqual(sum(bill["shares_cents"].values()), 250)
        self.assertEqual(bill["shares_cents"]["A"], 250)
        # First bill remains an unallocated snapshot.
        status, first, _ = self.request(
            "GET", "/sessions/fin-show/royalty-bills/1"
        )
        self.assertFalse(first["bill"]["allocated"])

    def test_restart_preserves_contract_bills_and_in_flight_payments(self
                                                                      ) -> None:
        self._drive_show_and_confirm_s1()
        self._register_contract()
        self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-1"},
        )
        self.request(
            "POST", "/sessions/fin-show/payments",
            {"request_id": "pay-1", "owner_id": "A",
             "amount_cents": 300, "instruction_id": "pay-restart"},
        )
        # A late confirmation exists before the restart.
        self.confirm("S2", 2)

        self.restart_server()

        # Contract, bills and the in-flight instruction all survived.
        status, contract, _ = self.request(
            "GET", "/sessions/fin-show/royalty-contract"
        )
        self.assertEqual(status, 200)
        self.assertEqual(contract["contract"]["budget_cents"], 1000)
        status, payments, _ = self.request(
            "GET", "/sessions/fin-show/payments/pay-restart"
        )
        self.assertEqual(status, 200)
        self.assertEqual(payments["instruction"]["status"], "in_flight")

        # A new bill picks up the late confirmation under the original lock.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-2"},
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["bill"]["weights"]["B"], 2000)

        # The bank settles the surviving instruction after the restart.
        status, body, _ = self.request(
            "POST", "/sessions/fin-show/payments/pay-restart/bank-result",
            {"request_id": "bk-after", "result": "succeeded"},
        )
        self.assertIn(status, (200, 201))
        self.assertEqual(body["instruction"]["status"], "succeeded")

        # Replaying a pre-restart finance request id returns its first result.
        status, replay, headers = self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "1")
        self.assertEqual(replay["bill"]["bill_seq"], 1)

    def test_concurrent_identical_finance_writes_collapse(self) -> None:
        self._drive_show_and_confirm_s1()
        self._register_contract()
        self.request(
            "POST", "/sessions/fin-show/royalty-bills",
            {"request_id": "bill-1"},
        )
        raw = json.dumps({
            "request_id": "same-pay", "owner_id": "A",
            "amount_cents": 9, "instruction_id": "pay-race",
        }).encode("utf-8")
        results = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def worker() -> None:
            barrier.wait()
            req = urllib.request.Request(
                f"{self.base}/sessions/fin-show/payments",
                data=raw,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    with lock:
                        results.append((resp.status, resp.headers.get(
                            "X-Idempotent-Replay"), body))
            except urllib.error.HTTPError as exc:
                with lock:
                    results.append((exc.code, None, json.loads(exc.read())))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(results), 8)
        self.assertTrue(all(status == 200 or status == 201
                            for status, _, _ in results))
        self.assertEqual(sum(1 for _, flag, _ in results if flag == "1"), 7)
        status, payments, _ = self.request(
            "GET", "/sessions/fin-show/payments"
        )
        self.assertEqual(len(payments["instructions"]), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
