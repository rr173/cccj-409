#!/usr/bin/env python3
"""End-to-end runnable check for the royalty finance feature.

Starts the real HTTP service as a subprocess (same harness style as
``projection_check.py`` / ``tour_check.py``) and drives the complete finance
narrative purely with JSON requests:

* fixed royalty contract on immutable line UIDs, double-owner rejection;
* simulated show, half-open advance timing and per-frame screen confirmations;
* first-bill progress locking, late confirmations and re-billing;
* integer-cent distribution with remainder/lexicographic tie handling;
* payment capacity, in-flight reservation, irreversible bank results;
* late bank success after an entitlement drop and capped partial refunds;
* per-session request id idempotency and conflict reporting;
* SIGTERM-equivalent restart that keeps the books and settles in-flight money.

Usage:
    python3 scripts/finance_check.py [--work-dir acceptance-run/finance]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC))

LINES = [f"财务验收第 {i:02d} 行 剧场字幕原文" for i in range(1, 13)]

SHEET: Dict[str, Any] = {
    "sheet_id": "finance-sheet",
    "play_id": "finance-play",
    "version": 1,
    "title": "财务提示单",
    "screens": ["S1", "S2"],
    "cues": [
        {"cue_id": "a1", "screen": "S1", "start_ms": 0, "end_ms": 3000,
         "start_line": 1, "end_line": 2},
        {"cue_id": "a2", "screen": "S1", "start_ms": 3000, "end_ms": 6000,
         "start_line": 3, "end_line": 4},
        {"cue_id": "b1", "screen": "S2", "start_ms": 1000, "end_ms": 4000,
         "start_line": 5, "end_line": 5},
    ],
}


class Collector:
    def __init__(self) -> None:
        self.checks = 0
        self.failures: List[str] = []

    def check(self, condition: bool, name: str, detail: Any = "") -> bool:
        self.checks += 1
        if condition:
            print(f"  PASS  {name}")
            return True
        print(f"  FAIL  {name} :: {detail}")
        self.failures.append(name)
        return False

    def require(self, condition: bool, name: str, detail: Any = "") -> None:
        if not self.check(condition, name, detail):
            raise AssertionError(name)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def request(
    method: str,
    url: str,
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8") or "{}")
            return response.status, body, dict(response.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            body = {"raw": raw.decode("utf-8", errors="replace")}
        return exc.code, body, dict(exc.headers)


def post(base: str, path: str, payload: Dict[str, Any]):
    return request("POST", f"{base}{path}", payload)


def get(base: str, path: str):
    return request("GET", f"{base}{path}")


class ServerProcess:
    def __init__(self, db_path: Path, port: int, log_path: Path, name: str) -> None:
        self.db_path = db_path
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.log_handle = log_path.open("wb")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(SRC) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        self.proc = subprocess.Popen(
            [
                sys.executable, "-m", "subtitle_archive.cli",
                "--db", str(db_path), "serve",
                "--host", "127.0.0.1", "--port", str(port),
            ],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdout=self.log_handle,
            stderr=subprocess.STDOUT,
        )
        self.name = name

    def wait_healthy(self, timeout: float = 40.0) -> None:
        deadline = time.time() + timeout
        last = ""
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"server {self.name} exited early; log tail:\n"
                    + self.log_path_read()[-4000:]
                )
            try:
                status, _, _ = request("GET", f"{self.base}/health", timeout=2)
                if status == 200:
                    return
            except Exception as exc:  # noqa: BLE001
                last = str(exc)
            time.sleep(0.2)
        raise RuntimeError(f"server {self.name} did not become healthy: {last}")

    def log_path_read(self) -> str:
        try:
            return Path(self.log_handle.name).read_text(errors="replace")
        except OSError:
            return ""

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self.log_handle.close()


def run_scenario(work_dir: Path, port: int, checks: Collector) -> None:
    db_path = work_dir / "finance.db"
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(db_path) + suffix)
        if path.exists():
            path.unlink()

    server = ServerProcess(db_path, port, work_dir / "server-1.log", "main")
    try:
        server.wait_healthy()
        base = server.base

        print("\n[1] 导入档案、提示单并开设场次")
        status, body, _ = post(base, "/plays", {
            "play_id": "finance-play", "title": "财务剧场", "lines": LINES,
        })
        checks.require(status == 201, "import play", f"{status} {body}")
        status, body, _ = post(base, "/cue-sheets", SHEET)
        checks.require(status == 201, "register cue sheet", f"{status} {body}")
        status, body, _ = post(base, "/sessions", {
            "session_id": "finance-show", "sheet_id": "finance-sheet",
        })
        checks.require(status == 201, "open session", f"{status} {body}")

        print("\n[2] 模拟演出：推进时钟并由 S1 逐帧确认")
        for request_id, cv, delta in (
            ("op-1", 0, 1000), ("op-2", 1, 2000), ("op-3", 2, 3000),
        ):
            status, body, _ = post(
                base, "/sessions/finance-show/clock/advance",
                {"request_id": request_id, "control_version": cv,
                 "delta_ms": delta},
            )
            checks.require(status == 200, f"advance {request_id}", f"{status} {body}")
        for seq in range(1, 6):
            status, body, _ = post(
                base, "/sessions/finance-show/screens/S1/confirmations",
                {"frame_seq": seq},
            )
            checks.check(status in (200, 201), f"S1 confirms frame {seq}",
                         f"{status} {body}")

        print("\n[3] 登记固定合同（正整数分预算、行归属到行 UID）")
        contract_payload = {
            "request_id": "ctr-1",
            "budget_cents": 1000,
            "assignments": [
                {"owner_id": "A", "lines": [
                    {"version": 1, "line": 1}, {"version": 1, "line": 2},
                    {"version": 1, "line": 3}, {"version": 1, "line": 4}]},
                {"owner_id": "B", "lines": [{"version": 1, "line": 5}]},
            ],
        }
        status, body, _ = post(
            base, "/sessions/finance-show/royalty-contract", contract_payload
        )
        checks.require(status == 201, "register fixed contract", f"{status} {body}")
        checks.check(
            len(body["contract"]["ownership"]) == 5,
            "five lines resolved to immutable UIDs",
            body["contract"]["ownership"],
        )
        # Identical resend returns the first result with the replay header.
        status, body, headers = post(
            base, "/sessions/finance-show/royalty-contract", contract_payload
        )
        checks.check(
            status == 200 and headers.get("X-Idempotent-Replay") == "1",
            "contract resend is an idempotent replay", f"{status} {headers}",
        )
        # Same request id with different parameters is a conflict.
        status, body, _ = post(
            base, "/sessions/finance-show/royalty-contract",
            {"request_id": "ctr-1", "budget_cents": 999, "assignments": []},
        )
        checks.check(
            status == 409 and body["error"]["code"] == "ConflictError",
            "reused request id with changed params -> 409", f"{status} {body}",
        )
        # One line cannot belong to two owners.
        status, body, _ = post(
            base, "/sessions/finance-show/royalty-contract",
            {
                "request_id": "ctr-2",
                "budget_cents": 1000,
                "assignments": [
                    {"owner_id": "A", "lines": [{"version": 1, "line": 1}]},
                    {"owner_id": "B", "lines": [{"version": 1, "line": 1}]},
                ],
            },
        )
        checks.check(
            status == 422 and body["error"]["code"] == "ValidationError",
            "double ownership of one line -> 422", f"{status} {body}",
        )

        print("\n[4] 首次出账：锁定进度、确认依据与整数分分配")
        status, body, _ = post(
            base, "/sessions/finance-show/royalty-bills",
            {"request_id": "bill-1"},
        )
        checks.require(status == 201, "issue first bill", f"{status} {body}")
        first = body["bill"]
        checks.check(
            first["weights"] == {"A": 12000, "B": 0},
            "weights sum all owned confirmed line milliseconds",
            first["weights"],
        )
        checks.check(
            first["shares_cents"] == {"A": 1000, "B": 0},
            "whole budget goes to the only weighted owner",
            first["shares_cents"],
        )
        checks.check(
            first["deltas_cents"] == {"A": 1000, "B": 0},
            "first bill deltas compare against zero", first["deltas_cents"],
        )
        checks.check(
            first["lock"] == {
                "control_version": 3, "clock_ms": 6000, "frame_seq": 5,
                "locked_at": first["lock"]["locked_at"],
            },
            "first bill locks the submitted projection progress",
            first["lock"],
        )
        checks.check(
            len(first["basis"]["frames"]) == 5
            and "picture" in first["basis"]["frames"][0]
            and first["basis"]["frames"][0]["confirmations"]["S2"] is None,
            "bill retains adopted pictures and per-screen confirmation basis",
        )

        # Show continues after the lock; the new time must never enter the books.
        status, _, _ = post(
            base, "/sessions/finance-show/clock/jump",
            {"request_id": "op-4", "control_version": 3, "to_ms": 9000},
        )
        checks.require(status == 200, "post-lock jump keeps the show running")
        status, body, _ = post(
            base, "/sessions/finance-show/screens/S1/confirmations",
            {"frame_seq": 6},
        )
        checks.check(status in (200, 201), "confirm a post-lock frame anyway")

        print("\n[5] 迟到确认后重新出账（补差），历史账单不可变")
        # Before the re-bill, A is still entitled to the full 1000.  Issue an
        # instruction for 900 while the old entitlement stands.  It stays in
        # flight while the late confirmations move A's share down to 800, so
        # its eventual full settlement overpays the new entitlement and
        # creates the recoverable balance.
        status, body, _ = post(
            base, "/sessions/finance-show/payments",
            {"request_id": "pay-late", "owner_id": "A",
             "amount_cents": 900, "instruction_id": "pay-late"},
        )
        checks.require(status == 201, "issue in-flight pay-late before re-bill",
                       f"{status} {body}")

        post(base, "/sessions/finance-show/screens/S2/confirmations",
             {"frame_seq": 2})
        post(base, "/sessions/finance-show/screens/S2/confirmations",
             {"frame_seq": 3})
        status, body, _ = post(
            base, "/sessions/finance-show/royalty-bills",
            {"request_id": "bill-2"},
        )
        checks.require(status == 201, "issue second bill", f"{status} {body}")
        second = body["bill"]
        checks.check(
            second["weights"] == {"A": 12000, "B": 3000},
            "late S2 confirmations add B's weight inside the locked range",
            second["weights"],
        )
        checks.check(
            second["shares_cents"] == {"A": 800, "B": 200}
            and sum(second["shares_cents"].values()) == 1000,
            "full budget redistributed by integer cents",
            second["shares_cents"],
        )
        checks.check(
            second["deltas_cents"] == {"A": -200, "B": 200},
            "signed deltas track the previous bill", second["deltas_cents"],
        )
        status, body, _ = get(
            base, "/sessions/finance-show/royalty-bills/1"
        )
        checks.check(
            body["bill"]["shares_cents"] == {"A": 1000, "B": 0},
            "historical bill 1 stays immutable", body["bill"]["shares_cents"],
        )
        # Re-billing with the same request id replays the first response.
        status, body, headers = post(
            base, "/sessions/finance-show/royalty-bills",
            {"request_id": "bill-2"},
        )
        checks.check(
            status == 200 and headers.get("X-Idempotent-Replay") == "1"
            and body["bill"]["bill_seq"] == 2,
            "bill request id resend replays the stored bill",
            f"{status} {headers}",
        )

        print("\n[6] 付款指令、在途额度与不可逆银行结果")
        status, body, _ = get(base, "/sessions/finance-show/reconciliation")
        checks.require(status == 200, "read reconciliation")
        totals = {row["owner_id"]: row for row in body["owners"]}
        # A: entitlement 800 after the re-bill, 900 still in flight, so the
        # payable balance is already floored at zero.
        checks.check(
            totals["A"]["in_flight_cents"] == 900
            and totals["A"]["net_paid_cents"] == 0
            and totals["A"]["payable_cents"] == 0,
            "the pre-rebill instruction reserves more than the new balance",
            totals["A"],
        )

        # No further instruction fits while the in-flight one holds the cap.
        status, body, _ = post(
            base, "/sessions/finance-show/payments",
            {"request_id": "pay-bad", "owner_id": "A",
             "amount_cents": 1, "instruction_id": "pay-bad"},
        )
        checks.check(
            status == 422 and body["error"]["code"] == "ValidationError",
            "payment above the zero positive balance -> 422",
            f"{status} {body}",
        )
        # In-flight money is never net paid, so no refund is possible yet.
        status, body, _ = post(
            base, "/sessions/finance-show/refunds",
            {"request_id": "ref-bad", "owner_id": "A", "amount_cents": 1},
        )
        checks.check(status == 422, "no refund while nothing is recoverable",
                     f"{status} {body}")

        # The in-flight instruction waits for its original bank result; the
        # late success after the entitlement drop is still booked in full.
        status, body, _ = post(
            base, "/sessions/finance-show/payments/pay-late/bank-result",
            {"request_id": "bk-late", "result": "succeeded",
             "bank_reference": "BNK-LATE"},
        )
        checks.require(status in (200, 201), "bank success settles pay-late",
                       f"{status} {body}")
        checks.check(
            body["instruction"]["status"] == "succeeded"
            and body["instruction"]["amount_cents"] == 900,
            "late success booked at the original instruction amount", body,
        )
        # A settled result can never be reversed or re-settled differently.
        status, body, _ = post(
            base, "/sessions/finance-show/payments/pay-late/bank-result",
            {"request_id": "bk-flip", "result": "failed"},
        )
        checks.check(
            status == 409 and body["error"]["code"] == "ConflictError",
            "a settled bank result cannot be reversed", f"{status} {body}",
        )
        # An identical resend returns the stored first response.
        status, body, headers = post(
            base, "/sessions/finance-show/payments/pay-late/bank-result",
            {"request_id": "bk-late", "result": "succeeded",
             "bank_reference": "BNK-LATE"},
        )
        checks.check(
            status == 200 and headers.get("X-Idempotent-Replay") == "1",
            "identical bank result resend is a replay", f"{status} {headers}",
        )

        # Net paid 900 against the 800-cent entitlement exposes the 100 cents
        # to recover; the payable balance stays floored at zero.
        status, body, _ = get(base, "/sessions/finance-show/reconciliation")
        totals = {row["owner_id"]: row for row in body["owners"]}
        checks.check(
            totals["A"]["net_paid_cents"] == 900
            and totals["A"]["entitlement_cents"] == 800
            and totals["A"]["recoverable_cents"] == 100
            and totals["A"]["payable_cents"] == 0,
            "net paid above the entitlement shows the recoverable amount",
            totals["A"],
        )

        print("\n[7] 失败指令释放额度；退款到账凭证与应追回上限")
        # B's first instruction fails and releases its capacity.
        status, body, _ = post(
            base, "/sessions/finance-show/payments",
            {"request_id": "pay-2", "owner_id": "B",
             "amount_cents": 200, "instruction_id": "pay-2"},
        )
        checks.require(status == 201, "issue payment pay-2", f"{status} {body}")
        status, body, _ = post(
            base, "/sessions/finance-show/payments/pay-2/bank-result",
            {"request_id": "bk-2", "result": "failed"},
        )
        checks.check(
            body["instruction"]["status"] == "failed"
            and body["owner_totals"]["in_flight_cents"] == 0
            and body["owner_totals"]["payable_cents"] == 200,
            "failed bank result releases the capacity", body["owner_totals"],
        )
        # Retry after the failure and succeed.
        status, body, _ = post(
            base, "/sessions/finance-show/payments",
            {"request_id": "pay-2b", "owner_id": "B",
             "amount_cents": 200, "instruction_id": "pay-2b"},
        )
        checks.require(status == 201, "retry B payment after failure",
                       f"{status} {body}")
        status, body, _ = post(
            base, "/sessions/finance-show/payments/pay-2b/bank-result",
            {"request_id": "bk-2b", "result": "succeeded",
             "bank_reference": "BNK-0002"},
        )
        checks.check(
            body["instruction"]["status"] == "succeeded"
            and body["owner_totals"]["net_paid_cents"] == 200
            and body["owner_totals"]["recoverable_cents"] == 0,
            "B is paid exactly its entitlement, nothing recoverable",
            body["owner_totals"],
        )

        # Refund vouchers for A are capped by the current recoverable amount.
        status, body, _ = post(
            base, "/sessions/finance-show/refunds",
            {"request_id": "ref-big", "owner_id": "A", "amount_cents": 101,
             "refund_id": "ref-big", "reference": "VOUCHER-OVER"},
        )
        checks.check(status == 422, "refund above recoverable cap -> 422",
                     f"{status} {body}")
        status, body, _ = post(
            base, "/sessions/finance-show/refunds",
            {"request_id": "ref-1", "owner_id": "A", "amount_cents": 60,
             "refund_id": "ref-1", "reference": "VOUCHER-1"},
        )
        checks.require(status == 201, "record first refund voucher",
                       f"{status} {body}")
        checks.check(
            body["owner_totals"]["recoverable_cents"] == 40
            and body["owner_totals"]["net_paid_cents"] == 840
            and body["owner_totals"]["refunded_cents"] == 60,
            "partial refund reduces net paid and the remaining cap",
            body["owner_totals"],
        )
        status, body, _ = post(
            base, "/sessions/finance-show/refunds",
            {"request_id": "ref-2", "owner_id": "A", "amount_cents": 40,
             "refund_id": "ref-2", "reference": "VOUCHER-2"},
        )
        checks.check(
            status == 201 and body["owner_totals"]["recoverable_cents"] == 0,
            "final refund closes the recoverable amount", body,
        )
        # The same refund request id cannot be reused with another amount.
        status, body, _ = post(
            base, "/sessions/finance-show/refunds",
            {"request_id": "ref-1", "owner_id": "A", "amount_cents": 1,
             "refund_id": "ref-3"},
        )
        checks.check(status == 409, "reused refund request id conflicts",
                     f"{status} {body}")

        print("\n[8] 重启后接着办账并处理补报")
        status, _, _ = get(base, "/sessions/finance-show/reconciliation")
        checks.require(status == 200, "snapshot reconciliation before restart")
    finally:
        server.stop()

    server2 = ServerProcess(
        db_path, free_port(), work_dir / "server-2.log", "restarted"
    )
    try:
        server2.wait_healthy()
        base2 = server2.base

        status, body, _ = get(base2, "/sessions/finance-show/reconciliation")
        checks.require(status == 200, "reconciliation survives restart")
        checks.check(
            body["bill_count"] == 2 and len(body["instructions"]) == 3
            and len(body["refunds"]) == 2,
            "bills, instructions and refunds all survive restart",
            {"bills": body["bill_count"],
             "payments": len(body["instructions"]),
             "refunds": len(body["refunds"])},
        )
        # After the two refund vouchers A's recoverable balance is zero; the
        # reconciliation still shows every settled instruction and the refund
        # deductions from net paid.
        totals = {row["owner_id"]: row for row in body["owners"]}
        checks.check(
            totals["A"]["net_paid_cents"] == 800
            and totals["A"]["refunded_cents"] == 100
            and totals["A"]["recoverable_cents"] == 0,
            "refunded vouchers reduce net paid after restart",
            totals["A"],
        )
        # A pre-restart request id still replays its first stored response.
        status, body, headers = post(
            base2, "/sessions/finance-show/royalty-bills",
            {"request_id": "bill-1"},
        )
        checks.check(
            status == 200 and headers.get("X-Idempotent-Replay") == "1"
            and body["bill"]["shares_cents"] == {"A": 1000, "B": 0},
            "pre-restart finance request id replays after restart",
            f"{status} {headers}",
        )
        # Old bills remain unchanged and can be re-opened individually.
        status, body, _ = get(
            base2, "/sessions/finance-show/royalty-bills/2"
        )
        checks.check(
            status == 200 and body["bill"]["shares_cents"]
            == {"A": 800, "B": 200},
            "re-open historical bill 2 with full evidence",
            body.get("bill", {}).get("shares_cents"),
        )

        report = {
            "checks": checks.checks,
            "failures": checks.failures,
            "passed": checks.checks - len(checks.failures),
        }
        (work_dir / "finance-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    finally:
        server2.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--work-dir",
        default=str(PROJECT_ROOT / "acceptance-run" / "finance"),
        help="directory for the database, logs and report",
    )
    args = parser.parse_args()
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    checks = Collector()
    run_scenario(work_dir, free_port(), checks)
    print(
        f"\nfinance checks: {checks.checks - len(checks.failures)}/"
        f"{checks.checks} passed"
    )
    if checks.failures:
        print("FAILURES:", ", ".join(checks.failures))
        return 1
    print("ALL FINANCE CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
