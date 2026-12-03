"""Domain tests for the tour scheduler.

The tests use the real archive and projection stores against one temporary
SQLite database, so sheets resolve actual published text and a pickup creates
a real opening frame in the same transaction.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from subtitle_archive.errors import (  # noqa: E402
    ConflictError,
    NotFoundError,
    ValidationError,
)
from subtitle_archive.projection import ProjectionStore  # noqa: E402
from subtitle_archive.store import ArchiveStore  # noqa: E402
from subtitle_archive.tour import TourStore, find_assignment  # noqa: E402

LINES = [f"巡演第 {i} 行 字幕原文" for i in range(1, 13)]


def sheet(sheet_id: str, screens, line_base: int = 1) -> dict:
    return {
        "sheet_id": sheet_id,
        "play_id": "play",
        "version": 1,
        "screens": list(screens),
        "cues": [
            {
                "cue_id": f"{sheet_id}-{index}",
                "screen": screen,
                "start_ms": 0,
                "end_ms": 1000,
                "start_line": line_base + index,
                "end_line": line_base + index,
            }
            for index, screen in enumerate(screens)
        ],
    }


# A <-> B takes 2; B <-> C takes 3.  A -> C direct would be 9, so the
# interesting shortest path A->C is 5 and C->A is unreachable.
BASE_TOUR = {
    "tour_id": "tour",
    "venues": ["A", "B", "C"],
    "routes": [
        {"from": "A", "to": "B", "minutes": 2},
        {"from": "B", "to": "A", "minutes": 2},
        {"from": "B", "to": "C", "minutes": 3},
        {"from": "C", "to": "B", "minutes": 3},
        {"from": "A", "to": "C", "minutes": 9},
    ],
    "devices": [
        {"device_id": "D1", "venue_id": "A"},
        {"device_id": "D2", "venue_id": "A"},
        {"device_id": "D3", "venue_id": "B"},
        {"device_id": "D4", "venue_id": "C"},
    ],
}


class TourDomainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "tour.db"
        self.archive = ArchiveStore(self.db_path)
        self.archive.import_play(play_id="play", title="巡演剧", lines=LINES)
        self.proj = ProjectionStore(self.db_path)
        self.tour = TourStore(self.db_path, projection=self.proj)

    def tearDown(self) -> None:
        self.temp.cleanup()

    # ----------------------------------------------------------- helpers

    def register(self, payload: dict = BASE_TOUR) -> dict:
        return self.tour.register_tour(payload)["tour"]

    def add_sheet(self, sheet_id: str, screens=("S1", "S2")) -> dict:
        return self.proj.register_sheet(sheet(sheet_id, screens))

    def book(self, booking_id: str, sheet_id: str, venue: str,
             start: int, end: int) -> dict:
        result = self.tour.book({
            "booking_id": booking_id,
            "sheet_id": sheet_id,
            "venue_id": venue,
            "interval": [start, end],
        })
        return result["booking"]

    # ------------------------------------------------------ registration

    def test_registration_is_fixed_and_validated(self) -> None:
        tour = self.register()
        self.assertEqual(tour["venues"], ["A", "B", "C"])
        self.assertEqual([d["device_id"] for d in tour["devices"]],
                         ["D1", "D2", "D3", "D4"])
        self.assertEqual(len(tour["routes"]), 5)
        # Registration is fixed: identical resend is idempotent, any change
        # is rejected for the whole tour.
        again = self.tour.register_tour(BASE_TOUR)
        self.assertFalse(again["created"])
        changed = dict(BASE_TOUR, venues=["A", "B"], devices=[
            {"device_id": "D1", "venue_id": "A"},
            {"device_id": "D2", "venue_id": "B"},
        ], routes=[{"from": "A", "to": "B", "minutes": 2}])
        with self.assertRaises(ConflictError):
            self.tour.register_tour(changed)
        # Even a structurally invalid change cannot alter the fixed tour.
        with self.assertRaises((ConflictError, ValidationError)):
            self.tour.register_tour(dict(
                BASE_TOUR,
                devices=[{"device_id": "D1", "venue_id": "A"}],
            ))

    def test_registration_validation(self) -> None:
        bad_route = dict(BASE_TOUR)
        bad_route["routes"] = [{"from": "A", "to": "B", "minutes": 0}]
        with self.assertRaises(ValidationError):
            self.tour.register_tour(bad_route)
        with self.assertRaises(ValidationError):
            self.tour.register_tour(dict(
                BASE_TOUR,
                routes=[{"from": "A", "to": "B", "minutes": -3}],
            ))
        with self.assertRaises(ValidationError):
            self.tour.register_tour(dict(
                BASE_TOUR,
                routes=[{"from": "A", "to": "Z", "minutes": 3}],
            ))
        with self.assertRaises(ValidationError):
            self.tour.register_tour(dict(
                BASE_TOUR,
                devices=[{"device_id": "D1", "venue_id": "Z"}],
            ))
        with self.assertRaises(ConflictError):
            self.tour.register_tour(dict(
                BASE_TOUR,
                devices=[
                    {"device_id": "D1", "venue_id": "A"},
                    {"device_id": "D1", "venue_id": "B"},
                ],
            ))
        with self.assertRaises(ValidationError):
            self.tour.register_tour(dict(BASE_TOUR, venues=[]))

    def test_registration_accepts_alternate_shapes(self) -> None:
        tour = self.tour.register_tour({
            "venues": ["A", "B"],
            "devices": {"D1": "A", "D2": "B"},
            "routes": {"A": {"B": 4}},
        })["tour"]
        self.assertEqual([d["device_id"] for d in tour["devices"]],
                         ["D1", "D2"])
        self.assertEqual(tour["routes"],
                         [{"from": "A", "to": "B", "minutes": 4}])

    # ------------------------------------------------------ booking basics

    def test_booking_lists_per_screen_devices_and_promises(self) -> None:
        self.register()
        self.add_sheet("main", ("S1", "S2"))
        booking = self.book("b1", "main", "A", 10, 20)
        self.assertEqual(booking["status"], "booked")
        self.assertEqual(booking["venue_id"], "A")
        self.assertEqual(booking["interval"], {"start": 10, "end": 20})
        self.assertEqual(booking["screen_ids"], ["S1", "S2"])
        self.assertEqual(booking["manifest"], None)
        for entry in booking["screens"]:
            self.assertTrue(entry["devices"])
            self.assertIn(entry["assigned_device"], entry["devices"])

        # Stable status query by id.
        fetched = self.tour.get_booking("b1")
        self.assertEqual(fetched["status"], "booked")
        listed = self.tour.list_bookings(venue="A")
        self.assertEqual([b["booking_id"] for b in listed], ["b1"])

    def test_booking_requires_registration_and_known_venue(self) -> None:
        self.add_sheet("main", ("S1",))
        with self.assertRaises(ConflictError):
            self.tour.book({
                "booking_id": "b1", "sheet_id": "main",
                "venue_id": "A", "interval": [0, 10],
            })
        self.register()
        with self.assertRaises(ValidationError):
            self.tour.book({
                "booking_id": "b1", "sheet_id": "main",
                "venue_id": "Z", "interval": [0, 10],
            })
        with self.assertRaises(NotFoundError):
            self.tour.book({
                "booking_id": "b1", "sheet_id": "nope",
                "venue_id": "A", "interval": [0, 10],
            })
        with self.assertRaises(ValidationError):
            self.tour.book({
                "booking_id": "b1", "sheet_id": "main",
                "venue_id": "A", "interval": [5, 5],
            })
        with self.assertRaises(ValidationError):
            self.tour.book({
                "booking_id": "b1", "sheet_id": "main",
                "venue_id": "A", "interval": [-1, 5],
            })

    def test_booking_idempotency_requires_identical_params(self) -> None:
        self.register()
        self.add_sheet("main", ("S1",))
        first = self.tour.book({
            "booking_id": "b1", "sheet_id": "main",
            "venue_id": "A", "interval": [0, 10],
        })
        self.assertTrue(first["created"])
        again = self.tour.book({
            "booking_id": "b1", "sheet_id": "main",
            "venue_id": "A", "interval": [0, 10],
        })
        self.assertFalse(again["created"])
        self.assertEqual(len(self.tour.list_bookings()), 1)
        with self.assertRaises(ConflictError):
            self.tour.book({
                "booking_id": "b1", "sheet_id": "main",
                "venue_id": "A", "interval": [20, 30],
            })

    def test_same_venue_handoff_needs_no_travel_time(self) -> None:
        self.register(dict(BASE_TOUR, venues=["A"],
                           routes=[], devices=[
                               {"device_id": "D1", "venue_id": "A"},
                               {"device_id": "D2", "venue_id": "A"},
                           ]))
        self.add_sheet("s", ("S1",))
        # Touching intervals at the same venue reuse devices instantly.
        self.book("early", "s", "A", 0, 10)
        self.book("late", "s", "A", 10, 20)
        # A single device show between two single-device shows still works.
        self.tour.book({
            "booking_id": "big", "sheet_id": "s",
            "sheet_id_extra": "ignored", "venue_id": "A",
            "interval": [0, 10],
        })

    # ----------------------------------------------------------- travel

    def test_travel_time_is_enforced_and_exactly_arrival_ok(self) -> None:
        # Only one device at A, one show at B.  A->B takes 2.
        self.register({
            "tour_id": "t",
            "venues": ["A", "B"],
            "routes": [{"from": "A", "to": "B", "minutes": 2}],
            "devices": [{"device_id": "D1", "venue_id": "A"}],
        })
        self.add_sheet("s", ("S1",))
        # Start at B at 2: travel 0 -> 2, exactly enough.
        self.book("exact", "s", "B", 2, 10)
        # Start at B at 1: only one minute to travel -> rejected.
        with self.assertRaises(ConflictError):
            self.book("too-early", "s", "B", 1, 10)

    def test_back_to_back_uses_need_travel_between_them(self) -> None:
        self.register({
            "tour_id": "t",
            "venues": ["A", "B"],
            "routes": [
                {"from": "A", "to": "B", "minutes": 2},
                {"from": "B", "to": "A", "minutes": 2},
            ],
            "devices": [{"device_id": "D1", "venue_id": "A"}],
        })
        self.add_sheet("s", ("S1",))
        self.book("at-b", "s", "B", 10, 20)
        # Device is busy until 20 at B; back at A needs 2 minutes -> start 22.
        self.book("back-a", "s", "A", 22, 30)
        # Starting at 21 cannot work: only 1 minute to travel B->A.
        with self.assertRaises(ConflictError):
            self.book("too-soon", "s", "A", 21, 30)

    def test_paths_through_other_venues_are_allowed(self) -> None:
        # D4 starts at C; A->B->C path means C can travel to A in 5 minutes,
        # not the direct A->C route (9, and no C->A edge at all).
        self.register()
        self.add_sheet("s", ("S1",))
        # At t=0 only D1/D2 can serve A; D4 needs 5 minutes to get there.
        self.book("via-b", "s", "A", 5, 10)
        # At t=4 D4 cannot arrive via B (needs 5), but D1/D2 are at A.
        self.book("at-a-early", "s", "A", 4, 10)

    def test_device_stays_at_venue_for_the_whole_interval(self) -> None:
        self.register({
            "tour_id": "t",
            "venues": ["A", "B"],
            "routes": [
                {"from": "A", "to": "B", "minutes": 1},
                {"from": "B", "to": "A", "minutes": 1},
            ],
            "devices": [{"device_id": "D1", "venue_id": "A"}],
        })
        self.add_sheet("s", ("S1",))
        # Two shows at B back-to-back are fine, but an overlapping show at A
        # cannot steal the device mid-interval.
        self.book("b1", "s", "B", 10, 20)
        with self.assertRaises(ConflictError):
            self.book("a-overlap", "s", "A", 14, 30)
        self.book("a-after", "s", "A", 21, 30)

    # ------------------------------------------------- existing re-assignment

    def test_existing_unpicked_show_pushes_to_another_device(self) -> None:
        self.register(dict(BASE_TOUR, venues=["A"], routes=[], devices=[
            {"device_id": "D1", "venue_id": "A"},
            {"device_id": "D2", "venue_id": "A"},
            {"device_id": "D3", "venue_id": "A"},
        ]))
        self.add_sheet("one", ("S1",))
        self.add_sheet("two", ("S1", "S2"))
        first = self.book("single", "one", "A", 10, 20)
        # Two-screen show overlaps the single-screen booking; the first
        # booking must move to another device (its manifest is not fixed).
        second = self.book("double", "two", "A", 10, 20)
        self.assertEqual(second["status"], "booked")
        self.assertEqual(self.tour.get_booking("single")["status"], "booked")
        self.assertNotEqual(
            first["screens"][0]["assigned_device"],
            second["screens"][0]["assigned_device"],
        )
        # A three-screen show cannot fit with only one free device.
        with self.assertRaises(ConflictError):
            self.book("triple", "two", "A", 10, 30)

    def test_only_unpicked_bookings_can_be_reassigned(self) -> None:
        self.register(dict(BASE_TOUR, venues=["A"], routes=[], devices=[
            {"device_id": "D1", "venue_id": "A"},
            {"device_id": "D2", "venue_id": "A"},
            {"device_id": "D3", "venue_id": "A"},
        ]))
        self.add_sheet("s1", ("S1",))
        self.add_sheet("s2", ("S1", "S2"))
        self.add_sheet("s3", ("S1", "S2", "S3"))
        fixed = self.book("fixed", "s1", "A", 10, 20)
        picked = self.tour.pickup_booking("fixed")
        self.assertEqual(picked["status"] if "status" in picked else
                         picked["booking"]["status"], "picked_up")
        # Even though a three-screen show would fit if the picked-up show
        # moved, it may not move: its manifest is fixed.
        with self.assertRaises(ConflictError):
            self.book("triple", "s3", "A", 10, 20)

    def test_impossible_even_with_reassignment_is_rejected(self) -> None:
        self.register(dict(BASE_TOUR, venues=["A"], routes=[], devices=[
            {"device_id": "D1", "venue_id": "A"},
            {"device_id": "D2", "venue_id": "A"},
        ]))
        self.add_sheet("s3", ("S1", "S2", "S3"))
        with self.assertRaises(ConflictError):
            self.book("triple", "s3", "A", 10, 20)
        self.assertEqual(self.tour.list_bookings(), [])

    # --------------------------------------------------------------- cancel

    def test_cancel_only_unpicked_and_releases_commitments(self) -> None:
        self.register(dict(BASE_TOUR, venues=["A"], routes=[], devices=[
            {"device_id": "D1", "venue_id": "A"},
            {"device_id": "D2", "venue_id": "A"},
        ]))
        self.add_sheet("s1", ("S1",))
        self.add_sheet("s2", ("S1", "S2"))
        self.book("early", "s1", "A", 0, 10)
        self.book("mid", "s1", "A", 10, 20)
        self.book("late", "s1", "A", 20, 30)
        # Two-device show overlaps "mid", but mid can be cancelled.
        with self.assertRaises(ConflictError):
            self.book("double", "s2", "A", 10, 20)
        cancelled = self.tour.cancel_booking("mid")
        self.assertEqual(cancelled["booking"]["status"], "cancelled")
        self.book("double", "s2", "A", 10, 20)
        # Cancelling again is idempotent and reports cancelled.
        again = self.tour.cancel_booking("mid")
        self.assertTrue(again["cancelled"])
        self.assertEqual(again["booking"]["status"], "cancelled")

    def test_cancel_after_pickup_rejected(self) -> None:
        self.register()
        self.add_sheet("s", ("S1",))
        self.book("b1", "s", "A", 5, 10)
        self.tour.pickup_booking("b1")
        with self.assertRaises(ConflictError):
            self.tour.cancel_booking("b1")

    # --------------------------------------------------------------- pickup

    def test_pickup_creates_session_and_fixed_manifest_atomically(self) -> None:
        self.register()
        self.add_sheet("main", ("S1", "S2"))
        booking = self.book("b1", "main", "A", 5, 15)
        picked = self.tour.pickup_booking("b1")
        self.assertTrue(picked["created"])
        booking_after = picked["booking"]
        self.assertEqual(booking_after["status"], "picked_up")
        manifest = picked["manifest"]
        self.assertEqual(set(manifest), {"S1", "S2"})
        self.assertEqual(len(set(manifest.values())), 2)
        session = picked["session"]
        frame = picked["frame"]
        self.assertEqual(session["session_id"], picked["session_id"])
        self.assertEqual(session["sheet_id"], "main")
        self.assertEqual(frame["frame_seq"], 1)
        self.assertEqual(frame["reason"], "open")
        self.assertEqual(session["frame_count"], 1)
        # The opened picture is the existing projection opening picture.
        self.assertEqual(set(frame["picture"]["screens"]), {"S1", "S2"})
        self.assertEqual(
            frame["picture"]["screens"]["S1"]["lines"][0]["text"], LINES[0]
        )
        # Manifest is readable by id and by session.
        fetched = self.tour.get_booking("b1")
        self.assertEqual(fetched["manifest"], manifest)
        self.assertEqual(
            self.proj.get_session(picked["session_id"])["frame_count"], 1
        )

    def test_pickup_resend_returns_original_manifest_and_session(self) -> None:
        self.register()
        self.add_sheet("main", ("S1", "S2"))
        self.book("b1", "main", "A", 4, 9)
        first = self.tour.pickup_booking("b1")
        second = self.tour.pickup_booking("b1")
        self.assertFalse(second["created"])
        self.assertEqual(second["manifest"], first["manifest"])
        self.assertEqual(second["session_id"], first["session_id"])
        self.assertEqual(second["frame"], first["frame"])
        # Exactly one session and one opening frame exist.
        sessions = [
            s for s in self.proj.list_sessions()
            if s["session_id"] == first["session_id"]
        ]
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["frame_count"], 1)

    def test_pickup_requires_booked_and_not_cancelled(self) -> None:
        self.register()
        self.add_sheet("s", ("S1",))
        with self.assertRaises(NotFoundError):
            self.tour.pickup_booking("missing")
        self.book("b1", "s", "A", 0, 5)
        self.tour.cancel_booking("b1")
        with self.assertRaises(ConflictError):
            self.tour.pickup_booking("b1")

    def test_pickup_choice_must_keep_other_bookings_schedulable(self) -> None:
        # Two devices both start at A.  'early' is picked up first, so its
        # device is fixed; 'late' can still use the other one.  A third
        # two-screen booking cannot fit while 'early' is pinned.
        self.register(dict(BASE_TOUR, venues=["A"], routes=[], devices=[
            {"device_id": "D1", "venue_id": "A"},
            {"device_id": "D2", "venue_id": "A"},
            {"device_id": "D3", "venue_id": "A"},
        ]))
        self.add_sheet("s1", ("S1",))
        self.add_sheet("s2", ("S1", "S2"))
        self.add_sheet("s3", ("S1", "S2", "S3"))
        picked = self.book("early", "s1", "A", 0, 10)
        self.tour.pickup_booking("early")
        # Pickup pins the device.  A new three-screen show overlapping the
        # pinned single-screen show needs three *other* devices: only two
        # remain, so the booking must be rejected.
        with self.assertRaises(ConflictError):
            self.book("triple", "s3", "A", 0, 10)
        # But a two-screen show is still fine with the remaining two.
        self.book("pair", "s2", "A", 0, 10)
        # And the pinned show's assignment is unchanged.
        self.assertEqual(
            self.tour.get_booking("early")["screens"][0]["assigned_device"],
            picked["screens"][0]["assigned_device"],
        )

    def test_pickup_across_venues_respects_travel_from_pinned_use(self) -> None:
        # D1 starts at A.  A show at B 10..20 is picked up -> D1 must travel
        # to B.  A later show at A at 21 needs D1 back at A in 1 minute but
        # B->A takes 2, so it cannot use D1: only 1 device overall -> reject.
        self.register({
            "tour_id": "t",
            "venues": ["A", "B"],
            "routes": [
                {"from": "A", "to": "B", "minutes": 2},
                {"from": "B", "to": "A", "minutes": 2},
            ],
            "devices": [{"device_id": "D1", "venue_id": "A"}],
        })
        self.add_sheet("s", ("S1",))
        self.book("at-b", "s", "B", 10, 20)
        self.tour.pickup_booking("at-b")
        with self.assertRaises(ConflictError):
            self.book("too-soon", "s", "A", 21, 30)
        self.book("fine", "s", "A", 22, 30)

    # ------------------------------------------------------- freeze guarantee

    def test_manifest_unchanged_by_later_bookings_and_console_ops(self) -> None:
        self.register()
        self.add_sheet("main", ("S1", "S2"))
        self.add_sheet("other", ("S1", "S2"))
        self.book("b1", "main", "A", 0, 10)
        picked = self.tour.pickup_booking("b1")
        original = picked["manifest"]
        session_id = picked["session_id"]

        # Later booking overlapping the same venue in another venue, pickup
        # elsewhere, cancel of another show, console jump/advance and a
        # reserved sheet switch: none may rewrite the issued manifest.
        self.add_sheet("late", ("S1",))
        self.book("b2", "late", "B", 10, 20)
        self.tour.book({
            "booking_id": "b3", "sheet_id": "main",
            "venue_id": "A", "interval": [10, 20],
        })
        self.tour.pickup_booking("b2")
        self.tour.cancel_booking("b3")
        self.proj.apply_control(session_id, "advance", {
            "request_id": "adv", "control_version": 0, "delta_ms": 500,
        })
        self.proj.apply_control(session_id, "jump", {
            "request_id": "jmp", "control_version": 1, "to_ms": 100,
        })
        self.proj.apply_control(session_id, "reserve", {
            "request_id": "res", "control_version": 2,
            "switch_at_ms": 500, "sheet_id": "other",
        })
        self.proj.apply_control(session_id, "advance", {
            "request_id": "adv2", "control_version": 3, "delta_ms": 1000,
        })
        self.assertEqual(self.tour.get_booking("b1")["manifest"], original)
        self.assertEqual(self.tour.pickup_booking("b1")["manifest"], original)

    # ----------------------------------------------------------- restart

    def test_restart_preserves_commitments_and_pickups(self) -> None:
        self.register()
        self.add_sheet("main", ("S1", "S2"))
        self.add_sheet("later", ("S1",))
        self.book("b1", "main", "A", 0, 10)
        picked = self.tour.pickup_booking("b1")
        self.book("b2", "later", "A", 10, 20)

        restarted_proj = ProjectionStore(self.db_path)
        restarted = TourStore(self.db_path, projection=restarted_proj)
        tour = restarted.get_tour()
        self.assertEqual(tour["tour_id"], "tour")
        self.assertEqual(
            restarted.get_booking("b1")["manifest"], picked["manifest"]
        )
        self.assertEqual(
            restarted_proj.get_session(picked["session_id"])["frame_count"], 1
        )
        # The pinned pickup still blocks cancelling and still counts.
        with self.assertRaises(ConflictError):
            restarted.cancel_booking("b1")
        second = restarted.pickup_booking("b1")
        self.assertFalse(second["created"])
        self.assertEqual(second["manifest"], picked["manifest"])

    # ----------------------------------------------------------- solver

    def test_solver_prefers_valid_witnesses_per_screen(self) -> None:
        tour = self.register()
        self.add_sheet("s3", ("S1", "S2", "S3"))
        # By minute 5 all four devices can reach A (D3 needs 2, D4 needs 5).
        booked = self.tour.book({
            "booking_id": "b1", "sheet_id": "s3",
            "venue_id": "A", "interval": [5, 15],
        })["booking"]
        for entry in booked["screens"]:
            self.assertTrue(entry["devices"])
            # Every offered device can actually be pinned for that screen.
            for device in entry["devices"]:
                slots = [
                    {
                        "booking_id": "b1", "venue": "A",
                        "start": 5, "end": 15,
                        "screens": ["S1", "S2", "S3"], "fixed": None,
                    }
                ]
                self.assertIsNotNone(
                    find_assignment(
                        tour, slots,
                        extra_fixed={("b1", entry["screen_id"]): device},
                    )
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
