"""End-to-end HTTP tests for the projection API.

A real ``ThreadingHTTPServer`` is bound to an ephemeral port in a background
thread, so these tests exercise JSON routing, status codes, idempotency
headers, thread concurrency and restart durability over actual HTTP.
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

PLAY_LINES = [f"屏幕字幕第 {i} 行 原文内容" for i in range(1, 13)]

SHEET_PAYLOAD: Dict[str, Any] = {
    "sheet_id": "http-a",
    "play_id": "http-play",
    "version": 1,
    "title": "HTTP 主单",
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

SHEET_B_PAYLOAD: Dict[str, Any] = {
    "sheet_id": "http-b",
    "play_id": "http-play",
    "version": 1,
    "screens": ["S1", "S2"],
    "cues": [
        {"cue_id": "d1", "screen": "S1", "start_ms": 5000, "end_ms": 8000,
         "start_line": 6, "end_line": 7},
        {"cue_id": "d2", "screen": "S2", "start_ms": 6500, "end_ms": 9000,
         "start_line": 9, "end_line": 9},
    ],
}


class HttpProjectionTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "http.db"
        archive = ArchiveStore(self.db_path)
        archive.import_play(play_id="http-play", title="HTTP 剧", lines=PLAY_LINES)
        self.server: Optional[ArchiveHTTPServer] = None
        self.thread: Optional[threading.Thread] = None
        self.start_server()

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
        """Stop the in-process server and start a fresh one on the same DB."""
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
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
        data = None
        req_headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json; charset=utf-8"
        if headers:
            req_headers.update(headers)
        request = urllib.request.Request(
            self.base + path, data=data, headers=req_headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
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

    # ------------------------------------------------------------ narrative

    def test_full_http_lifecycle(self) -> None:
        status, body, _ = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

        status, body, _ = self.request("POST", "/cue-sheets", SHEET_PAYLOAD)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["sheet"]["sheet_id"], "http-a")

        # List / fetch sheet.
        status, body, _ = self.request("GET", "/cue-sheets")
        self.assertEqual(status, 200)
        self.assertEqual([s["sheet_id"] for s in body["sheets"]], ["http-a"])
        status, body, _ = self.request("GET", "/cue-sheets/http-a")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["sheet"]["cues"]), 3)
        status, _, _ = self.request("GET", "/cue-sheets/missing")
        self.assertEqual(status, 404)

        # Open session.
        status, body, _ = self.request("POST", "/sessions",
                                       {"session_id": "show-1", "sheet_id": "http-a"})
        self.assertEqual(status, 201, body)
        self.assertEqual(body["session"]["control_version"], 0)
        self.assertEqual(body["frame"]["frame_seq"], 1)
        self.assertEqual(
            body["frame"]["picture"]["screens"]["S1"]["lines"][0]["text"],
            PLAY_LINES[0],
        )

        # First advance carries the seen control version 0.
        status, first_body, headers = self.request(
            "POST", "/sessions/show-1/clock/advance",
            {"request_id": "req-1", "control_version": 0, "delta_ms": 1000},
        )
        self.assertEqual(status, 200, first_body)
        self.assertEqual(first_body["control_version"], 1)
        self.assertEqual(
            [f["frame_seq"] for f in first_body["frames"]], [2]
        )
        self.assertNotIn("X-Idempotent-Replay", headers)

        # Stale version rejected.
        status, stale_body, _ = self.request(
            "POST", "/sessions/show-1/clock/advance",
            {"request_id": "req-stale", "control_version": 0, "delta_ms": 10},
        )
        self.assertEqual(status, 409)
        self.assertEqual(stale_body["error"]["code"], "ConflictError")

        # Identical resend of req-1 replays the first result, with header.
        status, replay, headers = self.request(
            "POST", "/sessions/show-1/clock/advance",
            {"request_id": "req-1", "control_version": 0, "delta_ms": 1000},
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "1")
        self.assertEqual(replay, first_body)  # exact first-success payload

        # Same request id with changed parameters rejected.
        status, body, _ = self.request(
            "POST", "/sessions/show-1/clock/advance",
            {"request_id": "req-1", "control_version": 1, "delta_ms": 2000},
        )
        self.assertEqual(status, 409)
        self.assertEqual(body["error"]["code"], "ConflictError")

        # Advance to 3000 then 6000 to collect the boundary frames.
        status, body, _ = self.request(
            "POST", "/sessions/show-1/clock/advance",
            {"request_id": "req-2", "control_version": 1, "delta_ms": 2000},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual([f["frame_seq"] for f in body["frames"]], [3])
        status, body, _ = self.request(
            "POST", "/sessions/show-1/clock/advance",
            {"request_id": "req-3", "control_version": 2, "to_ms": 6000},
        )
        self.assertEqual([f["frame_seq"] for f in body["frames"]], [4, 5])

        # Screen reads current picture + resume cursor.
        status, body, _ = self.request(
            "GET", "/sessions/show-1/screens/S1/current"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["frame"]["frame_seq"], 5)
        self.assertIsNotNone(body["resume_cursor"])
        self.assertEqual(body["screen_id"], "S1")

        # Cursor paging from the beginning via the screen-scoped endpoint.
        status, page, _ = self.request(
            "GET", "/sessions/show-1/screens/S2/frames?limit=2"
        )
        self.assertEqual(status, 200)
        self.assertEqual([f["frame_seq"] for f in page["frames"]], [1, 2])
        self.assertTrue(page["has_more"])
        cursor = page["next_cursor"]
        status, page2, _ = self.request(
            "GET", f"/sessions/show-1/frames?cursor={cursor}&limit=10"
        )
        self.assertEqual([f["frame_seq"] for f in page2["frames"]], [3, 4, 5])

        # Late reader can start from position 0.
        status, page0, _ = self.request(
            "GET", "/sessions/show-1/frames?after_frame=0&limit=100"
        )
        self.assertEqual(
            [f["frame_seq"] for f in page0["frames"]], [1, 2, 3, 4, 5]
        )

        # Confirmations: first + duplicate + matrix.
        status, body, _ = self.request(
            "POST", "/sessions/show-1/screens/S1/confirmations",
            {"frame_seq": 2},
        )
        self.assertEqual(status, 201, body)
        self.assertTrue(body["confirmation"]["created"])
        status, body, _ = self.request(
            "POST", "/sessions/show-1/screens/S1/confirmations",
            {"frame": 2},  # alias field
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["confirmation"]["duplicate"])

        # Alternative confirmation path with screen in the body.
        status, body, _ = self.request(
            "POST", "/sessions/show-1/confirmations",
            {"screen_id": "S2", "frame_seq": 1},
        )
        self.assertEqual(status, 201, body)

        status, matrix, _ = self.request(
            "GET", "/sessions/show-1/confirmations"
        )
        self.assertEqual(status, 200)
        f2 = next(f for f in matrix["confirmations"]["frames"]
                  if f["frame_seq"] == 2)
        self.assertIsNotNone(f2["confirmations"]["S1"])
        f1 = next(f for f in matrix["confirmations"]["frames"]
                  if f["frame_seq"] == 1)
        self.assertIsNotNone(f1["confirmations"]["S2"])

        # Console can inspect the request audit trail.
        status, reqs, _ = self.request("GET", "/sessions/show-1/requests")
        self.assertEqual(status, 200)
        ids = [r["request_id"] for r in reqs["requests"]]
        self.assertIn("req-1", ids)
        self.assertIn("req-3", ids)

        # Header-based control fields also work.
        status, body, _ = self.request(
            "POST", "/sessions/show-1/clock/jump",
            {"to_ms": 500},
            headers={"X-Request-Id": "hdr-jump", "X-Control-Version": "3"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["frames"][0]["at_ms"], 500)
        self.assertEqual(body["control_version"], 4)

        # Optional /projection prefix routing.
        status, body, _ = self.request("GET", "/projection/sessions/show-1")
        self.assertEqual(status, 200)
        self.assertEqual(body["session"]["session_id"], "show-1")

    def test_http_reserve_switch_jump_and_confirmation_isolation(self) -> None:
        status, _, _ = self.request("POST", "/cue-sheets", SHEET_PAYLOAD)
        self.assertEqual(status, 201)
        status, _, _ = self.request("POST", "/cue-sheets", SHEET_B_PAYLOAD)
        self.assertEqual(status, 201)
        status, _, _ = self.request(
            "POST", "/sessions", {"session_id": "sw", "sheet_id": "http-a"}
        )
        self.assertEqual(status, 201)

        status, body, _ = self.request(
            "POST", "/sessions/sw/switch/reserve",
            {"request_id": "rsv-1", "control_version": 0,
             "switch_at_ms": 7000, "sheet_id": "http-b"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["session"]["pending_switch"]["sheet_id"], "http-b")

        # Replacing the reservation.
        status, body, _ = self.request(
            "POST", "/sessions/sw/reservations",
            {"request_id": "rsv-2", "control_version": 1,
             "at_ms": 9000, "target_sheet_id": "http-b"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["session"]["pending_switch"]["switch_at_ms"], 9000)

        # Crossing the switch at 9000 via advance 0 -> 10000.
        status, body, _ = self.request(
            "POST", "/sessions/sw/clock/advance",
            {"request_id": "adv-cross", "control_version": 2,
             "delta_ms": 10000},
        )
        self.assertEqual(status, 200, body)
        reasons = [(f["frame_seq"], f["at_ms"], f["reason"], f["sheet_id"])
                   for f in body["frames"]]
        # A boundaries in (0,9000): 1000,3000,4000,6000; switch @9000 B.
        self.assertIn((5, 6000, "advance", "http-a"), reasons)
        self.assertEqual(reasons[-1], (6, 9000, "switch", "http-b"))
        self.assertEqual(body["session"]["current_sheet_id"], "http-b")

        # Jump back to 9000 creates a second frame at the same ms (seq 7).
        status, body, _ = self.request(
            "POST", "/sessions/sw/clock/jump",
            {"request_id": "jump-back", "control_version": 3, "to_ms": 9000},
        )
        self.assertEqual(status, 200)
        jump_seq = body["frames"][0]["frame_seq"]
        self.assertEqual(jump_seq, 7)
        self.assertEqual(body["frames"][0]["at_ms"], 9000)

        # Confirm the old switch frame (6) for S1; the new jump frame (7)
        # must not inherit it.
        status, _, _ = self.request(
            "POST", "/sessions/sw/screens/S1/confirmations", {"frame_seq": 6}
        )
        self.assertEqual(status, 201)
        status, matrix, _ = self.request("GET", "/sessions/sw/confirmations")
        by_seq = {f["frame_seq"]: f for f in matrix["confirmations"]["frames"]}
        self.assertIsNotNone(by_seq[6]["confirmations"]["S1"])
        self.assertIsNone(by_seq[7]["confirmations"]["S1"])

        # Current frame is the jump frame.
        status, current, _ = self.request("GET", "/sessions/sw/frames/current")
        self.assertEqual(status, 200)
        self.assertEqual(current["frame"]["frame_seq"], 7)

    def test_http_concurrent_same_request_all_get_first_result(self) -> None:
        self.request("POST", "/cue-sheets", {
            "sheet_id": "blank-http", "play_id": "http-play", "version": 1,
            "screens": ["S1"], "cues": [],
        })
        self.request("POST", "/sessions",
                      {"session_id": "conc-http", "sheet_id": "blank-http"})

        payload = json.dumps({
            "request_id": "http-same", "control_version": 0, "delta_ms": 100,
        }).encode("utf-8")
        results = []
        lock = threading.Lock()
        barrier = threading.Barrier(8)

        def worker() -> None:
            barrier.wait()
            req = urllib.request.Request(
                f"{self.base}/sessions/conc-http/clock/advance",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                    replay = resp.headers.get("X-Idempotent-Replay")
                    with lock:
                        results.append((resp.status, body, replay))
            except urllib.error.HTTPError as exc:
                with lock:
                    results.append((exc.code, json.loads(exc.read()), None))

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(results), 8)
        self.assertTrue(all(status == 200 for status, _, _ in results))
        bodies = {json.dumps(body, sort_keys=True) for _, body, _ in results}
        self.assertEqual(len(bodies), 1)
        replay_flags = [replay for _, _, replay in results]
        self.assertEqual(sum(1 for flag in replay_flags if flag == "1"), 7)
        self.assertEqual(sum(1 for flag in replay_flags if flag is None), 1)

        status, session, _ = self.request("GET", "/sessions/conc-http")
        self.assertEqual(session["session"]["control_version"], 1)
        self.assertEqual(session["session"]["clock_ms"], 100)

    def test_http_restart_preserves_frames_and_allows_late_confirm(self) -> None:
        self.request("POST", "/cue-sheets", SHEET_PAYLOAD)
        self.request("POST", "/sessions",
                     {"session_id": "restart-show", "sheet_id": "http-a"})
        self.request("POST", "/sessions/restart-show/clock/advance",
                     {"request_id": "r1", "control_version": 0, "delta_ms": 1000})
        self.request("POST", "/sessions/restart-show/screens/S2/confirmations",
                     {"frame_seq": 2})

        # Kill the in-process server and bring up a fresh one on the same DB
        # (equivalent to a service restart; all state is in SQLite).
        self.restart_server()

        status, session, _ = self.request("GET", "/sessions/restart-show")
        self.assertEqual(status, 200)
        self.assertEqual(session["session"]["clock_ms"], 1000)
        self.assertEqual(session["session"]["control_version"], 1)
        self.assertEqual(session["session"]["frame_count"], 2)

        status, page, _ = self.request(
            "GET", "/sessions/restart-show/frames?after_frame=0&limit=100"
        )
        self.assertEqual(status, 200)
        self.assertEqual([f["frame_seq"] for f in page["frames"]], [1, 2])
        # Original picture text survives.
        frame2 = page["frames"][1]
        self.assertEqual(frame2["at_ms"], 1000)
        self.assertEqual(
            frame2["picture"]["screens"]["S2"]["lines"][0]["text"], PLAY_LINES[4]
        )

        # Prior confirmation survives and resend is still a duplicate.
        status, matrix, _ = self.request(
            "GET", "/sessions/restart-show/confirmations"
        )
        f2 = next(f for f in matrix["confirmations"]["frames"]
                  if f["frame_seq"] == 2)
        self.assertIsNotNone(f2["confirmations"]["S2"])
        status, body, _ = self.request(
            "POST", "/sessions/restart-show/screens/S2/confirmations",
            {"frame_seq": 2},
        )
        self.assertEqual(status, 200)
        self.assertTrue(body["confirmation"]["duplicate"])

        # A disconnected/late screen can still report an old frame.
        status, body, _ = self.request(
            "POST", "/sessions/restart-show/screens/S1/confirmations",
            {"frame_seq": 1},
        )
        self.assertEqual(status, 201, body)

        # Publishing a new archive version after the restart does not affect
        # the pinned session frames.
        archive = ArchiveStore(self.db_path)
        staged = archive.stage_correction(
            "http-play", operation="replace", base_version=1,
            start_line=1, end_line=1, lines=["重启后新版第一行"],
        )
        archive.publish_correction(staged["correction_id"])

        status, frame, _ = self.request(
            "GET", "/sessions/restart-show/frames/1"
        )
        self.assertEqual(status, 200)
        entry = frame["frame"]["picture"]["screens"]["S1"]["lines"][0]
        self.assertEqual(entry["version"], 1)
        self.assertEqual(entry["text"], PLAY_LINES[0])

    def test_http_error_shapes(self) -> None:
        # Malformed JSON body -> 400 BadRequest.
        req = urllib.request.Request(
            f"{self.base}/cue-sheets", data=b"{not json",
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                self.fail(f"expected 400, got {resp.status}")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            body = json.loads(exc.read())
            self.assertEqual(body["error"]["code"], "BadRequest")

        # Unknown session -> 404.
        status, body, _ = self.request("GET", "/sessions/whatever/frames")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NotFoundError")

        # Page limit out of range -> 400.
        status, body, _ = self.request(
            "GET", "/sessions/whatever/frames?limit=99999"
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], "BadRequest")

        # Zero-length cue interval -> 422 ValidationError.
        status, body, _ = self.request("POST", "/cue-sheets", {
            "sheet_id": "err-sheet", "play_id": "http-play", "version": 1,
            "screens": ["S1"],
            "cues": [{"cue_id": "x", "screen": "S1", "start_ms": 5,
                      "end_ms": 5, "start_line": 1, "end_line": 1}],
        })
        self.assertEqual(status, 422)
        self.assertEqual(body["error"]["code"], "ValidationError")

        # Confirming a frame that does not exist -> 404.
        self.request("POST", "/cue-sheets", {
            "sheet_id": "ok-sheet", "play_id": "http-play", "version": 1,
            "screens": ["S1"], "cues": [],
        })
        self.request("POST", "/sessions",
                     {"session_id": "err-session", "sheet_id": "ok-sheet"})
        status, body, _ = self.request(
            "POST", "/sessions/err-session/screens/S1/confirmations",
            {"frame_seq": 42},
        )
        self.assertEqual(status, 404)
        self.assertEqual(body["error"]["code"], "NotFoundError")

    def test_conventional_route_and_field_aliases(self) -> None:
        sheet = {
            "sheet_id": "alias-a", "play_id": "http-play", "version": 1,
            "screens": [1],  # integer screen number
            "cues": [{"id": "z1", "screen_id": 1, "start": 0, "end": 1000,
                      "from_line": 1, "to_line": 2}],
        }
        status, body, _ = self.request("POST", "/cue-sheets", sheet)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["sheet"]["screen_ids"], ["1"])
        self.assertEqual(body["sheet"]["cues"][0]["cue_id"], "z1")

        status, body, _ = self.request(
            "POST", "/sessions", {"id": "alias-show", "sheet": "alias-a"}
        )
        self.assertEqual(status, 201, body)

        # Short-form advance alias with `delta` field.
        status, body, _ = self.request(
            "POST", "/sessions/alias-show/advance",
            {"request_no": "a1", "control_revision": 0, "delta": 1500},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual([f["frame_seq"] for f in body["frames"]], [2])

        # Singular screen read alias + integer screen id normalized.
        status, body, _ = self.request(
            "GET", "/sessions/alias-show/screen/1/current"
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["screen_id"], "1")

        # Short-form jump alias.
        status, body, _ = self.request(
            "POST", "/sessions/alias-show/jump",
            {"request_id": "a2", "control_version": 1, "ms": 500},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["frames"][0]["at_ms"], 500)

        # Short-form schedule alias with alternative field names.
        status, body, _ = self.request(
            "POST", "/sessions/alias-show/schedule",
            {"request_id": "a3", "control_version": 2,
             "when_ms": 9000, "target": "alias-a"},
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["session"]["pending_switch"]["switch_at_ms"], 9000)

        # Frame-scoped confirmation alias path with `frame` path seq and
        # screen in body, plus the /confirmations suffix variant.
        status, body, _ = self.request(
            "POST", "/sessions/alias-show/frames/2/confirm",
            {"screen": "1"},
        )
        self.assertEqual(status, 201, body)
        status, body, _ = self.request(
            "POST", "/sessions/alias-show/frames/2/confirmations",
            {"screen_id": "1"},
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["confirmation"]["duplicate"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
