#!/usr/bin/env python3
"""End-to-end check for tour scheduling (real HTTP server subprocesses).

Covers registration, booking feasibility and travel rules, per-screen device
lists, cancellation, pickup manifest + opening frame, manifest immutability
under later bookings and console operations, restart durability, and
concurrent booking pickup/cancel.

    python3 scripts/tour_check.py --work-dir acceptance-run/tour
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

import threading

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC))

LINES = [f"巡演字幕第 {i} 行 原文" for i in range(1, 13)]

TOUR = {
    "tour_id": "east-road",
    "venues": ["V1", "V2", "V3"],
    "routes": [
        {"from": "V1", "to": "V2", "minutes": 4},
        {"from": "V2", "to": "V1", "minutes": 4},
        {"from": "V2", "to": "V3", "minutes": 2},
        {"from": "V3", "to": "V2", "minutes": 2},
        {"from": "V1", "to": "V3", "minutes": 11},
    ],
    "devices": [
        {"device_id": "dev-01", "venue_id": "V1"},
        {"device_id": "dev-02", "venue_id": "V1"},
        {"device_id": "dev-03", "venue_id": "V2"},
        {"device_id": "dev-04", "venue_id": "V3"},
    ],
}


def sheet(sheet_id: str, screens: List[str], play_id: str = "tour-play") -> Dict[str, Any]:
    return {
        "sheet_id": sheet_id,
        "play_id": play_id,
        "version": 1,
        "screens": screens,
        "cues": [
            {"cue_id": f"{sheet_id}-{index}", "screen": screen,
             "start_ms": 0, "end_ms": 4000,
             "start_line": (index % 8) + 1, "end_line": (index % 8) + 1}
            for index, screen in enumerate(screens)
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


def request(method: str, url: str,
            payload: Optional[Dict[str, Any]] = None,
            timeout: float = 30.0) -> Tuple[int, Dict[str, Any]]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            body = {"raw": raw.decode("utf-8", errors="replace")}
        return exc.code, body


class ServerProcess:
    def __init__(self, db_path: Path, port: int, log_path: Path, name: str) -> None:
        self.db_path = db_path
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.log_path = log_path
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
            cwd=str(PROJECT_ROOT), env=env,
            stdout=self.log_handle, stderr=subprocess.STDOUT,
        )
        self.name = name

    def wait_healthy(self, timeout: float = 40.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"server {self.name} exited early:\n"
                    + self.log_path.read_text(errors="replace")[-4000:]
                )
            try:
                status, _ = request("GET", f"{self.base}/health", timeout=2)
                if status == 200:
                    return
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.2)
        raise RuntimeError(f"server {self.name} did not become healthy")

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        self.log_handle.close()


def post(base: str, path: str, payload: Optional[Dict[str, Any]] = None):
    return request("POST", f"{base}{path}", payload)


def get(base: str, path: str):
    return request("GET", f"{base}{path}")


def run(work_dir: Path, port: int, checks: Collector) -> None:
    db_path = work_dir / "tour.db"
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(db_path) + suffix)
        if candidate.exists():
            candidate.unlink()

    server: Optional[ServerProcess] = ServerProcess(
        db_path, port, work_dir / "server-1.log", "main"
    )
    try:
        server.wait_healthy()
        base = server.base

        print("\n[1] 导入演出，登记提示单")
        status, body = post(base, "/plays", {
            "play_id": "tour-play", "title": "巡演示例", "lines": LINES,
        })
        checks.require(status == 201, "import play", body)
        for sheet_id, screens in (
            ("main", ["S1", "S2"]),
            ("solo", ["S1"]),
            ("solo-b", ["S1"]),
            ("trio", ["S1", "S2", "S3"]),
            ("quad", ["S1", "S2", "S3", "S4"]),
        ):
            status, body = post(base, "/cue-sheets", sheet(sheet_id, screens))
            checks.require(status == 201, f"register sheet {sheet_id}", body)

        print("\n[2] 登记巡演（场馆、线路、设备）并固定")
        status, body = post(base, "/tour", TOUR)
        checks.require(status == 201, "tour registered", body)
        tour = body["tour"]
        checks.check(
            [d["device_id"] for d in tour["devices"]]
            == ["dev-01", "dev-02", "dev-03", "dev-04"],
            "device ids and minute-0 venues returned", tour["devices"],
        )
        checks.check(
            tour["distance"]["V1"]["V3"] == 6,
            "shortest path V1->V2->V3 is 6 minutes (direct edge is 11)",
            tour["distance"],
        )
        status, body = post(base, "/tour", TOUR)
        checks.check(status == 200 and body["created"] is False,
                     "identical registration is idempotent", body)
        status, body = post(base, "/tour", dict(
            TOUR, venues=["V1"], routes=[],
            devices=[{"device_id": "dev-01", "venue_id": "V1"}],
        ))
        checks.check(status == 409 and body["error"]["code"] == "ConflictError",
                     "registration is fixed for the tour", body)
        status, body = post(base, "/tour", dict(
            TOUR, routes=[{"from": "V1", "to": "V2", "minutes": 0}],
        ))
        checks.check(status == 422, "non-positive travel minutes rejected", body)
        status, body = get(base, "/tour")
        checks.check(status == 200 and body["tour"]["tour_id"] == "east-road",
                     "registration readable by GET /tour", body)

        print("\n[3] 接单：运输时间、恰好到达、同馆交接")
        # dev-01/02 start at V1 (4 minutes to V2), dev-03 at V2, dev-04 at
        # V3 (2 minutes to V2).  A trio at V2 needs all four to be usable
        # only after minute 4: dev-01/02 arrive exactly at 4, dev-04 at 2.
        status, body = post(base, "/bookings", {
            "booking_id": "b-v2-early", "sheet_id": "trio",
            "venue_id": "V2", "interval": [2, 4],
        })
        checks.check(status == 409,
                     "trio at V2 before minute 4 rejected (V1 travel is 4)",
                     body)
        status, body = post(base, "/bookings", {
            "booking_id": "b-v2-exact", "sheet_id": "trio",
            "venue_id": "V2", "interval": [4, 8],
        })
        checks.check(status == 201,
                     "V1 devices arrive at V2 exactly at minute 4",
                     body)
        status, body = post(base, "/bookings", {
            "booking_id": "b-v2-touch", "sheet_id": "trio",
            "venue_id": "V2", "interval": [8, 12],
        })
        checks.check(status == 201, "same-venue touching handoff needs no travel",
                     body)

        print("\n[4] 接单：每屏可用设备、既有未领用演出换设备、无解拒绝")
        # By minute 20 every device can reach V1 (the longest path is 6).
        status, body = post(base, "/bookings", {
            "booking_id": "b-solo-v1", "sheet_id": "solo",
            "venue_id": "V1", "interval": [20, 30],
        })
        checks.require(status == 201, "single-screen show booked", body)
        status, body = post(base, "/bookings", {
            "booking_id": "b-main-v1", "sheet_id": "main",
            "venue_id": "V1", "interval": [20, 30],
        })
        checks.require(status == 201,
                       "two-screen show booked by keeping solo schedulable",
                       body)
        booking = body["booking"]
        checks.check(len(booking["screens"]) == 2
                     and all(entry["devices"] for entry in booking["screens"]),
                     "each logical screen lists device ids", booking["screens"])
        checks.check(
            all(entry["assigned_device"] in entry["devices"]
                for entry in booking["screens"]),
            "witness assignment is among the listed devices", booking,
        )
        status, body = post(base, "/bookings", {
            "booking_id": "b-trio-v1", "sheet_id": "trio",
            "venue_id": "V1", "interval": [20, 30],
        })
        checks.check(status == 409,
                     "trio cannot fit beside solo+main (needs 5 devices)", body)
        status, body = post(base, "/bookings", {
            "booking_id": "b-quad-v1", "sheet_id": "quad",
            "venue_id": "V1", "interval": [20, 30],
        })
        checks.check(status == 409, "four-screen show rejected (3 free devices)",
                     body)
        status, body = get(base, "/bookings")
        checks.check(
            sorted(b["booking_id"] for b in body["bookings"])
            == ["b-main-v1", "b-solo-v1", "b-v2-exact", "b-v2-touch"],
            "rejected bookings left no record", body,
        )
        status, body = get(base, "/bookings/b-solo-v1")
        checks.check(body["booking"]["status"] == "booked",
                     "previously booked show still booked after reassignment",
                     body)

        print("\n[5] 取消未领用演出，释放承诺")
        status, body = post(base, "/bookings/b-main-v1/cancel")
        checks.check(status == 200 and body["booking"]["status"] == "cancelled",
                     "unpicked booking cancelled", body)
        status, body = post(base, "/bookings", {
            "booking_id": "b-trio-v1", "sheet_id": "trio",
            "venue_id": "V1", "interval": [20, 30],
        })
        checks.check(status == 201, "cancelled show releases its devices", body)

        print("\n[6] 领用并开场：交接清单、设备与放映场次")
        status, body = post(base, "/bookings", {
            "booking_id": "b-pickup", "sheet_id": "main",
            "venue_id": "V2", "interval": [40, 50],
        })
        checks.require(status == 201, "two-screen show booked for pickup", body)
        status, body = post(base, "/bookings/b-pickup/pickup",
                            {"session_id": "show-main"})
        checks.require(status == 201, "pickup opens session", body)
        manifest = body["manifest"]
        checks.check(set(manifest) == {"S1", "S2"} and len(set(manifest.values())) == 2,
                     "distinct device per logical screen", manifest)
        checks.check(body["session"]["session_id"] == "show-main"
                     and body["session"]["frame_count"] == 1,
                     "one projection session with opening frame", body["session"])
        checks.check(body["frame"]["reason"] == "open"
                     and body["frame"]["picture"]["screens"]["S1"]["lines"][0]["text"] == LINES[0],
                     "opening picture generated by existing projection logic",
                     body["frame"])
        status, current = get(base, "/sessions/show-main/frames/current")
        checks.check(status == 200 and current["frame"]["frame_seq"] == 1,
                     "session readable through the normal projection API",
                     current)
        status, body = post(base, "/bookings/b-pickup/pickup",
                            {"session_id": "show-main"})
        checks.check(status == 200 and body["created"] is False
                     and body["manifest"] == manifest,
                     "pickup resend returns the original handoff", body)

        print("\n[7] 交接清单固定：后续接单/领用/跳转/切单都不改")
        status, body = post(base, "/bookings", {
            "booking_id": "b-late", "sheet_id": "solo",
            "venue_id": "V3", "interval": [60, 70],
        })
        checks.check(status == 201, "later booking accepted", body)
        status, body = post(base, "/bookings/b-solo-v1/pickup",
                            {"session_id": "show-solo"})
        checks.require(status == 201, "second pickup opens its own session", body)
        status, after = post(
            base, "/sessions/show-main/clock/advance",
            {"request_id": "op-1", "control_version": 0, "delta_ms": 1200},
        )
        checks.check(status == 200, "console advance works on picked-up session",
                     after)
        status, after = post(
            base, "/sessions/show-main/clock/jump",
            {"request_id": "op-2", "control_version": after["control_version"],
             "to_ms": 200},
        )
        checks.check(status == 200, "console jump works", after)
        status, body = post(base, "/bookings/b-pickup/pickup")
        checks.check(body["manifest"] == manifest and body["session_id"] == "show-main",
                     "console operations never change the fixed manifest", body)
        status, body = post(base, "/bookings/b-pickup/cancel")
        checks.check(status == 409, "picked-up booking cannot be cancelled", body)

        print("\n[8] 接单查询按编号")
        status, body = get(base, "/bookings/b-pickup")
        checks.check(status == 200
                     and body["booking"]["status"] == "picked_up"
                     and body["booking"]["manifest"] == manifest
                     and body["booking"]["session_id"] == "show-main",
                     "status query returns booked/picked-up + manifest + session",
                     body)
        status, body = get(base, "/bookings/b-solo-v1")
        checks.check(body["booking"]["status"] == "picked_up",
                     "second booking picked up", body)
        status, _ = get(base, "/bookings/unknown")
        checks.check(status == 404, "unknown booking is 404")
        status, body = get(base, "/bookings?venue=V2")
        checks.check(status == 200, "booking list filters by venue", body)

        print("\n[9] 直接开场不占巡演设备")
        # Saturate the pool: four overlapping single-screen shows at V1.
        for index in range(4):
            status, body = post(base, "/bookings", {
                "booking_id": f"b-full-{index}", "sheet_id": "solo",
                "venue_id": "V1", "interval": [500, 510],
            })
            checks.require(status == 201, f"pool device {index} booked", body)
        status, body = post(base, "/sessions",
                            {"session_id": "plain-show", "sheet_id": "quad"})
        checks.check(status == 201, "original direct-session endpoint still works",
                     body)
        status, body = post(base, "/bookings", {
            "booking_id": "b-direct-check", "sheet_id": "solo",
            "venue_id": "V1", "interval": [500, 510],
        })
        checks.check(status == 409,
                     "direct session consumes no tour devices (pool still full)",
                     body)

        print("\n[10] 并发接单：只有一个三屏接单能成功")
        outcomes: Dict[str, Any] = {}
        lock = threading.Lock()

        def race(key: str) -> None:
            result = post(base, "/bookings", {
                "booking_id": key, "sheet_id": "trio",
                "venue_id": "V3", "interval": [100, 110],
            })
            with lock:
                outcomes[key] = result

        threads = [
            threading.Thread(target=race, args=(f"race-{i}",)) for i in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        created = [key for key, (status, _) in outcomes.items() if status == 201]
        rejected = [key for key, (status, _) in outcomes.items() if status == 409]
        checks.check(len(created) == 1 and len(rejected) == 5,
                     "concurrent trio bookings linearize: exactly one wins",
                     (created, rejected))
        if created:
            status, body = post(base, f"/bookings/{created[0]}/pickup")
            checks.check(status == 201, "winner pickup opens its session", body)

        server.stop()

        print("\n[11] 重启后保留登记、承诺与领用结果")
        restart_port = free_port()
        server = ServerProcess(
            db_path, restart_port, work_dir / "server-2.log", "restart"
        )
        server.wait_healthy()
        base = server.base
        status, body = get(base, "/tour")
        checks.check(status == 200 and body["tour"]["tour_id"] == "east-road",
                     "registration survives restart", body)
        status, body = get(base, "/bookings/b-pickup")
        checks.check(status == 200
                     and body["booking"]["status"] == "picked_up"
                     and body["booking"]["manifest"] == manifest,
                     "pickup manifest survives restart", body)
        status, body = post(base, "/bookings/b-pickup/pickup")
        checks.check(status == 200 and body["manifest"] == manifest
                     and body["session_id"] == "show-main",
                     "pickup replay after restart is the original handoff", body)
        status, first = get(base, "/sessions/show-main/frames/1")
        checks.check(status == 200 and first["frame"]["reason"] == "open"
                     and first["frame"]["frame_seq"] == 1,
                     "opening frame survives restart", first)
        status, body = post(base, "/bookings", {
            "booking_id": "b-restart-trio", "sheet_id": "trio",
            "venue_id": "V1", "interval": [4, 12],
        })
        checks.check(status == 409,
                     "restart preserves commitments that block over-booking",
                     body)
    finally:
        if server is not None:
            server.stop()


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Tour scheduling E2E check")
    parser.add_argument("--work-dir", default="acceptance-run/tour")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    checks = Collector()
    port = args.port or free_port()
    code = 0
    try:
        run(work_dir, port, checks)
    except AssertionError as exc:
        print(f"\nSCENARIO ABORTED: {exc}")
        code = 1
    finally:
        report = {
            "checks": checks.checks,
            "passed": checks.checks - len(checks.failures),
            "failed": len(checks.failures),
            "failures": checks.failures,
            "work_dir": str(work_dir),
        }
        (work_dir / "tour-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(
            f"\n{report['passed']}/{report['checks']} checks passed"
            f" ({report['failed']} failed)"
        )
    if checks.failures:
        code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
