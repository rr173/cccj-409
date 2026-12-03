"""End-to-end HTTP tests for the tour scheduling API.

A real ThreadingHTTPServer runs on an ephemeral port against a temporary
SQLite database; these tests exercise routing, status codes, manifests,
restart durability and concurrent booking/pickup linearization.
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

PLAY_LINES = [f"巡演屏幕第 {i} 行 原文" for i in range(1, 13)]

TOUR_PAYLOAD: Dict[str, Any] = {
    "tour_id": "road",
    "venues": ["A", "B"],
    "routes": [
        {"from": "A", "to": "B", "minutes": 3},
        {"from": "B", "to": "A", "minutes": 3},
    ],
    "devices": [
        {"device_id": "P1", "venue_id": "A"},
        {"device_id": "P2", "venue_id": "A"},
        {"device_id": "P3", "venue_id": "B"},
    ],
}


def sheet_payload(sheet_id: str, screens) -> Dict[str, Any]:
    return {
        "sheet_id": sheet_id,
        "play_id": "road-play",
        "version": 1,
        "screens": list(screens),
        "cues": [
            {"cue_id": f"{sheet_id}-{index}", "screen": screen,
             "start_ms": 0, "end_ms": 4000,
             "start_line": index % 4 + 1, "end_line": index % 4 + 1}
            for index, screen in enumerate(screens)
        ],
    }


class TourHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "tour-http.db"
        archive = ArchiveStore(self.db_path)
        archive.import_play(
            play_id="road-play", title="巡演 HTTP 剧", lines=PLAY_LINES
        )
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
    ) -> Tuple[int, Dict[str, Any]]:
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
                return response.status, json.loads(
                    response.read().decode("utf-8") or "{}"
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                body = {"raw": raw.decode("utf-8", errors="replace")}
            return exc.code, body

    # ------------------------------------------------------------- helpers

    def setup_tour_and_sheets(self) -> None:
        status, body = self.request("POST", "/tour", TOUR_PAYLOAD)
        self.assertEqual(status, 201, body)
        for sheet_id, screens in (
            ("main", ["S1", "S2"]),
            ("single", ["S1"]),
            ("single2", ["S1"]),
            ("trio", ["S1", "S2", "S3"]),
            ("quad", ["S1", "S2", "S3", "S4"]),
        ):
            status, body = self.request(
                "POST", "/cue-sheets", sheet_payload(sheet_id, screens)
            )
            self.assertEqual(status, 201, body)

    def book(self, booking_id: str, sheet_id: str, venue: str,
             start: int, end: int) -> Tuple[int, Dict[str, Any]]:
        return self.request("POST", "/bookings", {
            "booking_id": booking_id,
            "sheet_id": sheet_id,
            "venue_id": venue,
            "interval": [start, end],
        })

    # --------------------------------------------------------- registration

    def test_register_tour_and_fixed_registration(self) -> None:
        status, body = self.request("POST", "/tour", TOUR_PAYLOAD)
        self.assertEqual(status, 201, body)
        tour = body["tour"]
        self.assertEqual(tour["tour_id"], "road")
        self.assertEqual(tour["venues"], ["A", "B"])
        self.assertEqual([d["device_id"] for d in tour["devices"]],
                         ["P1", "P2", "P3"])
        self.assertEqual(tour["distance"]["A"]["B"], 3)
        self.assertEqual(tour["distance"]["B"]["A"], 3)

        status, body = self.request("POST", "/tour", TOUR_PAYLOAD)
        self.assertEqual(status, 200, body)
        self.assertFalse(body["created"])

        status, body = self.request("GET", "/tour")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["tour"]["tour_id"], "road")

        changed = dict(
            TOUR_PAYLOAD,
            venues=["A"],
            routes=[],
            devices=[
                {"device_id": "P1", "venue_id": "A"},
                {"device_id": "P2", "venue_id": "A"},
            ],
        )
        status, body = self.request("POST", "/tour", changed)
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "ConflictError")

    def test_registration_validation_status_codes(self) -> None:
        bad = dict(TOUR_PAYLOAD)
        bad["routes"] = [{"from": "A", "to": "B", "minutes": 0}]
        status, body = self.request("POST", "/tour", bad)
        self.assertEqual(status, 422, body)
        bad = dict(TOUR_PAYLOAD)
        bad["devices"] = [{"device_id": "P1", "venue_id": "Z"}]
        status, body = self.request("POST", "/tour", bad)
        self.assertEqual(status, 422, body)

    # -------------------------------------------------------------- bookings

    def test_booking_status_and_device_lists(self) -> None:
        self.setup_tour_and_sheets()
        status, body = self.book("b1", "main", "A", 5, 15)
        self.assertEqual(status, 201, body)
        booking = body["booking"]
        self.assertEqual(booking["booking_id"], "b1")
        self.assertEqual(booking["status"], "booked")
        self.assertEqual(booking["interval"], {"start": 5, "end": 15})
        self.assertEqual(len(booking["screens"]), 2)
        for entry in booking["screens"]:
            self.assertTrue(entry["devices"])

        status, body = self.request("GET", "/bookings/b1")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["booking"]["status"], "booked")

        status, body = self.request("GET", "/bookings")
        self.assertEqual(status, 200, body)
        self.assertEqual([b["booking_id"] for b in body["bookings"]], ["b1"])

        status, body = self.request("GET", "/bookings?venue=A&status=booked")
        self.assertEqual(status, 200, body)
        self.assertEqual(len(body["bookings"]), 1)

        status, _ = self.request("GET", "/bookings/missing")
        self.assertEqual(status, 404)

    def test_booking_rejections_are_conflicts(self) -> None:
        self.setup_tour_and_sheets()
        # Four devices would be needed for two trio shows (three screens
        # each) at the same venue/time; only three exist, so the second is
        # rejected even though the first could otherwise move between shows.
        status, body = self.book("trio", "trio", "A", 10, 20)
        self.assertEqual(status, 201, body)
        self.assertEqual(body["booking"]["status"], "booked")
        status, body = self.book("trio2", "trio", "A", 10, 20)
        self.assertEqual(status, 409, body)
        # A four-screen show is impossible with three devices: rejected,
        # and nothing from it is persisted.
        status, body = self.book("quad", "quad", "A", 10, 20)
        self.assertEqual(status, 409, body)
        status, body = self.request("GET", "/bookings")
        self.assertEqual([b["booking_id"] for b in body["bookings"]],
                         ["trio"])

        # The trio show (10..20) pins all three devices at A for a while.
        # A two-screen show at B can start once two devices reach B: either
        # two A devices after 3 minutes, or one A device after 3 plus P3.
        status, body = self.book("early", "main", "B", 0, 10)
        self.assertEqual(status, 409, body)  # only P3 is already at B
        # P1/P2 share the trio window; after it ends at 20 they still need
        # 3 minutes to reach B, and P3 is free at 20 (it never left B).
        status, body = self.book("late", "main", "B", 23, 30)
        self.assertEqual(status, 201, body)

    def test_travel_exact_arrival_and_same_venue(self) -> None:
        self.setup_tour_and_sheets()
        # P1 is an A device; a B show starting at 3 arrives exactly on time.
        status, body = self.book("b-show", "single", "B", 3, 8)
        self.assertEqual(status, 201, body)
        # A second B show at 8 touching the first needs no travel.
        status, body = self.book("b-show2", "single", "B", 8, 12)
        self.assertEqual(status, 201, body)

    def test_existing_unpicked_booking_is_reassigned(self) -> None:
        self.setup_tour_and_sheets()
        status, first = self.book("single", "single", "A", 10, 20)
        self.assertEqual(status, 201, first)
        status, second = self.book("pair", "main", "A", 10, 20)
        self.assertEqual(status, 201, second)
        single_device = self.request("GET", "/bookings/single")[1]["booking"]
        self.assertNotEqual(
            single_device["screens"][0]["assigned_device"],
            second["booking"]["screens"][0]["assigned_device"],
        )

    # --------------------------------------------------------------- cancel

    def test_cancel_status_and_pickup_guard(self) -> None:
        self.setup_tour_and_sheets()
        status, body = self.book("b1", "single", "A", 5, 10)
        self.assertEqual(status, 201, body)
        status, body = self.request("POST", "/bookings/b1/cancel")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["booking"]["status"], "cancelled")
        self.assertTrue(body["cancelled"])

        # A cancelled show cannot be picked up.
        status, body = self.request("POST", "/bookings/b1/pickup")
        self.assertEqual(status, 409, body)

        self.book("b2", "single", "A", 5, 10)
        status, body = self.request("POST", "/bookings/b2/pickup")
        self.assertEqual(status, 201, body)
        # Picked-up shows cannot be cancelled.
        status, body = self.request("POST", "/bookings/b2/cancel")
        self.assertEqual(status, 409, body)

    def test_cancel_unknown_is_404(self) -> None:
        status, _ = self.request("POST", "/bookings/nope/cancel")
        self.assertEqual(status, 404)

    # --------------------------------------------------------------- pickup

    def test_pickup_manifest_and_opening_frame(self) -> None:
        self.setup_tour_and_sheets()
        self.book("b1", "main", "A", 5, 15)
        status, body = self.request("POST", "/bookings/b1/pickup")
        self.assertEqual(status, 201, body)
        self.assertEqual(body["booking"]["status"], "picked_up")
        manifest = body["manifest"]
        self.assertEqual(set(manifest), {"S1", "S2"})
        self.assertEqual(len(set(manifest.values())), 2)
        session = body["session"]
        self.assertEqual(session["session_id"], body["session_id"])
        self.assertEqual(session["sheet_id"], "main")
        frame = body["frame"]
        self.assertEqual(frame["reason"], "open")
        self.assertEqual(
            frame["picture"]["screens"]["S1"]["lines"][0]["text"],
            PLAY_LINES[0],
        )
        # The projection session is ordinary and readable through old APIs.
        status, current = self.request(
            "GET", f"/sessions/{body['session_id']}/frames/current"
        )
        self.assertEqual(status, 200, current)
        self.assertEqual(current["frame"]["frame_seq"], 1)

        # Resend returns the identical manifest and session.
        status, replay = self.request("POST", "/bookings/b1/pickup")
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay["manifest"], manifest)
        self.assertEqual(replay["session_id"], body["session_id"])
        self.assertEqual(replay["frame"], frame)

        # Status query exposes both manifest and session.
        status, fetched = self.request("GET", "/bookings/b1")
        self.assertEqual(status, 200, fetched)
        self.assertEqual(fetched["booking"]["manifest"], manifest)
        self.assertEqual(
            fetched["booking"]["session_id"], body["session_id"]
        )
        status, alias = self.request("GET", "/bookings/b1/status")
        self.assertEqual(status, 200, alias)
        self.assertEqual(alias["booking"]["manifest"], manifest)

    def test_pickup_requires_registration_and_valid_session_id(self) -> None:
        status, body = self.request("POST", "/bookings/x/pickup")
        self.assertEqual(status, 404)
        self.setup_tour_and_sheets()
        self.book("b1", "single", "A", 0, 5)
        status, body = self.request(
            "POST", "/bookings/b1/pickup", {"session_id": "chosen-show"}
        )
        self.assertEqual(status, 201, body)
        self.assertEqual(body["session_id"], "chosen-show")
        # Reusing an existing session id for a different pickup is a conflict.
        self.book("b2", "single", "A", 6, 10)
        status, body = self.request(
            "POST", "/bookings/b2/pickup", {"session_id": "chosen-show"}
        )
        self.assertEqual(status, 409, body)

    def test_late_booking_respects_picked_up_manifest(self) -> None:
        self.setup_tour_and_sheets()
        self.book("pinned", "single", "A", 5, 10)
        self.request("POST", "/bookings/pinned/pickup")
        # A three-screen show cannot fit while the pinned single-screen
        # show occupies its device.
        status, body = self.book("trio", "trio", "A", 5, 10)
        self.assertEqual(status, 409, body)
        # The pinned manifest did not move.
        status, body = self.request("GET", "/bookings/pinned")
        self.assertEqual(status, 200, body)
        self.assertIsNotNone(body["booking"]["manifest"])

    def test_direct_session_open_does_not_consume_tour_devices(self) -> None:
        self.setup_tour_and_sheets()
        status, body = self.book("b1", "main", "A", 5, 10)
        self.assertEqual(status, 201, body)
        # Plain /sessions still works and takes no devices.
        status, body = self.request(
            "POST", "/sessions", {"session_id": "plain", "sheet_id": "main"}
        )
        self.assertEqual(status, 201, body)
        status, body = self.request("GET", "/bookings/b1")
        self.assertEqual(body["booking"]["status"], "booked")
        self.assertIsNone(body["booking"]["manifest"])
        # Device capacity is unchanged: a three-screen show still cannot fit.
        status, body = self.book("trio", "trio", "A", 5, 10)
        self.assertEqual(status, 409, body)

    # ------------------------------------------------------------ durability

    def test_restart_preserves_registration_bookings_and_pickup(self) -> None:
        self.setup_tour_and_sheets()
        self.book("b1", "main", "A", 5, 15)
        status, picked = self.request("POST", "/bookings/b1/pickup")
        self.assertEqual(status, 201, picked)
        self.book("b2", "single", "A", 15, 20)
        manifest = picked["manifest"]
        session_id = picked["session_id"]

        self.restart_server()

        status, tour = self.request("GET", "/tour")
        self.assertEqual(status, 200)
        self.assertEqual(tour["tour"]["tour_id"], "road")
        status, booking = self.request("GET", "/bookings/b1")
        self.assertEqual(status, 200)
        self.assertEqual(booking["booking"]["status"], "picked_up")
        self.assertEqual(booking["booking"]["manifest"], manifest)
        status, booking2 = self.request("GET", "/bookings/b2")
        self.assertEqual(booking2["booking"]["status"], "booked")
        status, current = self.request(
            "GET", f"/sessions/{session_id}/frames/current"
        )
        self.assertEqual(status, 200)
        self.assertEqual(current["frame"]["reason"], "open")
        # Pickup replay after restart is still the original handoff.
        status, replay = self.request("POST", "/bookings/b1/pickup")
        self.assertEqual(status, 200)
        self.assertEqual(replay["manifest"], manifest)

    # --------------------------------------------------------- concurrency

    def test_concurrent_booking_cancel_pickup_is_serializable(self) -> None:
        self.setup_tour_and_sheets()
        # Each trio booking needs all three devices at A; only one can
        # overlap.  Exactly one of the racing bookings can win.
        results: Dict[str, Any] = {}
        lock = threading.Lock()

        def race(name: str) -> None:
            status, body = self.book(name, "trio", "A", 50, 60)
            with lock:
                results[name] = (status, body)

        threads = [
            threading.Thread(target=race, args=(f"t{i}",)) for i in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        created = [name for name, (status, _) in results.items()
                   if status == 201]
        rejected = [name for name, (status, _) in results.items()
                    if status == 409]
        self.assertEqual(len(created), 1, results)
        self.assertEqual(len(rejected), 5)

        status, body = self.request("GET", "/bookings")
        self.assertEqual(len(body["bookings"]), 1)
        winner = created[0]

        # Concurrent pickup of the winner must create exactly one session
        # and its opening frame.
        pickup_results: Dict[str, Any] = {}

        def pickup(key: str) -> None:
            status, body = self.request(
                "POST", f"/bookings/{winner}/pickup",
                {"session_id": "race-show"},
            )
            with lock:
                pickup_results[key] = (status, body)

        threads = [
            threading.Thread(target=pickup, args=(f"p{i}",)) for i in range(6)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)
        statuses = {status for status, _ in pickup_results.values()}
        # The first pickup creates the session (201); identical resends
        # return the original manifest (200).
        self.assertTrue(statuses <= {200, 201}, pickup_results)
        self.assertIn(201, statuses)
        manifests = {json.dumps(body["manifest"], sort_keys=True)
                     for _, body in pickup_results.values()}
        self.assertEqual(len(manifests), 1)

        # Exactly one projection session exists for the handoff.
        status, sessions = self.request("GET", "/sessions")
        matching = [
            s for s in sessions["sessions"]
            if s["session_id"] == "race-show"
        ]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["frame_count"], 1)
        # And exactly one pickup session per booking status query.
        status, body = self.request("GET", f"/bookings/{winner}")
        self.assertEqual(body["booking"]["session_id"], "race-show")

    def test_concurrent_cancel_and_pickup_leave_no_half_state(self) -> None:
        self.setup_tour_and_sheets()
        self.book("b1", "single", "A", 30, 40)
        barrier = threading.Barrier(2)
        outcomes: Dict[str, Any] = {}
        lock = threading.Lock()

        def do_pickup() -> None:
            barrier.wait(timeout=10)
            outcome = self.request("POST", "/bookings/b1/pickup")
            with lock:
                outcomes["pickup"] = outcome

        def do_cancel() -> None:
            barrier.wait(timeout=10)
            outcome = self.request("POST", "/bookings/b1/cancel")
            with lock:
                outcomes["cancel"] = outcome

        threads = [
            threading.Thread(target=do_pickup),
            threading.Thread(target=do_cancel),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=20)

        status, booking = self.request("GET", "/bookings/b1")
        self.assertEqual(status, 200)
        pickup_status = outcomes["pickup"][0]
        cancel_status = outcomes["cancel"][0]
        # Serial orders: cancel then pickup -> cancel 200 / pickup 409;
        # pickup then cancel -> pickup 201 / cancel 409.
        self.assertTrue(
            (pickup_status, cancel_status) in ((409, 200), (201, 409)),
            outcomes,
        )
        if pickup_status == 201:
            self.assertEqual(booking["booking"]["status"], "picked_up")
            self.assertIsNotNone(booking["booking"]["manifest"])
        else:
            self.assertEqual(booking["booking"]["status"], "cancelled")
            self.assertIsNone(booking["booking"]["manifest"])
        # If pickup failed, no orphan session or opening frame exists.
        if pickup_status == 409:
            status, sessions = self.request("GET", "/sessions")
            self.assertEqual(sessions["sessions"], [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
