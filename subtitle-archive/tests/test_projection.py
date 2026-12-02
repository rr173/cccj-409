"""Domain tests for the theater projection / show-control feature.

These tests exercise ``ProjectionStore`` directly against a temporary SQLite
database that is also populated through the real ``ArchiveStore``, so the cue
sheet line references resolve through the actual immutable version layout.
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from subtitle_archive.errors import ConflictError, NotFoundError, ValidationError  # noqa: E402
from subtitle_archive.meter import Meter  # noqa: E402
from subtitle_archive.projection import ProjectionStore  # noqa: E402
from subtitle_archive.store import ArchiveStore  # noqa: E402

LINES = [f"第 {i:02d} 行 剧场字幕原文 演出" for i in range(1, 13)]

SHEET_A = {
    "sheet_id": "sheet-a",
    "play_id": "play",
    "version": 1,
    "title": "主提示单 A",
    "screens": ["S1", "S2"],
    "cues": [
        # S1: touching intervals [0,3000) -> [3000,6000)
        {"cue_id": "a1", "screen": "S1", "start_ms": 0, "end_ms": 3000,
         "start_line": 1, "end_line": 2},
        {"cue_id": "a2", "screen": "S1", "start_ms": 3000, "end_ms": 6000,
         "start_line": 3, "end_line": 4},
        # S2 starts later and ends inside the A2 window.
        {"cue_id": "b1", "screen": "S2", "start_ms": 1000, "end_ms": 4000,
         "start_line": 5, "end_line": 5},
    ],
}

SHEET_B = {
    "sheet_id": "sheet-b",
    "play_id": "play",
    "version": 1,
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

SHEET_C = {
    "sheet_id": "sheet-c",
    "play_id": "play",
    "version": 1,
    "screens": ["S1", "S2"],
    "cues": [
        {"cue_id": "e1", "screen": "S1", "start_ms": 5000, "end_ms": 10000,
         "start_line": 10, "end_line": 11},
    ],
}

BLANK_SHEET = {
    "sheet_id": "blank",
    "play_id": "play",
    "version": 1,
    "screens": ["S1"],
    "cues": [],
}


class ProjectionDomainTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "archive.db"
        self.meter = Meter()
        self.archive = ArchiveStore(self.db_path, meter=self.meter)
        self.archive.import_play(play_id="play", title="测试剧", lines=LINES)
        self.proj = ProjectionStore(self.db_path, meter=self.meter)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def register(self, payload: dict) -> dict:
        return self.proj.register_sheet(payload)

    def open_session(self, sheet_id: str = "sheet-a", session_id: str = "show") -> dict:
        return self.proj.open_session(
            {"session_id": session_id, "sheet_id": sheet_id}
        )

    def control(self, session_id: str, kind: str, request_id: str,
                version: int, **params) -> dict:
        payload = {"request_id": request_id, "control_version": version}
        payload.update(params)
        result, replayed = self.proj.apply_control(session_id, kind, payload)
        self.assertFalse(replayed)
        return result

    # ----------------------------------------------------------- registration

    def test_register_sheet_is_fixed_and_resolves_lines(self) -> None:
        sheet = self.register(SHEET_A)
        self.assertEqual(sheet["sheet_id"], "sheet-a")
        self.assertEqual(sheet["play_id"], "play")
        self.assertEqual(sheet["version"], 1)
        self.assertEqual(sheet["screen_ids"], ["S1", "S2"])
        self.assertEqual([c["cue_id"] for c in sheet["cues"]], ["a1", "a2", "b1"])
        self.assertEqual(sheet["cues"][0]["start_line"], 1)

        listed = self.proj.list_sheets()
        self.assertEqual([s["sheet_id"] for s in listed], ["sheet-a"])
        self.assertEqual(listed[0]["cue_count"], 3)

        # Re-registering the same id is a conflict; sheets are immutable.
        with self.assertRaises(ConflictError):
            self.register(SHEET_A)

    def test_touching_intervals_allowed_overlap_rejected(self) -> None:
        touching = {
            "sheet_id": "touch", "play_id": "play", "version": 1,
            "screens": ["S1"],
            "cues": [
                {"cue_id": "t1", "screen": "S1", "start_ms": 0, "end_ms": 100,
                 "start_line": 1, "end_line": 1},
                {"cue_id": "t2", "screen": "S1", "start_ms": 100, "end_ms": 200,
                 "start_line": 2, "end_line": 2},
            ],
        }
        sheet = self.register(touching)
        self.assertEqual(len(sheet["cues"]), 2)

        overlapping = dict(touching, sheet_id="overlap", cues=[
            touching["cues"][0],
            dict(touching["cues"][1], cue_id="t3", start_ms=99, end_ms=200),
        ])
        with self.assertRaises(ValidationError) as ctx:
            self.register(overlapping)
        self.assertIn("overlap", str(ctx.exception))

    def test_registration_validation(self) -> None:
        # Unknown play / version.
        with self.assertRaises(NotFoundError):
            self.register(dict(SHEET_A, sheet_id="x1", play_id="nope"))
        with self.assertRaises(NotFoundError):
            self.register(dict(SHEET_A, sheet_id="x2", version=99))

        # Bad line range beyond the published version.
        with self.assertRaises(ValidationError):
            self.register(dict(
                SHEET_A, sheet_id="x3",
                cues=[dict(SHEET_A["cues"][0], end_line=99)],
            ))
        with self.assertRaises(ValidationError):
            self.register(dict(
                SHEET_A, sheet_id="x4",
                cues=[dict(SHEET_A["cues"][0], start_line=0)],
            ))
        with self.assertRaises(ValidationError):
            self.register(dict(
                SHEET_A, sheet_id="x5",
                cues=[dict(SHEET_A["cues"][0], start_line=5, end_line=3)],
            ))

        # Zero-length / reversed interval.
        with self.assertRaises(ValidationError):
            self.register(dict(
                SHEET_A, sheet_id="x6",
                cues=[dict(SHEET_A["cues"][0], start_ms=10, end_ms=10)],
            ))

        # Cue references a screen outside the declared set.
        with self.assertRaises(ValidationError):
            self.register(dict(
                SHEET_A, sheet_id="x7",
                cues=[dict(SHEET_A["cues"][0], screen="S9")],
            ))

        # Duplicate screen in the set.
        with self.assertRaises(ValidationError):
            self.register(dict(SHEET_A, sheet_id="x8", screens=["S1", "S1"]))

        # Empty screen set.
        with self.assertRaises(ValidationError):
            self.register(dict(SHEET_A, sheet_id="x9", screens=[]))

        # Duplicate cue id inside one sheet.
        with self.assertRaises(ConflictError):
            self.register(dict(
                SHEET_A, sheet_id="x10",
                cues=[SHEET_A["cues"][0], dict(SHEET_A["cues"][0])],
            ))

    def test_integer_screen_and_cue_ids_accepted(self) -> None:
        sheet = self.register({
            "sheet_id": "num", "play_id": "play", "version": 1,
            "screens": [1, 2],
            "cues": [
                {"cue_id": 101, "screen": 1, "start_ms": 0, "end_ms": 100,
                 "start_line": 1, "end_line": 1},
                {"cue_id": 102, "screen": 2, "start_ms": 0, "end_ms": 100,
                 "start_line": 2, "end_line": 2},
            ],
        })
        self.assertEqual(sheet["screen_ids"], ["1", "2"])
        self.assertEqual({c["cue_id"] for c in sheet["cues"]}, {"101", "102"})

    # ------------------------------------------------------------- opening

    def test_open_frame_is_complete_annotated_picture(self) -> None:
        self.register(SHEET_A)
        opened = self.open_session()
        session = opened["session"]
        frame = opened["frame"]
        self.assertTrue(opened["created"])
        self.assertEqual(session["session_id"], "show")
        self.assertEqual(session["clock_ms"], 0)
        self.assertEqual(session["control_version"], 0)
        self.assertEqual(session["frame_count"], 1)
        self.assertEqual(session["current_sheet_id"], "sheet-a")
        self.assertIsNone(session["pending_switch"])

        self.assertEqual(frame["frame_seq"], 1)
        self.assertEqual(frame["at_ms"], 0)
        self.assertEqual(frame["reason"], "open")
        picture = frame["picture"]
        self.assertEqual(set(picture["screens"].keys()), {"S1", "S2"})

        s1 = picture["screens"]["S1"]
        self.assertTrue(s1["active"])
        self.assertEqual(s1["cue_id"], "a1")
        self.assertEqual(s1["version"], 1)
        self.assertEqual(s1["interval"], {"start_ms": 0, "end_ms": 3000})
        self.assertEqual(
            [entry["line"] for entry in s1["lines"]], [1, 2]
        )
        for entry in s1["lines"]:
            self.assertEqual(entry["cue_id"], "a1")
            self.assertEqual(entry["sheet_id"], "sheet-a")
            self.assertEqual(entry["version"], 1)
            self.assertEqual(entry["text"], LINES[entry["line"] - 1])
            self.assertTrue(entry["line_uid"])

        # S2 has no cue at t=0 (b1 starts at 1000): blank but present.
        s2 = picture["screens"]["S2"]
        self.assertFalse(s2["active"])
        self.assertEqual(s2["lines"], [])
        self.assertIsNone(s2["cue_id"])

    def test_open_unknown_sheet_404(self) -> None:
        with self.assertRaises(NotFoundError):
            self.proj.open_session({"session_id": "s", "sheet_id": "missing"})

    def test_reopen_same_session_same_sheet_is_idempotent(self) -> None:
        self.register(SHEET_A)
        first = self.open_session(session_id="show")
        second = self.proj.open_session({"session_id": "show", "sheet_id": "sheet-a"})
        self.assertFalse(second["created"])
        self.assertEqual(second["frame"]["frame_seq"], 1)
        self.assertEqual(self.proj.get_session("show")["frame_count"], 1)

        self.register(SHEET_B)
        with self.assertRaises(ConflictError):
            self.proj.open_session({"session_id": "show", "sheet_id": "sheet-b"})

    # -------------------------------------------------------------- advance

    def test_advance_generates_one_frame_per_change_moment_combined(self) -> None:
        self.register(SHEET_A)
        self.open_session()

        # 0 -> 1000: only S2's b1 starts exactly at 1000.
        r1 = self.control("show", "advance", "adv-1", 0, delta_ms=1000)
        self.assertEqual(r1["control_version"], 1)
        self.assertEqual(r1["clock_ms"], 1000)
        self.assertEqual(
            [(f["frame_seq"], f["at_ms"], f["reason"]) for f in r1["frames"]],
            [(2, 1000, "advance")],
        )
        frame2 = r1["frames"][0]
        self.assertEqual(
            [s["screen_id"] for s in frame2["picture"]["screens"].values()],
            ["S1", "S2"],
        )
        # At t=1000 S1 still shows a1 ([0,3000)); S2 now shows b1 line 5.
        self.assertEqual(frame2["picture"]["screens"]["S1"]["cue_id"], "a1")
        s2 = frame2["picture"]["screens"]["S2"]
        self.assertEqual(s2["cue_id"], "b1")
        self.assertEqual([e["line"] for e in s2["lines"]], [5])
        self.assertEqual(s2["lines"][0]["text"], LINES[4])

        # 1000 -> 3000: boundary at 3000 (S1 a1 ends / a2 starts).
        r2 = self.control("show", "advance", "adv-2", 1, delta_ms=2000)
        self.assertEqual(
            [(f["frame_seq"], f["at_ms"]) for f in r2["frames"]], [(3, 3000)]
        )
        self.assertEqual(r2["frames"][0]["picture"]["screens"]["S1"]["cue_id"], "a2")
        self.assertEqual(
            [e["line"] for e in r2["frames"][0]["picture"]["screens"]["S1"]["lines"]],
            [3, 4],
        )

        # Absolute target form: 3000 -> 6000 crosses the S2 b1 end at 4000
        # and the S1 a2 end at 6000 (endpoint included, left-closed semantics).
        r3 = self.control("show", "advance", "adv-3", 2, to_ms=6000)
        moments = [(f["frame_seq"], f["at_ms"]) for f in r3["frames"]]
        self.assertEqual(moments, [(4, 4000), (5, 6000)])
        # Frame @4000: S2 b1 ended -> blank; S1 still a2 until 6000.
        f4 = r3["frames"][0]
        self.assertFalse(f4["picture"]["screens"]["S2"]["active"])
        self.assertEqual(f4["picture"]["screens"]["S1"]["cue_id"], "a2")
        # Frame @6000: S1 a2 ends -> blank too.
        f5 = r3["frames"][1]
        self.assertFalse(f5["picture"]["screens"]["S1"]["active"])
        self.assertFalse(f5["picture"]["screens"]["S2"]["active"])

        session = self.proj.get_session("show")
        self.assertEqual(session["clock_ms"], 6000)
        self.assertEqual(session["control_version"], 3)
        self.assertEqual(session["frame_count"], 5)

    def test_advance_without_crossing_boundary_appends_no_frame(self) -> None:
        self.register(BLANK_SHEET)
        self.open_session(sheet_id="blank", session_id="blank-show")
        r = self.control("blank-show", "advance", "adv-zero", 0, delta_ms=5000)
        self.assertEqual(r["frames"], [])
        self.assertEqual(r["generated_frames"], 0)
        self.assertEqual(r["control_version"], 1)
        self.assertEqual(r["clock_ms"], 5000)
        self.assertEqual(self.proj.get_session("blank-show")["frame_count"], 1)
        # Current frame is still the opening blank frame.
        current = self.proj.current_frame("blank-show")
        self.assertEqual(current["frame"]["frame_seq"], 1)

    def test_advance_rejects_backward_and_negative(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        self.control("show", "advance", "a1", 0, delta_ms=5000)  # clock 5000, cv1
        with self.assertRaises(ValidationError):
            self.control("show", "advance", "a2", 1, to_ms=4999)
        with self.assertRaises(ValidationError):
            self.control("show", "advance", "a3", 1, delta_ms=-1)
        # The first advance crossed boundaries at 1000/3000/4000: open frame
        # plus three advance frames = 4.  Failed ops bump nothing.
        session = self.proj.get_session("show")
        self.assertEqual(session["control_version"], 1)
        self.assertEqual(session["frame_count"], 4)
        self.assertEqual(session["clock_ms"], 5000)

    def test_advance_delta_and_to_ms_conflict(self) -> None:
        self.register(BLANK_SHEET)
        self.open_session(sheet_id="blank", session_id="bs")
        with self.assertRaises(ValidationError):
            self.control("bs", "advance", "c1", 0, delta_ms=100, to_ms=200)

    # --------------------------------------------------------------- jumping

    def test_jump_any_position_one_frame_and_cancels_reservation(self) -> None:
        self.register(SHEET_A)
        self.register(SHEET_B)
        self.open_session()
        # cv 0 -> reserve B @9000 (clock 0, strictly later).
        r = self.control("show", "reserve", "res-1", 0,
                         switch_at_ms=9000, sheet_id="sheet-b")
        self.assertEqual(r["frames"], [])
        self.assertEqual(r["session"]["pending_switch"],
                         {"sheet_id": "sheet-b", "switch_at_ms": 9000,
                          "request_id": "res-1"})
        self.assertEqual(r["control_version"], 1)

        # Jump backwards to 500: exactly one frame, reservation canceled,
        # still under the initial sheet A.
        rj = self.control("show", "jump", "jump-1", 1, to_ms=500)
        self.assertEqual(len(rj["frames"]), 1)
        frame = rj["frames"][0]
        self.assertEqual(frame["frame_seq"], 2)
        self.assertEqual(frame["at_ms"], 500)
        self.assertEqual(frame["reason"], "jump")
        self.assertEqual(frame["sheet_id"], "sheet-a")
        self.assertEqual(frame["picture"]["screens"]["S1"]["cue_id"], "a1")
        self.assertEqual(rj["session"]["pending_switch"], None)
        self.assertEqual(rj["session"]["current_sheet_id"], "sheet-a")
        self.assertEqual(rj["session"]["clock_ms"], 500)
        self.assertEqual(rj["control_version"], 2)

        # Jump to a huge arbitrary non-negative ms: one blank-ish frame under A
        # (all A cues end by 6000).
        rj2 = self.control("show", "jump", "jump-2", 2, to_ms=10**9)
        self.assertEqual(len(rj2["frames"]), 1)
        self.assertEqual(rj2["frames"][0]["at_ms"], 10**9)
        self.assertFalse(rj2["frames"][0]["picture"]["screens"]["S1"]["active"])

    # ------------------------------------------------------------- reserves

    def test_reserve_replaces_previous_and_validates(self) -> None:
        self.register(SHEET_A)
        self.register(SHEET_B)
        self.register(SHEET_C)
        self.open_session()

        self.control("show", "reserve", "r1", 0,
                     switch_at_ms=10000, sheet_id="sheet-b")
        replaced = self.control("show", "reserve", "r2", 1,
                               switch_at_ms=12000, sheet_id="sheet-c")
        pending = replaced["session"]["pending_switch"]
        self.assertEqual(pending["sheet_id"], "sheet-c")
        self.assertEqual(pending["switch_at_ms"], 12000)
        self.assertEqual(pending["request_id"], "r2")

        # Switch time must be strictly after the current clock (0).
        with self.assertRaises(ValidationError):
            self.control("show", "reserve", "r3", 2,
                          switch_at_ms=0, sheet_id="sheet-b")
        # Unknown sheet.
        with self.assertRaises(NotFoundError):
            self.control("show", "reserve", "r4", 2,
                          switch_at_ms=100, sheet_id="nope")

        # Same play required: build a sheet for another play with same screens.
        self.archive.import_play(play_id="other", lines=["other line"] * 3)
        self.register({
            "sheet_id": "other-sheet", "play_id": "other", "version": 1,
            "screens": ["S1", "S2"], "cues": [],
        })
        with self.assertRaises(ValidationError):
            self.control("show", "reserve", "r5", 2,
                         switch_at_ms=100, sheet_id="other-sheet")

        # Same screen set required.
        self.register({
            "sheet_id": "diff-screens", "play_id": "play", "version": 1,
            "screens": ["S1", "S3"], "cues": [],
        })
        with self.assertRaises(ValidationError):
            self.control("show", "reserve", "r6", 2,
                         switch_at_ms=100, sheet_id="diff-screens")

        # Failed reservations do not replace the live pending one and do not
        # bump the version.
        session = self.proj.get_session("show")
        self.assertEqual(session["control_version"], 2)
        self.assertEqual(session["pending_switch"]["sheet_id"], "sheet-c")

    # ------------------------------------------------------- switch crossing

    def test_advance_crossing_switch_uses_old_then_new_sheet(self) -> None:
        self.register(SHEET_A)
        self.register(SHEET_B)
        self.open_session()
        # Clock stays 0; reserve B at exactly 7000.
        self.control("show", "reserve", "res-b", 0,
                     switch_at_ms=7000, sheet_id="sheet-b")
        # Advance 0 -> 10000 crosses T=7000.
        r = self.control("show", "advance", "cross", 1, delta_ms=10000)
        events = [(f["frame_seq"], f["at_ms"], f["reason"], f["sheet_id"])
                  for f in r["frames"]]
        # A boundaries in (0,7000): 1000 (b1 start), 3000 (a1/a2),
        # 4000 (b1 end), 6000 (a2 end).  At 7000 the switch frame under B.
        # B boundaries in (7000,10000]: 8000 (d1 end), 9000 (d3 end).
        self.assertEqual(events, [
            (2, 1000, "advance", "sheet-a"),
            (3, 3000, "advance", "sheet-a"),
            (4, 4000, "advance", "sheet-a"),
            (5, 6000, "advance", "sheet-a"),
            (6, 7000, "switch", "sheet-b"),
            (7, 8000, "advance", "sheet-b"),
            (8, 9000, "advance", "sheet-b"),
        ])

        switch_frame = r["frames"][4]
        self.assertEqual(switch_frame["reason"], "switch")
        self.assertEqual(switch_frame["sheet_id"], "sheet-b")
        # At t=7000 under B: d1 [5000,8000) active on S1 (lines 6-7);
        # d2 [5000,6500) ended, d3 [6500,9000) active on S2 (line 9).
        self.assertEqual(switch_frame["picture"]["screens"]["S1"]["cue_id"], "d1")
        self.assertEqual(
            [e["line"] for e in switch_frame["picture"]["screens"]["S1"]["lines"]],
            [6, 7],
        )
        self.assertEqual(switch_frame["picture"]["screens"]["S2"]["cue_id"], "d3")
        self.assertEqual(
            switch_frame["picture"]["screens"]["S2"]["lines"][0]["text"],
            LINES[8],
        )
        # At 8000 d1 ends -> S1 blank; at 9000 d3 ends -> S2 blank.
        self.assertFalse(r["frames"][5]["picture"]["screens"]["S1"]["active"])
        self.assertFalse(r["frames"][6]["picture"]["screens"]["S2"]["active"])

        session = r["session"]
        self.assertEqual(session["clock_ms"], 10000)
        self.assertEqual(session["current_sheet_id"], "sheet-b")
        self.assertIsNone(session["pending_switch"])
        self.assertEqual(session["control_version"], 2)

    def test_advance_ending_exactly_at_switch_fires_switch_frame(self) -> None:
        self.register(SHEET_A)
        self.register(SHEET_B)
        self.open_session()
        self.control("show", "reserve", "r", 0,
                     switch_at_ms=7000, sheet_id="sheet-b")
        r = self.control("show", "advance", "a", 1, to_ms=7000)
        moments = [(f["at_ms"], f["reason"], f["sheet_id"]) for f in r["frames"]]
        self.assertEqual(moments[-1], (7000, "switch", "sheet-b"))
        self.assertEqual(r["clock_ms"], 7000)
        self.assertEqual(r["session"]["current_sheet_id"], "sheet-b")

    def test_switch_frame_even_when_target_sheet_blank(self) -> None:
        self.register(SHEET_A)
        self.register(BLANK_SHEET)  # sheet id "blank", screens ["S1"]
        # The blank sheet has a different screen set (only S1), so reserve
        # validation rejects it for session show (S1,S2).  Make a matching
        # blank sheet with both screens instead.
        self.register({
            "sheet_id": "blank-two", "play_id": "play", "version": 1,
            "screens": ["S1", "S2"], "cues": [],
        })
        self.open_session()
        self.control("show", "reserve", "r", 0,
                     switch_at_ms=500, sheet_id="blank-two")
        r = self.control("show", "advance", "a", 1, delta_ms=500)
        self.assertEqual(
            [(f["frame_seq"], f["at_ms"], f["reason"]) for f in r["frames"]],
            [(2, 500, "switch")],
        )
        frame = r["frames"][0]
        self.assertTrue(all(
            not screen["active"] for screen in frame["picture"]["screens"].values()
        ))

    # ------------------------------------------------------- idempotency / cv

    def test_same_request_same_params_replays_first_result(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        first, replayed1 = self.proj.apply_control(
            "show", "advance",
            {"request_id": "req-1", "control_version": 0, "delta_ms": 1000},
        )
        self.assertFalse(replayed1)
        # Resend the exact same body after the version has moved on.
        second, replayed2 = self.proj.apply_control(
            "show", "advance",
            {"request_id": "req-1", "control_version": 0, "delta_ms": 1000},
        )
        self.assertTrue(replayed2)
        self.assertEqual(second, first)
        # The replay must not advance the clock/version again.
        session = self.proj.get_session("show")
        self.assertEqual(session["clock_ms"], 1000)
        self.assertEqual(session["control_version"], 1)
        self.assertEqual(session["frame_count"], 2)
        # Audit trail has exactly one request record.
        requests = self.proj.list_requests("show")
        self.assertEqual([r["request_id"] for r in requests], ["req-1"])

    def test_same_request_id_different_params_rejected(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        self.control("show", "advance", "req-1", 0, delta_ms=1000)
        with self.assertRaises(ConflictError):
            self.proj.apply_control(
                "show", "advance",
                {"request_id": "req-1", "control_version": 1, "delta_ms": 2000},
            )
        # Original state untouched.
        session = self.proj.get_session("show")
        self.assertEqual(session["clock_ms"], 1000)
        self.assertEqual(session["control_version"], 1)

    def test_new_request_with_stale_version_rejected(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        self.control("show", "advance", "req-1", 0, delta_ms=100)
        with self.assertRaises(ConflictError) as ctx:
            self.control("show", "advance", "req-2", 0, delta_ms=100)
        self.assertIn("stale control version", str(ctx.exception))
        session = self.proj.get_session("show")
        self.assertEqual(session["control_version"], 1)
        # The rejected request was not recorded.
        self.assertEqual(
            [r["request_id"] for r in self.proj.list_requests("show")], ["req-1"]
        )

    def test_missing_request_id_or_version_rejected(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        with self.assertRaises(ValidationError):
            self.proj.apply_control(
                "show", "advance", {"control_version": 0, "delta_ms": 10},
            )
        with self.assertRaises(ValidationError):
            self.proj.apply_control(
                "show", "advance", {"request_id": "r", "delta_ms": 10},
            )

    # ------------------------------------------------------------- concurrency

    def test_concurrent_identical_requests_effect_once(self) -> None:
        self.register(BLANK_SHEET)
        self.proj.open_session({"session_id": "conc", "sheet_id": "blank"})
        payload = {
            "request_id": "same-rid", "control_version": 0, "delta_ms": 100,
        }
        outcomes: list[tuple[dict, bool]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(8)

        def worker() -> None:
            barrier.wait()
            try:
                result = self.proj.apply_control("conc", "advance", dict(payload))
                outcomes.append(result)
            except BaseException as exc:  # noqa: BLE001 - collect for assertions
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 8)
        payloads = [json.dumps(resp, sort_keys=True) for resp, _ in outcomes]
        self.assertEqual(len(set(payloads)), 1)  # all return first result
        self.assertEqual(sum(1 for _, replayed in outcomes if not replayed), 1)
        self.assertEqual(sum(1 for _, replayed in outcomes if replayed), 7)
        session = self.proj.get_session("conc")
        self.assertEqual(session["control_version"], 1)
        self.assertEqual(session["clock_ms"], 100)
        self.assertEqual(session["frame_count"], 1)
        self.assertEqual(
            len(self.proj.list_requests("conc")), 1
        )

    def test_concurrent_distinct_requests_same_version_one_wins(self) -> None:
        self.register(BLANK_SHEET)
        self.proj.open_session({"session_id": "conc2", "sheet_id": "blank"})
        successes = []
        conflicts = []

        def worker(index: int) -> None:
            try:
                self.proj.apply_control(
                    "conc2", "advance",
                    {"request_id": f"rid-{index}", "control_version": 0,
                     "delta_ms": 10},
                )
                successes.append(index)
            except ConflictError:
                conflicts.append(index)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(len(successes), 1)
        self.assertEqual(len(conflicts), 11)
        session = self.proj.get_session("conc2")
        self.assertEqual(session["control_version"], 1)
        self.assertEqual(session["clock_ms"], 10)

    def test_concurrent_retry_protocol_linearizes_all_ops(self) -> None:
        """Each thread retries on stale version with its own request id until
        its advance commits; the final state equals some serial order in which
        every advance moved the clock by exactly delta."""
        self.register(BLANK_SHEET)
        self.proj.open_session({"session_id": "conc3", "sheet_id": "blank"})
        n_threads = 10
        delta = 25
        done: list[int] = []

        def worker(index: int) -> None:
            rid = f"serial-{index}"
            for _attempt in range(100):
                version = self.proj.get_session("conc3")["control_version"]
                try:
                    self.proj.apply_control(
                        "conc3", "advance",
                        {"request_id": rid, "control_version": version,
                         "delta_ms": delta},
                    )
                    done.append(index)
                    return
                except ConflictError:
                    continue
            raise AssertionError(f"worker {index} never committed")

        threads = [threading.Thread(target=worker, args=(i,))
                   for i in range(n_threads)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(sorted(done), list(range(n_threads)))
        session = self.proj.get_session("conc3")
        self.assertEqual(session["control_version"], n_threads)
        self.assertEqual(session["clock_ms"], n_threads * delta)

    # ------------------------------------------------------------- pagination

    def test_frame_pagination_cursor_and_valid_positions(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        # Produce frames at 1000, 3000, 4000, 6000 (seq 2..5).
        self.control("show", "advance", "a1", 0, delta_ms=1000)
        self.control("show", "advance", "a2", 1, delta_ms=2000)
        self.control("show", "advance", "a3", 2, to_ms=6000)

        page1 = self.proj.list_frames("show", limit=2)
        self.assertEqual([f["frame_seq"] for f in page1["frames"]], [1, 2])
        self.assertTrue(page1["has_more"])
        self.assertIsNotNone(page1["next_cursor"])

        page2 = self.proj.list_frames("show", cursor=page1["next_cursor"], limit=2)
        self.assertEqual([f["frame_seq"] for f in page2["frames"]], [3, 4])
        page3 = self.proj.list_frames("show", cursor=page2["next_cursor"], limit=2)
        self.assertEqual([f["frame_seq"] for f in page3["frames"]], [5])
        self.assertFalse(page3["has_more"])
        self.assertIsNone(page3["next_cursor"])

        # Offset-style position paging from the beginning (late reader).
        first = self.proj.list_frames("show", after_frame=0, limit=100)
        self.assertEqual([f["frame_seq"] for f in first["frames"]], [1, 2, 3, 4, 5])

        # A cursor from another session is rejected.
        self.register(BLANK_SHEET)
        self.proj.open_session({"session_id": "other", "sheet_id": "blank"})
        from subtitle_archive.projection import encode_position_cursor
        foreign_cursor = encode_position_cursor("other", 1)
        with self.assertRaises(ValidationError):
            self.proj.list_frames("show", cursor=foreign_cursor)

        # Invalid / out-of-range positions rejected.
        with self.assertRaises(ValidationError):
            self.proj.list_frames("show", after_frame=99)
        with self.assertRaises(ValidationError):
            self.proj.list_frames("show", cursor="not-a-cursor")
        with self.assertRaises(NotFoundError):
            self.proj.list_frames("missing")

        # Single frame lookup.
        frame = self.proj.get_frame("show", 3)
        self.assertEqual(frame["at_ms"], 3000)
        with self.assertRaises(NotFoundError):
            self.proj.get_frame("show", 99)

        # Current frame + resume cursor.
        current = self.proj.current_frame("show")
        self.assertEqual(current["frame"]["frame_seq"], 5)
        self.assertTrue(current["resume_cursor"])

    def test_screen_scoped_reads_validate_screen(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        current = self.proj.screen_current("show", "S2")
        self.assertEqual(current["screen_id"], "S2")
        self.assertIn("screen_picture", current)
        page = self.proj.screen_frames("show", "S1", limit=10)
        self.assertEqual(page["screen_id"], "S1")
        self.assertEqual(len(page["frames"]), 1)
        with self.assertRaises(NotFoundError):
            self.proj.screen_current("show", "S9")
        with self.assertRaises(NotFoundError):
            self.proj.screen_frames("show", "S9")

    # ---------------------------------------------------------- confirmations

    def test_confirm_is_idempotent_late_and_per_frame(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        self.control("show", "advance", "a1", 0, delta_ms=1000)  # frame 2 @1000

        first = self.proj.confirm_frame("show", "S1", 2)
        self.assertTrue(first["created"])
        self.assertFalse(first["duplicate"])
        again = self.proj.confirm_frame("show", "S1", 2)
        self.assertFalse(again["created"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["confirmed_at"], first["confirmed_at"])

        # The other screen can confirm the same frame independently.
        other = self.proj.confirm_frame("show", "S2", 2)
        self.assertTrue(other["created"])

        matrix = self.proj.list_confirmations("show")
        frame2 = next(f for f in matrix["frames"] if f["frame_seq"] == 2)
        self.assertEqual(frame2["confirmations"]["S1"]["confirmed"], True)
        self.assertEqual(frame2["confirmations"]["S2"]["confirmed"], True)
        self.assertIsNone(
            next(f for f in matrix["frames"] if f["frame_seq"] == 1)
            ["confirmations"]["S1"]
        )
        self.assertEqual(
            sorted((r["frame_seq"], r["screen_id"]) for r in matrix["records"]),
            [(2, "S1"), (2, "S2")],
        )

        # Late confirmation of the opening frame is allowed.
        late = self.proj.confirm_frame("show", "S2", 1)
        self.assertTrue(late["created"])

        # Unknown frame / screen / session rejected.
        with self.assertRaises(NotFoundError):
            self.proj.confirm_frame("show", "S1", 99)
        with self.assertRaises(NotFoundError):
            self.proj.confirm_frame("show", "S9", 1)
        with self.assertRaises(NotFoundError):
            self.proj.confirm_frame("ghost", "S1", 1)
        with self.assertRaises(ValidationError):
            self.proj.confirm_frame("show", "S1", 0)

    def test_confirmation_after_jump_same_ms_kept_separate(self) -> None:
        self.register(SHEET_A)
        self.register(SHEET_B)
        self.open_session()
        # Switch to B at 7000 via a crossing advance.
        self.control("show", "reserve", "r", 0,
                     switch_at_ms=7000, sheet_id="sheet-b")
        self.control("show", "advance", "cross", 1, delta_ms=10000)
        # The switch frame is seq 6 at_ms 7000.
        switch_seq = 6
        self.assertEqual(
            self.proj.get_frame("show", switch_seq)["at_ms"], 7000
        )
        # Jump back to 7000: a NEW frame at the same millisecond (seq 9 after
        # the two post-switch advance frames at 8000/9000).
        jump = self.control("show", "jump", "j", 2, to_ms=7000)
        jump_seq = jump["frames"][0]["frame_seq"]
        self.assertNotEqual(jump_seq, switch_seq)
        self.assertEqual(jump["frames"][0]["at_ms"], 7000)

        # Confirm the OLD switch frame only.
        self.proj.confirm_frame("show", "S1", switch_seq)
        matrix = self.proj.list_confirmations("show")
        by_seq = {f["frame_seq"]: f for f in matrix["frames"]}
        self.assertIsNotNone(by_seq[switch_seq]["confirmations"]["S1"])
        self.assertIsNone(by_seq[jump_seq]["confirmations"]["S1"])

        # Current picture is the jump frame and confirmation of the old frame
        # did not move it or attach to the new same-ms frame.
        current = self.proj.current_frame("show")
        self.assertEqual(current["frame"]["frame_seq"], jump_seq)

        # Confirming the new frame is a distinct record.
        self.proj.confirm_frame("show", "S1", jump_seq)
        matrix = self.proj.list_confirmations("show")
        by_seq = {f["frame_seq"]: f for f in matrix["frames"]}
        self.assertIsNotNone(by_seq[jump_seq]["confirmations"]["S1"])
        records = self.proj.list_confirmations("show")["records"]
        s1_records = [r for r in records if r["screen_id"] == "S1"]
        self.assertEqual(
            sorted(r["frame_seq"] for r in s1_records),
            sorted([switch_seq, jump_seq]),
        )

    def test_positions_can_repeat_and_order_follows_occurrence(self) -> None:
        self.register(BLANK_SHEET)
        self.proj.open_session({"session_id": "repeat", "sheet_id": "blank"})
        self.control("repeat", "jump", "j1", 0, to_ms=100)
        self.control("repeat", "jump", "j2", 1, to_ms=100)
        self.control("repeat", "jump", "j3", 2, to_ms=50)
        page = self.proj.list_frames("repeat", limit=10)
        self.assertEqual(
            [(f["frame_seq"], f["at_ms"], f["reason"]) for f in page["frames"]],
            [(1, 0, "open"), (2, 100, "jump"), (3, 100, "jump"), (4, 50, "jump")],
        )

    # ------------------------------------------------------------- persistence

    def test_restart_keeps_frames_cursors_and_confirmations(self) -> None:
        self.register(SHEET_A)
        self.open_session()
        self.control("show", "advance", "a1", 0, delta_ms=1000)
        self.control("show", "advance", "a2", 1, delta_ms=2000)
        self.proj.confirm_frame("show", "S1", 2)
        cursor = self.proj.list_frames("show", limit=1)["next_cursor"]

        # Simulate process restart: brand-new store objects on the same file.
        restarted_archive = ArchiveStore(self.db_path)
        restarted = ProjectionStore(self.db_path)
        session = restarted.get_session("show")
        self.assertEqual(session["clock_ms"], 3000)
        self.assertEqual(session["control_version"], 2)
        self.assertEqual(session["frame_count"], 3)

        page = restarted.list_frames("show", cursor=cursor, limit=50)
        self.assertEqual([f["frame_seq"] for f in page["frames"]], [2, 3])
        frame2 = restarted.get_frame("show", 2)
        self.assertEqual(
            frame2["picture"]["screens"]["S2"]["lines"][0]["text"], LINES[4]
        )
        # Existing confirmation visible; resend is a duplicate.
        matrix = restarted.list_confirmations("show")
        f2 = next(f for f in matrix["frames"] if f["frame_seq"] == 2)
        self.assertEqual(f2["confirmations"]["S1"]["confirmed_at"] is not None, True)
        dup = restarted.confirm_frame("show", "S1", 2)
        self.assertTrue(dup["duplicate"])
        # A late screen can still report an old frame after restart.
        late = restarted.confirm_frame("show", "S2", 1)
        self.assertTrue(late["created"])
        self.assertIsNotNone(restarted.current_frame("show")["frame"])

    def test_new_published_version_does_not_switch_pinned_sheet(self) -> None:
        self.register(SHEET_A)  # pins version 1
        self.open_session()
        self.control("show", "advance", "a1", 0, delta_ms=1000)

        # Publish version 2 by replacing line 1's text.
        staged = self.archive.stage_correction(
            "play",
            operation="replace",
            base_version=1,
            start_line=1,
            end_line=1,
            lines=["新版第一行 完全不同"],
        )
        published = self.archive.publish_correction(staged["correction_id"])
        self.assertEqual(published["version"], 2)
        self.assertEqual(self.archive.get_play("play")["current_version"], 2)

        # The session still reads the pinned version-1 picture and text.
        frame1 = self.proj.get_frame("show", 1)
        entry = frame1["picture"]["screens"]["S1"]["lines"][0]
        self.assertEqual(entry["version"], 1)
        self.assertEqual(entry["text"], LINES[0])
        self.assertNotEqual(entry["text"], "新版第一行 完全不同")
        self.assertEqual(self.proj.get_sheet("sheet-a")["version"], 1)
        session = self.proj.get_session("show")
        self.assertEqual(session["current_sheet_id"], "sheet-a")

        # A sheet explicitly registered against version 2 works and is usable.
        self.register({
            "sheet_id": "sheet-v2", "play_id": "play", "version": 2,
            "screens": ["S1"],
            "cues": [{"cue_id": "v2c", "screen": "S1", "start_ms": 0,
                      "end_ms": 100, "start_line": 1, "end_line": 1}],
        })
        opened = self.proj.open_session(
            {"session_id": "v2show", "sheet_id": "sheet-v2"}
        )
        self.assertEqual(
            opened["frame"]["picture"]["screens"]["S1"]["lines"][0]["text"],
            "新版第一行 完全不同",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
