#!/usr/bin/env python3
"""End-to-end runnable check for the theater projection feature.

Starts the real HTTP service as a subprocess (same harness style as
``acceptance_check.py``), drives the simulated clock and screens purely with
JSON requests, and verifies the complete specification narrative:

* cue-sheet registration validation and immutability;
* session opening at 0 with the opening frame;
* advance frame generation / merging of same-moment screen changes;
* backward jumps (single frame, reservation cancellation, repeated positions);
* reservation replacement and advance crossing sheet switches with the
  old-sheet/strictly-before-T vs new-sheet/from-T rule;
* optimistic control versions and per-session request-id idempotency;
* screen current read, cursor paging from the beginning;
* frame-scoped confirmations with one-count resends and late reports;
* concurrent identical requests collapsing to one effect;
* service restart preserving frames/cursors/confirmations;
* publishing a new archive version not switching the pinned session.

Usage:
    python3 scripts/projection_check.py [--work-dir acceptance-run/projection]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC))

LINES = [f"投影测试第 {i:02d} 行 剧场字幕原文" for i in range(1, 13)]

SHEET_A: Dict[str, Any] = {
    "sheet_id": "sheet-a",
    "play_id": "theater",
    "version": 1,
    "title": "A 单",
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

SHEET_B: Dict[str, Any] = {
    "sheet_id": "sheet-b",
    "play_id": "theater",
    "version": 1,
    "title": "B 单",
    "screens": ["S1", "S2"],
    "cues": [
        {"cue_id": "d1", "screen": "S1", "start_ms": 5000, "end_ms": 8000,
         "start_line": 6, "end_line": 7},
        {"cue_id": "d2", "screen": "S2", "start_ms": 5000, "end_ms": 6500,
         "start_line": 8, "end_line": 8},
        {"cue_id": "d3", "screen": "S2", "start_ms": 6500, "end_ms": 9000,
         "start_line": 9, "end_line": 9},
    ],
}

SHEET_C: Dict[str, Any] = {
    "sheet_id": "sheet-c",
    "play_id": "theater",
    "version": 1,
    "screens": ["S1", "S2"],
    "cues": [
        {"cue_id": "e1", "screen": "S1", "start_ms": 5000, "end_ms": 10000,
         "start_line": 10, "end_line": 11},
    ],
}

BLANK_D: Dict[str, Any] = {
    "sheet_id": "blank-d",
    "play_id": "theater",
    "version": 1,
    "screens": ["S1", "S2"],
    "cues": [],
}

EXPECTED_TIMELINE: List[Tuple[int, int, str, str]] = [
    (1, 0, "open", "sheet-a"),
    (2, 1000, "advance", "sheet-a"),
    (3, 3000, "advance", "sheet-a"),
    (4, 4000, "advance", "sheet-a"),
    (5, 6000, "advance", "sheet-a"),
    (6, 5000, "jump", "sheet-a"),
    (7, 6000, "advance", "sheet-a"),
    (8, 7000, "switch", "sheet-b"),
    (9, 8000, "advance", "sheet-b"),
    (10, 9000, "advance", "sheet-b"),
    (11, 7000, "jump", "sheet-b"),
]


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
            raw = response.read()
            body = json.loads(raw.decode("utf-8") or "{}")
            return response.status, body, dict(response.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError:
            body = {"raw": raw.decode("utf-8", errors="replace")}
        return exc.code, body, dict(exc.headers)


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
        log = self.log_handle.name
        try:
            return Path(log).read_text(errors="replace")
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


def post(base: str, path: str, payload: Dict[str, Any]):
    return request("POST", f"{base}{path}", payload)


def get(base: str, path: str):
    return request("GET", f"{base}{path}")


def run_scenario(work_dir: Path, port: int, checks: Collector) -> None:
    db_path = work_dir / "projection.db"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()

    server: Optional[ServerProcess] = ServerProcess(
        db_path, port, work_dir / "server-1.log", "main"
    )
    try:
        server.wait_healthy()
        base = server.base

        print("\n[1] 导入档案演出（HTTP /plays）")
        status, body, _ = post(base, "/plays", {
            "play_id": "theater", "title": "示例剧场", "lines": LINES,
        })
        checks.require(status == 201 and body["play"]["play_id"] == "theater",
                       "import play as published version 1", f"{status} {body}")

        print("\n[2] 登记提示单与校验")
        status, body, _ = post(base, "/cue-sheets", SHEET_A)
        checks.require(status == 201, "register sheet A", f"{status} {body}")
        status, body, _ = post(base, "/cue-sheets", SHEET_A)
        checks.check(status == 409 and body["error"]["code"] == "ConflictError",
                     "duplicate sheet id rejected (409)", f"{status} {body}")

        overlap = json.loads(json.dumps(SHEET_A))
        overlap["sheet_id"] = "overlap-sheet"
        overlap["cues"] = [
            SHEET_A["cues"][0],
            {"cue_id": "bad", "screen": "S1", "start_ms": 2000, "end_ms": 4000,
             "start_line": 3, "end_line": 3},
        ]
        status, body, _ = post(base, "/cue-sheets", overlap)
        checks.check(status == 422 and "overlap" in body["error"]["message"],
                     "same-screen overlap rejected, touching allowed",
                     f"{status} {body}")

        bad_range = json.loads(json.dumps(SHEET_A))
        bad_range["sheet_id"] = "bad-range"
        bad_range["cues"] = [dict(SHEET_A["cues"][0], end_line=99)]
        status, body, _ = post(base, "/cue-sheets", bad_range)
        checks.check(status == 422, "line range beyond version rejected (422)",
                     f"{status} {body}")

        status, body, _ = post(base, "/cue-sheets", SHEET_B)
        checks.require(status == 201, "register sheet B", f"{status} {body}")
        status, body, _ = post(base, "/cue-sheets", SHEET_C)
        checks.require(status == 201, "register sheet C", f"{status} {body}")
        status, body, _ = post(base, "/cue-sheets", BLANK_D)
        checks.require(status == 201, "register blank sheet D", f"{status} {body}")

        print("\n[3] 开设场次 -> 开场帧")
        status, body, _ = post(base, "/sessions",
                               {"session_id": "show1", "sheet_id": "sheet-a"})
        checks.require(status == 201, "open session show1", f"{status} {body}")
        open_frame = body["frame"]
        checks.check(
            (open_frame["frame_seq"], open_frame["at_ms"], open_frame["reason"])
            == (1, 0, "open"),
            "opening frame is seq 1 at 0ms reason=open", open_frame,
        )
        s1_open = open_frame["picture"]["screens"]["S1"]
        checks.check(
            s1_open["cue_id"] == "a1"
            and [e["line"] for e in s1_open["lines"]] == [1, 2]
            and s1_open["lines"][0]["text"] == LINES[0]
            and s1_open["lines"][0]["version"] == 1
            and s1_open["lines"][0]["cue_id"] == "a1",
            "opening frame carries cue id/version/line/verbatim text",
            s1_open,
        )
        checks.check(
            open_frame["picture"]["screens"]["S2"]["lines"] == [],
            "screen without an active cue is present but blank",
            open_frame["picture"]["screens"]["S2"],
        )

        print("\n[4] 控制版号与请求编号幂等")
        status, first, headers = post(base, "/sessions/show1/clock/advance", {
            "request_id": "adv-1", "control_version": 0, "delta_ms": 1000,
        })
        checks.require(status == 200, "first advance with cv=0", f"{status} {first}")
        checks.check(
            [(f["frame_seq"], f["at_ms"]) for f in first["frames"]] == [(2, 1000)],
            "advance 0->1000 emits merged frame at the S2 start 1000ms",
            first["frames"],
        )
        checks.check(first["control_version"] == 1, "control version advances to 1")

        status, stale, _ = post(base, "/sessions/show1/clock/advance", {
            "request_id": "adv-stale", "control_version": 0, "delta_ms": 10,
        })
        checks.check(status == 409 and stale["error"]["code"] == "ConflictError",
                     "new request on stale control version rejected",
                     f"{status} {stale}")

        status, replay, replay_headers = post(
            base, "/sessions/show1/clock/advance",
            {"request_id": "adv-1", "control_version": 0, "delta_ms": 1000},
        )
        checks.check(
            status == 200 and replay == first
            and replay_headers.get("X-Idempotent-Replay") == "1",
            "same request id + same params replays first result (header marked)",
            f"status={status} equal={replay == first}",
        )

        status, changed, _ = post(base, "/sessions/show1/clock/advance", {
            "request_id": "adv-1", "control_version": 1, "delta_ms": 2000,
        })
        checks.check(status == 409, "same request id with changed params rejected",
                     f"{status} {changed}")

        print("\n[5] 推进生成全部变化帧")
        status, body, _ = post(base, "/sessions/show1/clock/advance", {
            "request_id": "adv-2", "control_version": 1, "delta_ms": 2000,
        })
        checks.require(status == 200, "advance 1000->3000", body)
        checks.check(
            [(f["frame_seq"], f["at_ms"], f["picture"]["screens"]["S1"]["cue_id"])
             for f in body["frames"]] == [(3, 3000, "a2")],
            "touching intervals switch cue at 3000 in one frame",
            body["frames"],
        )
        status, body, _ = post(base, "/sessions/show1/clock/advance", {
            "request_id": "adv-3", "control_version": 2, "to_ms": 6000,
        })
        checks.require(status == 200, "jump-style absolute advance to 6000", body)
        checks.check(
            [(f["frame_seq"], f["at_ms"]) for f in body["frames"]]
            == [(4, 4000), (5, 6000)],
            "advance 3000->6000 emits frames at 4000 (S2 end) and 6000 (S1 end)",
            body["frames"],
        )

        print("\n[6] 屏幕续读分页与确认")
        status, page, _ = get(base, "/sessions/show1/frames?after_frame=0&limit=2")
        checks.require(status == 200, "frame page from position 0", page)
        checks.check([f["frame_seq"] for f in page["frames"]] == [1, 2],
                     "first page contains frames 1,2", page["frames"])
        cursor = page["next_cursor"]
        status, page2, _ = get(
            base, f"/sessions/show1/frames?cursor={cursor}&limit=2"
        )
        checks.check([f["frame_seq"] for f in page2["frames"]] == [3, 4],
                     "cursor resumes after frame 2", page2["frames"])

        status, current, _ = get(base, "/sessions/show1/screens/S2/current")
        checks.check(status == 200 and current["frame"]["frame_seq"] == 5
                     and bool(current["resume_cursor"]),
                     "screen current returns latest frame + resume cursor", current)

        status, conf, _ = post(
            base, "/sessions/show1/screens/S1/confirmations", {"frame_seq": 2}
        )
        checks.check(status == 201 and conf["confirmation"]["created"],
                     "S1 confirms frame 2 (first report)", conf)
        status, conf2, _ = post(
            base, "/sessions/show1/screens/S1/confirmations", {"frame_seq": 2}
        )
        checks.check(status == 200 and conf2["confirmation"]["duplicate"],
                     "confirmation resend counted once", conf2)
        status, conf3, _ = post(
            base, "/sessions/show1/screens/S2/confirmations", {"frame_seq": 1}
        )
        checks.check(status == 201, "late confirmation of opening frame allowed",
                     conf3)

        status, matrix, _ = get(base, "/sessions/show1/confirmations")
        checks.require(status == 200, "console confirmation matrix", matrix)
        f2 = next(f for f in matrix["confirmations"]["frames"]
                  if f["frame_seq"] == 2)
        f1 = next(f for f in matrix["confirmations"]["frames"]
                  if f["frame_seq"] == 1)
        checks.check(
            f2["confirmations"]["S1"] is not None
            and f1["confirmations"]["S2"] is not None
            and f1["confirmations"]["S1"] is None,
            "matrix shows per-frame per-screen confirmations", matrix,
        )

        print("\n[7] 预约、替换、跳转撤销、跨切换点推进")
        # Clock is 6000 here, so every reservation time must be strictly > 6000.
        status, body, _ = post(base, "/sessions/show1/switch/reserve", {
            "request_id": "rsv-1", "control_version": 3,
            "switch_at_ms": 8000, "sheet_id": "sheet-b",
        })
        checks.require(status == 200 and body["session"]["pending_switch"]
                       ["sheet_id"] == "sheet-b"
                       and body["session"]["pending_switch"]["switch_at_ms"] == 8000,
                       "reserve B switch at 8000", body)
        status, body, _ = post(base, "/sessions/show1/reservations", {
            "request_id": "rsv-2", "control_version": 4,
            "at_ms": 7000, "target_sheet_id": "sheet-c",
        })
        checks.check(body["session"]["pending_switch"]["sheet_id"] == "sheet-c"
                     and body["session"]["pending_switch"]["switch_at_ms"] == 7000,
                     "later reservation replaces previous (C@7000)", body)
        status, body, _ = post(base, "/sessions/show1/switch/reserve", {
            "request_id": "rsv-3", "control_version": 5,
            "switch_at_ms": 8000, "sheet_id": "sheet-b",
        })
        checks.check(body["session"]["pending_switch"]["sheet_id"] == "sheet-b"
                     and body["session"]["pending_switch"]["switch_at_ms"] == 8000,
                     "replace again with B@8000", body)

        # Jump backwards to 5000: cancels the reservation, one jump frame under
        # A.  Landing at 5000 leaves only the A boundary at 6000 ahead.
        status, body, _ = post(base, "/sessions/show1/clock/jump", {
            "request_id": "jump-1", "control_version": 6, "to_ms": 5000,
        })
        checks.require(status == 200, "jump to 5000", body)
        jump6 = body["frames"][0]
        checks.check(
            (jump6["frame_seq"], jump6["at_ms"], jump6["reason"],
             jump6["sheet_id"]) == (6, 5000, "jump", "sheet-a")
            and body["session"]["pending_switch"] is None
            and jump6["picture"]["screens"]["S1"]["cue_id"] == "a2",
            "jump emits one frame, cancels reservation, repositions under A",
            jump6,
        )

        status, body, _ = post(base, "/sessions/show1/switch/reserve", {
            "request_id": "rsv-4", "control_version": 7,
            "switch_at_ms": 7000, "sheet_id": "sheet-b",
        })
        checks.require(status == 200, "re-reserve B@7000 after jump", body)

        # Advance 5000 -> 8000 crossing T=7000.
        status, body, _ = post(base, "/sessions/show1/clock/advance", {
            "request_id": "cross-1", "control_version": 8, "delta_ms": 3000,
        })
        checks.require(status == 200, "crossing advance 5000->8000", body)
        cross_events = [(f["frame_seq"], f["at_ms"], f["reason"], f["sheet_id"])
                        for f in body["frames"]]
        checks.check(
            cross_events == [(7, 6000, "advance", "sheet-a"),
                             (8, 7000, "switch", "sheet-b"),
                             (9, 8000, "advance", "sheet-b")],
            "crossing rule: <T old sheet (6000), T switch frame on B (7000), "
            ">T new sheet (8000)",
            cross_events,
        )
        switch8 = body["frames"][1]
        checks.check(
            switch8["picture"]["screens"]["S1"]["cue_id"] == "d1"
            and [e["line"] for e in switch8["picture"]["screens"]["S1"]["lines"]]
            == [6, 7]
            and switch8["picture"]["screens"]["S2"]["cue_id"] == "d3"
            and switch8["picture"]["screens"]["S2"]["lines"][0]["text"] == LINES[8],
            "switch frame at T renders the new sheet at T (half-open boundary)",
            switch8["picture"],
        )
        checks.check(
            body["session"]["current_sheet_id"] == "sheet-b"
            and body["session"]["pending_switch"] is None
            and body["clock_ms"] == 8000,
            "after crossing: current sheet B, reservation cleared, clock 8000",
            body["session"],
        )

        status, body, _ = post(base, "/sessions/show1/clock/advance", {
            "request_id": "tail-1", "control_version": 9, "delta_ms": 1000,
        })
        checks.check(
            [(f["frame_seq"], f["at_ms"]) for f in body["frames"]] == [(10, 9000)],
            "advance 8000->9000 emits B boundary at 9000", body["frames"],
        )

        # Jump back to 7000: a second frame at the same millisecond as seq 8.
        status, body, _ = post(base, "/sessions/show1/clock/jump", {
            "request_id": "jump-2", "control_version": 10, "to_ms": 7000,
        })
        checks.require(status == 200, "jump back to 7000", body)
        jump11 = body["frames"][0]
        checks.check(
            (jump11["frame_seq"], jump11["at_ms"], jump11["reason"])
            == (11, 7000, "jump"),
            "backward jump creates a new frame seq 11 at repeated ms 7000",
            jump11,
        )

        # Confirm old switch frame 8 and new jump frame 11 independently.
        status, _, _ = post(base, "/sessions/show1/screens/S1/confirmations",
                            {"frame_seq": 8})
        checks.check(status == 201, "confirm old switch frame 8", status)
        status, _, _ = post(base, "/sessions/show1/screens/S1/confirmations",
                            {"frame_seq": 11})
        checks.check(status == 201, "confirm new jump frame 11", status)
        status, matrix, _ = get(base, "/sessions/show1/confirmations")
        by_seq = {f["frame_seq"]: f for f in matrix["confirmations"]["frames"]}
        checks.check(
            by_seq[8]["confirmations"]["S1"] is not None
            and by_seq[11]["confirmations"]["S1"] is not None,
            "same-ms distinct frames keep separate confirmation records",
            "seq8/seq11",
        )
        status, current, _ = get(base, "/sessions/show1/frames/current")
        checks.check(current["frame"]["frame_seq"] == 11,
                     "current picture is the latest (jump) frame, not old seq 8",
                     current["frame"]["frame_seq"])

        print("\n[8] 从头游标遍历全部 11 帧")
        walked: List[int] = []
        cursor: Optional[str] = None
        for _ in range(50):
            path = "/sessions/show1/frames?limit=3"
            if cursor:
                path += f"&cursor={cursor}"
            status, page, _ = get(base, path)
            checks.require(status == 200, "cursor walk page", page)
            walked.extend(f["frame_seq"] for f in page["frames"])
            cursor = page.get("next_cursor")
            if not page["has_more"]:
                break
        checks.check(walked == list(range(1, 12)),
                     "cursor pagination walks every frame in occurrence order",
                     walked)
        timeline = []
        status, all_frames, _ = get(
            base, "/sessions/show1/frames?after_frame=0&limit=100"
        )
        for f in all_frames["frames"]:
            timeline.append((f["frame_seq"], f["at_ms"], f["reason"], f["sheet_id"]))
        checks.check(timeline == EXPECTED_TIMELINE,
                     "full frame timeline matches the expected occurrence order",
                     timeline)
        # Every frame is a complete picture of both screens.
        complete = all(
            set(f["picture"]["screens"].keys()) == {"S1", "S2"}
            for f in all_frames["frames"]
        )
        checks.check(complete, "every frame contains the complete all-screen picture")

        print("\n[9] 并发：同号重送只生效一次 / 过期版本竞争")
        # BLANK_D ("blank-d", screens S1+S2) was registered in step [2].
        status, _, _ = post(base, "/sessions",
                            {"session_id": "conc-same", "sheet_id": "blank-d"})
        checks.require(status == 201, "open conc-same session", status)
        status, _, _ = post(base, "/sessions",
                            {"session_id": "conc-stale", "sheet_id": "blank-d"})
        checks.require(status == 201, "open conc-stale session", status)

        same_payload = json.dumps({
            "request_id": "same-rid-1", "control_version": 0, "delta_ms": 50,
        }).encode("utf-8")
        same_results: List[Tuple[int, str, Optional[str]]] = []
        barrier = threading.Barrier(8)

        def same_worker() -> None:
            barrier.wait()
            req = urllib.request.Request(
                f"{base}/sessions/conc-same/clock/advance",
                data=same_payload,
                headers={"Content-Type": "application/json"}, method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    same_results.append(
                        (resp.status, resp.read().decode("utf-8"),
                         resp.headers.get("X-Idempotent-Replay"))
                    )
            except urllib.error.HTTPError as exc:
                same_results.append((exc.code, exc.read().decode("utf-8"), None))

        threads = [threading.Thread(target=same_worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        bodies = {body for _, body, _ in same_results}
        replay_count = sum(1 for _, _, h in same_results if h == "1")
        checks.check(
            len(same_results) == 8 and all(s == 200 for s, _, _ in same_results)
            and len(bodies) == 1 and replay_count == 7,
            "8 concurrent identical requests: one effect, 7 replays, same body",
            f"statuses={[s for s, _, _ in same_results]} replays={replay_count}",
        )
        status, sess, _ = get(base, "/sessions/conc-same")
        checks.check(
            sess["session"]["control_version"] == 1
            and sess["session"]["clock_ms"] == 50,
            "concurrent same request committed exactly once", sess["session"],
        )

        stale_results: List[int] = []
        stale_lock = threading.Lock()
        stale_barrier = threading.Barrier(12)

        def stale_worker(i: int) -> None:
            stale_barrier.wait()
            st, _, _ = post(base, "/sessions/conc-stale/clock/advance", {
                "request_id": f"burst-{i}", "control_version": 0, "delta_ms": 1,
            })
            with stale_lock:
                stale_results.append(st)

        threads = [threading.Thread(target=stale_worker, args=(i,))
                   for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        checks.check(
            sorted(stale_results) == [200] + [409] * 11,
            "12 concurrent new requests on cv=0: exactly one commits, rest 409",
            sorted(stale_results),
        )

        print("\n[10] 服务重启后原画面/续读/确认仍可用")
        server.stop()
        server = ServerProcess(db_path, port, work_dir / "server-2.log", "restarted")
        server.wait_healthy()
        base = server.base

        status, sess, _ = get(base, "/sessions/show1")
        checks.require(status == 200, "session survives restart", sess)
        checks.check(
            sess["session"]["clock_ms"] == 7000
            and sess["session"]["control_version"] == 11
            and sess["session"]["frame_count"] == 11
            and sess["session"]["current_sheet_id"] == "sheet-b",
            "session state restored from SQLite", sess["session"],
        )
        status, page, _ = get(base, "/sessions/show1/frames?after_frame=0&limit=100")
        checks.check(
            status == 200 and [f["frame_seq"] for f in page["frames"]]
            == list(range(1, 12)),
            "all 11 frames readable after restart",
            [f["frame_seq"] for f in page.get("frames", [])],
        )
        seq8 = next(f for f in page["frames"] if f["frame_seq"] == 8)
        checks.check(
            seq8["picture"]["screens"]["S1"]["cue_id"] == "d1"
            and seq8["picture"]["screens"]["S1"]["lines"][0]["text"] == LINES[5],
            "frame picture payload (text) survived restart", seq8["picture"],
        )
        status, matrix, _ = get(base, "/sessions/show1/confirmations")
        by_seq = {f["frame_seq"]: f for f in matrix["confirmations"]["frames"]}
        checks.check(
            by_seq[8]["confirmations"]["S1"] is not None
            and by_seq[11]["confirmations"]["S1"] is not None
            and by_seq[2]["confirmations"]["S1"] is not None
            and by_seq[1]["confirmations"]["S2"] is not None,
            "confirmations survived restart",
        )
        status, conf, _ = post(
            base, "/sessions/show1/screens/S2/confirmations", {"frame_seq": 11}
        )
        checks.check(status == 201 and conf["confirmation"]["created"],
                     "late confirmation of an old frame after restart accepted", conf)
        status, conf, _ = post(
            base, "/sessions/show1/screens/S2/confirmations", {"frame_seq": 11}
        )
        checks.check(status == 200 and conf["confirmation"]["duplicate"],
                     "post-restart resend still counts once", conf)
        # Cursor resume works against restarted store.
        status, first_page, _ = get(base, "/sessions/show1/frames?limit=2")
        cur = first_page["next_cursor"]
        status, cur_page, _ = get(base, f"/sessions/show1/frames?cursor={cur}&limit=2")
        checks.check([f["frame_seq"] for f in cur_page["frames"]] == [3, 4],
                     "opaque resume cursor valid after restart", cur_page["frames"])

        print("\n[11] 档案发布新版不影响已开场场次")
        status, staged, _ = post(base, "/plays/theater/corrections", {
            "operation": "replace", "base_version": 1,
            "start_line": 1, "end_line": 1,
            "lines": ["重启后新出版版第一行"],
        })
        checks.require(status == 201, "stage v2 correction", staged)
        corr_id = staged["correction"]["correction_id"]
        status, published, _ = post(base, f"/corrections/{corr_id}/publish", {})
        checks.require(status == 200, "publish version 2", published)
        status, frame1, _ = get(base, "/sessions/show1/frames/1")
        entry = frame1["frame"]["picture"]["screens"]["S1"]["lines"][0]
        checks.check(
            entry["version"] == 1 and entry["text"] == LINES[0],
            "session frame still shows pinned version-1 original after new publish",
            entry,
        )
        status, sheet_a, _ = get(base, "/cue-sheets/sheet-a")
        checks.check(sheet_a["sheet"]["version"] == 1,
                     "registered sheet remains pinned to version 1", sheet_a)

    finally:
        if server is not None:
            server.stop()

    report = {
        "checks": checks.checks,
        "passed": checks.checks - len(checks.failures),
        "failed": len(checks.failures),
        "failures": checks.failures,
        "work_dir": str(work_dir),
    }
    report_path = work_dir / "projection-report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(f"\n报告写入 {report_path}")
    print(f"投影端到端检查：{report['passed']}/{report['checks']} passed")
    return 1 if checks.failures else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Projection feature E2E check")
    parser.add_argument("--work-dir", default="acceptance-run/projection")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)
    work_dir = Path(args.work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    port = args.port or free_port()
    checks = Collector()
    try:
        return run_scenario(work_dir, port, checks)
    except AssertionError as exc:
        print(f"\nSCENARIO ABORTED: {exc}")
        report = {
            "checks": checks.checks,
            "passed": checks.checks - len(checks.failures),
            "failed": len(checks.failures) + 1,
            "failures": checks.failures + [f"aborted: {exc}"],
            "work_dir": str(work_dir),
        }
        (work_dir / "projection-report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
