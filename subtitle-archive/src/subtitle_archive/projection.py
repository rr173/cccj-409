"""Theater projection / show-control subsystem.

This module adds the "subtitle console" feature on top of the immutable
subtitle archive:

* A **cue sheet** (提示单) is registered once and then fixed.  It pins one
  published archive version of one play and the set of screen ids used by the
  show.  Every cue (提示) owns a unique id, one screen, a half-open millisecond
  interval ``[start_ms, end_ms)`` and a contiguous range of version line
  numbers.  Intervals on the same screen may touch but never overlap.
* Opening a **session** (放映场次) with a sheet starts the simulated clock at
  ``0`` and appends the opening frame.  The sheet (and therefore its archive
  version) is pinned for the whole session; later archive publications never
  switch it automatically.
* Console operations are ``advance`` / ``jump`` / ``reserve``.  Each carries the
  control version the console has seen and a per-session request id.  New
  successful operations increment ``control_version``; identical
  ``(session, request_id, canonical params)`` replays the stored first result;
  reused request ids with different parameters and stale control versions are
  rejected.  All state changes for one operation commit in a single SQLite
  transaction under a per-process serialization lock, so a failure leaves no
  partial frames and concurrent operations linearize in some serial order.
* Advancing appends one frame per unioned picture-change moment crossed
  (several screens changing at the same millisecond share one frame).  Opening,
  jumping and a fired sheet switch each append exactly one frame, even when
  every screen is blank.  Every frame is the complete picture of all screens at
  that moment and every subtitle entry carries cue id, archive version, line
  number and verbatim text.  Frame numbers are per-session monotonic; the same
  millisecond may therefore occur in several distinct frames (e.g. after a
  backward jump), and confirmations are keyed by frame number, never by time.
* Screens read the current frame plus an opaque resume cursor and page through
  later frames; cursors only name frames of the owning session.  Screens
  confirm a frame number for their own screen id; the natural key
  ``(session, frame_seq, screen_id)`` makes resends count once and allows late
  reports.  Frames, cursors and confirmations live in SQLite, so restart and
  later archive publications keep the original pictures readable.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .errors import ConflictError, NotFoundError, ValidationError
from .meter import Meter

# Client-supplied identifiers are URL-path friendly ASCII tokens, mirroring
# the play_id convention of the archive API.  Screen numbers are typically
# digits ("1", "2") or tokens like "S1"; JSON integers are accepted and
# normalized to strings.
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
MAX_FRAME_PAGE = 200
DEFAULT_FRAME_PAGE = 50

PROJECTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS cue_sheets (
    sheet_id TEXT PRIMARY KEY,
    play_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    title TEXT NOT NULL DEFAULT '',
    screen_ids_json TEXT NOT NULL,
    cue_count INTEGER NOT NULL DEFAULT 0 CHECK (cue_count >= 0),
    created_at TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS cues (
    sheet_id TEXT NOT NULL,
    cue_id TEXT NOT NULL,
    screen_id TEXT NOT NULL,
    start_ms INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms INTEGER NOT NULL CHECK (end_ms > start_ms),
    start_line INTEGER NOT NULL CHECK (start_line >= 1),
    end_line INTEGER NOT NULL CHECK (end_line >= start_line),
    position INTEGER NOT NULL CHECK (position >= 1),
    created_at TEXT NOT NULL,
    PRIMARY KEY (sheet_id, cue_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_cues_sheet_screen_time
    ON cues(sheet_id, screen_id, start_ms, end_ms);

CREATE TABLE IF NOT EXISTS show_sessions (
    session_id TEXT PRIMARY KEY,
    play_id TEXT NOT NULL,
    sheet_id TEXT NOT NULL,
    current_sheet_id TEXT NOT NULL,
    screen_ids_json TEXT NOT NULL,
    clock_ms INTEGER NOT NULL DEFAULT 0 CHECK (clock_ms >= 0),
    control_version INTEGER NOT NULL DEFAULT 0 CHECK (control_version >= 0),
    frame_count INTEGER NOT NULL DEFAULT 1 CHECK (frame_count >= 1),
    pending_sheet_id TEXT,
    pending_at_ms INTEGER CHECK (pending_at_ms IS NULL OR pending_at_ms >= 0),
    pending_request_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS control_requests (
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('advance', 'jump', 'reserve')),
    params_json TEXT NOT NULL,
    response_json TEXT NOT NULL,
    control_version_seen INTEGER NOT NULL CHECK (control_version_seen >= 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, request_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS frames (
    session_id TEXT NOT NULL,
    frame_seq INTEGER NOT NULL CHECK (frame_seq >= 1),
    at_ms INTEGER NOT NULL CHECK (at_ms >= 0),
    reason TEXT NOT NULL CHECK (reason IN ('open', 'advance', 'jump', 'switch')),
    sheet_id TEXT NOT NULL,
    request_id TEXT,
    picture_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, frame_seq)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_frames_session_seq
    ON frames(session_id, frame_seq);

CREATE TABLE IF NOT EXISTS confirmations (
    session_id TEXT NOT NULL,
    frame_seq INTEGER NOT NULL,
    screen_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, frame_seq, screen_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_confirmations_session_screen
    ON confirmations(session_id, screen_id);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_sheet_id() -> str:
    return "sheet_" + secrets.token_hex(8)


def new_session_id() -> str:
    return "sess_" + secrets.token_hex(8)


# ----------------------------------------------------------------- coercion


def pick(body: Dict[str, Any], *names: str) -> Any:
    """Return the first present, non-None value for any accepted alias."""
    for name in names:
        if name in body and body[name] is not None:
            return body[name]
    return None


def coerce_int(value: Any, name: str, *, minimum: Optional[int] = None) -> int:
    if isinstance(value, bool):
        raise ValidationError(f"{name} must be an integer")
    if isinstance(value, int):
        result = value
    elif isinstance(value, str) and value.strip() != "":
        try:
            result = int(value.strip())
        except ValueError as exc:
            raise ValidationError(f"{name} must be an integer") from exc
    else:
        raise ValidationError(f"{name} is required and must be an integer")
    if minimum is not None and result < minimum:
        raise ValidationError(f"{name} must be >= {minimum}")
    return result


def coerce_optional_int(value: Any, name: str, *, minimum: Optional[int] = None
                        ) -> Optional[int]:
    if value is None:
        return None
    return coerce_int(value, name, minimum=minimum)


def coerce_id(value: Any, name: str, pattern: Any = ID_RE) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not pattern.match(value):
        raise ValidationError(
            f"{name} must be 1-64 characters: letters, digits, '_', '.' or '-'"
        )
    return value


def coerce_screen_id(value: Any) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ValidationError(
            "screen id must be 1-64 characters: letters, digits, '_', '.' or '-'"
        )
    return value


def encode_position_cursor(session_id: str, frame_seq: int) -> str:
    payload = json.dumps(
        {"s": session_id, "f": frame_seq}, separators=(",", ":")
    )
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_position_cursor(cursor: str, expected_session: str) -> int:
    try:
        padded = cursor.encode("ascii")
        padded += b"=" * (-len(padded) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        session_id = str(data["s"])
        frame_seq = int(data["f"])
    except (Exception,):  # noqa: BLE001 - malformed cursor is a client error
        raise ValidationError("invalid resume cursor")
    if session_id != expected_session or frame_seq < 1:
        raise ValidationError(
            "resume cursor does not belong to this session's frames"
        )
    return frame_seq


# ------------------------------------------------------------------- store


class ProjectionStore:
    """Persistence and domain logic for cue sheets and show sessions."""

    def __init__(self, db_path: str | Path, meter: Optional[Meter] = None):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.meter = meter or Meter()
        # Serializes control operations within this process.  SQLite's
        # BEGIN IMMEDIATE plus busy_timeout provides the cross-process
        # equivalent and makes the version check + mutation atomic.
        self._control_lock = threading.RLock()
        self._initialize_schema()

    # ----------------------------------------------------------- connections

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _initialize_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(PROJECTION_SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def transaction(self, conn: sqlite3.Connection, immediate: bool = False):
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _one(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: Sequence[Any] = (),
        kind: str = "metadata",
    ) -> Optional[Dict[str, Any]]:
        row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        self.meter.read(kind, 1)
        return dict(row)

    def _all(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: Sequence[Any] = (),
        kind: str = "metadata",
    ) -> List[Dict[str, Any]]:
        rows = conn.execute(sql, params).fetchall()
        self.meter.read(kind, len(rows))
        return [dict(row) for row in rows]

    # ------------------------------------------------------------ cue sheets

    def register_sheet(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("JSON request body must be an object")

        play_id = pick(payload, "play_id", "play")
        if not isinstance(play_id, str) or not play_id:
            raise ValidationError("play_id is required")
        version = coerce_int(
            pick(payload, "version", "version_number", "archive_version"),
            "version",
            minimum=1,
        )

        raw_screens = pick(payload, "screens", "screen_ids", "screen_numbers")
        if not isinstance(raw_screens, list) or not raw_screens:
            raise ValidationError("screens must be a non-empty array of screen ids")
        screen_ids: List[str] = []
        for raw_screen in raw_screens:
            screen_id = coerce_screen_id(raw_screen)
            if screen_id in screen_ids:
                raise ValidationError(f"duplicate screen id {screen_id!r} in screen set")
            screen_ids.append(screen_id)

        raw_cues = pick(payload, "cues", "items", "cue_list")
        if raw_cues is None:
            raw_cues = []
        if not isinstance(raw_cues, list):
            raise ValidationError("cues must be an array")

        cues: List[Dict[str, Any]] = []
        seen_cue_ids: set[str] = set()
        intervals_by_screen: Dict[str, List[Tuple[int, int, str]]] = {
            screen_id: [] for screen_id in screen_ids
        }
        for index, raw_cue in enumerate(raw_cues, start=1):
            if not isinstance(raw_cue, dict):
                raise ValidationError(f"cue #{index} must be an object")
            cue_id = coerce_id(
                pick(raw_cue, "cue_id", "id", "cue"), "cue_id", ID_RE
            )
            if cue_id in seen_cue_ids:
                raise ConflictError(f"cue_id {cue_id!r} is duplicated in this sheet")
            seen_cue_ids.add(cue_id)

            screen_id = coerce_screen_id(
                pick(raw_cue, "screen", "screen_id", "screen_no")
            )
            if screen_id not in intervals_by_screen:
                raise ValidationError(
                    f"cue {cue_id!r} references screen {screen_id!r} "
                    "which is not in the sheet's screen set"
                )

            start_ms = coerce_int(
                pick(raw_cue, "start_ms", "start", "begin_ms", "begin"),
                f"cue {cue_id!r} start_ms",
                minimum=0,
            )
            end_ms = coerce_int(
                pick(raw_cue, "end_ms", "end", "finish_ms", "finish"),
                f"cue {cue_id!r} end_ms",
                minimum=0,
            )
            if end_ms <= start_ms:
                raise ValidationError(
                    f"cue {cue_id!r} interval must satisfy start_ms < end_ms "
                    "(half-open [start_ms, end_ms))"
                )

            start_line = coerce_int(
                pick(raw_cue, "start_line", "line_start", "from_line", "first_line"),
                f"cue {cue_id!r} start_line",
                minimum=1,
            )
            end_line = coerce_int(
                pick(raw_cue, "end_line", "line_end", "to_line", "last_line"),
                f"cue {cue_id!r} end_line",
                minimum=1,
            )
            if end_line < start_line:
                raise ValidationError(
                    f"cue {cue_id!r} line range must satisfy start_line <= end_line"
                )

            cues.append(
                {
                    "cue_id": cue_id,
                    "screen_id": screen_id,
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "start_line": start_line,
                    "end_line": end_line,
                    "position": index,
                }
            )
            intervals_by_screen[screen_id].append(
                (start_ms, end_ms, cue_id)
            )

        # Same-screen intervals may touch (prev.end == next.start) but must
        # not overlap.  Sort by start and compare with the latest end.
        for screen_id, intervals in intervals_by_screen.items():
            intervals.sort(key=lambda item: (item[0], item[1]))
            for prev, cur in zip(intervals, intervals[1:]):
                if cur[0] < prev[1]:
                    raise ValidationError(
                        f"intervals on screen {screen_id!r} overlap: "
                        f"cue {prev[2]!r} ends at {prev[1]} and cue "
                        f"{cur[2]!r} starts at {cur[0]}"
                    )

        sheet_id = pick(payload, "sheet_id", "id")
        if sheet_id is None or sheet_id == "":
            sheet_id = new_sheet_id()
        else:
            sheet_id = coerce_id(sheet_id, "sheet_id", ID_RE)
        title = str(payload.get("title") or "").strip()[:200]

        conn = self.connect()
        try:
            with self.transaction(conn, immediate=True):
                play = self._one(
                    conn, "SELECT play_id FROM plays WHERE play_id=?", (play_id,)
                )
                if play is None:
                    raise NotFoundError(f"play {play_id!r} not found in archive")
                version_row = self._one(
                    conn,
                    "SELECT version, line_count FROM versions "
                    "WHERE play_id=? AND version=?",
                    (play_id, version),
                )
                if version_row is None:
                    raise NotFoundError(
                        f"version {version} of play {play_id!r} is not published"
                    )
                line_count = int(version_row["line_count"])
                for cue in cues:
                    if cue["end_line"] > line_count:
                        raise ValidationError(
                            f"cue {cue['cue_id']!r} line range ends at "
                            f"{cue['end_line']} but version {version} has only "
                            f"{line_count} lines"
                        )

                existing = self._one(
                    conn, "SELECT sheet_id FROM cue_sheets WHERE sheet_id=?",
                    (sheet_id,),
                )
                if existing is not None:
                    raise ConflictError(f"cue sheet {sheet_id!r} already registered")

                now = utc_now()
                conn.execute(
                    "INSERT INTO cue_sheets(sheet_id,play_id,version,title,"
                    "screen_ids_json,cue_count,created_at) VALUES (?,?,?,?,?,?,?)",
                    (
                        sheet_id,
                        play_id,
                        version,
                        title,
                        json.dumps(screen_ids, ensure_ascii=False),
                        len(cues),
                        now,
                    ),
                )
                self.meter.write("metadata", 1)
                for cue in cues:
                    conn.execute(
                        "INSERT INTO cues(sheet_id,cue_id,screen_id,start_ms,"
                        "end_ms,start_line,end_line,position,created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            sheet_id,
                            cue["cue_id"],
                            cue["screen_id"],
                            cue["start_ms"],
                            cue["end_ms"],
                            cue["start_line"],
                            cue["end_line"],
                            cue["position"],
                            now,
                        ),
                    )
                    self.meter.write("metadata", 1)
        finally:
            conn.close()

        return self.get_sheet(sheet_id)

    def _load_sheet(self, conn: sqlite3.Connection, sheet_id: str) -> Dict[str, Any]:
        row = self._one(
            conn, "SELECT * FROM cue_sheets WHERE sheet_id=?", (sheet_id,)
        )
        if row is None:
            raise NotFoundError(f"cue sheet {sheet_id!r} not found")
        cue_rows = self._all(
            conn,
            "SELECT cue_id,screen_id,start_ms,end_ms,start_line,end_line,position "
            "FROM cues WHERE sheet_id=? ORDER BY position",
            (sheet_id,),
        )
        return {
            "sheet_id": row["sheet_id"],
            "play_id": row["play_id"],
            "version": int(row["version"]),
            "title": row["title"],
            "screen_ids": json.loads(row["screen_ids_json"]),
            "cue_count": int(row["cue_count"]),
            "created_at": row["created_at"],
            "cues": cue_rows,
        }

    def get_sheet(self, sheet_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            return self._load_sheet(conn, sheet_id)
        finally:
            conn.close()

    def list_sheets(self) -> List[Dict[str, Any]]:
        conn = self.connect()
        try:
            rows = self._all(
                conn,
                "SELECT sheet_id,play_id,version,title,screen_ids_json,"
                "cue_count,created_at FROM cue_sheets ORDER BY created_at, sheet_id",
            )
            for row in rows:
                row["screens"] = json.loads(row.pop("screen_ids_json"))
                row["screen_ids"] = row["screens"]
            return rows
        finally:
            conn.close()

    # --------------------------------------------------------------- sessions

    def _get_session_row(
        self, conn: sqlite3.Connection, session_id: str
    ) -> Optional[Dict[str, Any]]:
        return self._one(
            conn, "SELECT * FROM show_sessions WHERE session_id=?", (session_id,)
        )

    @staticmethod
    def session_dict(row: Dict[str, Any]) -> Dict[str, Any]:
        pending = None
        if row["pending_sheet_id"] is not None:
            pending = {
                "sheet_id": row["pending_sheet_id"],
                "switch_at_ms": int(row["pending_at_ms"]),
                "request_id": row["pending_request_id"],
            }
        return {
            "session_id": row["session_id"],
            "play_id": row["play_id"],
            "sheet_id": row["sheet_id"],
            "current_sheet_id": row["current_sheet_id"],
            "screen_ids": json.loads(row["screen_ids_json"]),
            "clock_ms": int(row["clock_ms"]),
            "control_version": int(row["control_version"]),
            "frame_count": int(row["frame_count"]),
            "pending_switch": pending,
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_session(self, session_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            row = self._get_session_row(conn, session_id)
            if row is None:
                raise NotFoundError(f"session {session_id!r} not found")
            return self.session_dict(row)
        finally:
            conn.close()

    def list_sessions(self) -> List[Dict[str, Any]]:
        conn = self.connect()
        try:
            rows = self._all(
                conn, "SELECT * FROM show_sessions ORDER BY created_at, session_id"
            )
            return [self.session_dict(row) for row in rows]
        finally:
            conn.close()

    def open_session(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Open (or idempotently re-open) a projection session for a sheet.

        The whole check/create is one immediate transaction.  The helper
        :meth:`open_session_in_transaction` is shared with the tour scheduler so
        that a pickup can create its projection session, opening frame and
        device handoff in the *same* SQLite transaction.
        """
        if not isinstance(payload, dict):
            raise ValidationError("JSON request body must be an object")
        sheet_id = pick(payload, "sheet_id", "cue_sheet_id", "sheet")
        if not sheet_id:
            raise ValidationError("sheet_id is required")
        sheet_id = coerce_id(sheet_id, "sheet_id", ID_RE)

        session_id = pick(payload, "session_id", "session_id_raw", "id")
        if session_id is None or session_id == "":
            session_id = new_session_id()
        else:
            session_id = coerce_id(session_id, "session_id", ID_RE)
        title = str(payload.get("title") or "").strip()[:200]
        open_request_id = pick(payload, "request_id", "idempotency_key")
        if open_request_id is not None:
            open_request_id = coerce_id(
                open_request_id, "request_id", REQUEST_ID_RE
            )

        with self._control_lock:
            conn = self.connect()
            try:
                with self.transaction(conn, immediate=True):
                    sheet = self._load_sheet(conn, sheet_id)
                    return self.open_session_in_transaction(
                        conn,
                        sheet,
                        session_id=session_id,
                        title=title,
                        open_request_id=open_request_id,
                    )
            finally:
                conn.close()

    def open_session_in_transaction(
        self,
        conn: sqlite3.Connection,
        sheet: Dict[str, Any],
        *,
        session_id: str,
        title: str = "",
        open_request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create/reuse a session inside an already-open transaction.

        The caller owns the transaction (and the process-wide control lock).
        Re-opening an existing session with the same sheet is idempotent and
        returns its opening frame; a different sheet is a conflict.
        """
        existing = self._get_session_row(conn, session_id)
        if existing is not None:
            if existing["sheet_id"] != sheet["sheet_id"]:
                raise ConflictError(
                    f"session {session_id!r} already uses sheet "
                    f"{existing['sheet_id']!r}; cannot reopen with "
                    f"{sheet['sheet_id']!r}"
                )
            frame_row = self._one(
                conn,
                "SELECT * FROM frames WHERE session_id=? AND frame_seq=1",
                (session_id,),
            )
            assert frame_row is not None  # invariant: opening frame exists
            frame = self._frame_dict(conn, frame_row, [])
            return {
                "session": self.session_dict(existing),
                "frame": frame,
                "created": False,
            }

        now = utc_now()
        picture = self._render_picture(conn, sheet, sheet["screen_ids"], 0)
        conn.execute(
            "INSERT INTO show_sessions(session_id,play_id,sheet_id,"
            "current_sheet_id,screen_ids_json,clock_ms,"
            "control_version,frame_count,pending_sheet_id,"
            "pending_at_ms,pending_request_id,title,created_at,"
            "updated_at) VALUES (?,?,?,?,?,0,0,1,NULL,NULL,NULL,?,?,?)",
            (
                session_id,
                sheet["play_id"],
                sheet["sheet_id"],
                sheet["sheet_id"],
                json.dumps(sheet["screen_ids"], ensure_ascii=False),
                title,
                now,
                now,
            ),
        )
        self.meter.write("metadata", 1)
        conn.execute(
            "INSERT INTO frames(session_id,frame_seq,at_ms,reason,"
            "sheet_id,request_id,picture_json,created_at) "
            "VALUES (?,1,0,'open',?,?,?,?)",
            (
                session_id,
                sheet["sheet_id"],
                open_request_id,
                json.dumps(picture, ensure_ascii=False),
                now,
            ),
        )
        self.meter.write("metadata", 1)

        sess_row = self._get_session_row(conn, session_id)
        frame_row = self._one(
            conn,
            "SELECT * FROM frames WHERE session_id=? AND frame_seq=1",
            (session_id,),
        )
        assert sess_row is not None and frame_row is not None
        frame = self._frame_dict(conn, frame_row, [])
        return {
            "session": self.session_dict(sess_row),
            "frame": frame,
            "created": True,
        }

    # ------------------------------------------------------------- rendering

    def _read_version_lines(
        self,
        conn: sqlite3.Connection,
        play_id: str,
        version: int,
        start_line: int,
        end_line: int,
    ) -> List[Dict[str, Any]]:
        """Resolve a contiguous version line range to verbatim archive lines."""
        chunks = self._all(
            conn,
            "SELECT version_start,version_end,block_id,block_start,block_end "
            "FROM layout_chunks WHERE play_id=? AND version=? "
            "AND version_end >= ? AND version_start <= ? ORDER BY position",
            (play_id, version, start_line, end_line),
            kind="metadata",
        )
        lines: List[Dict[str, Any]] = []
        for chunk in chunks:
            overlap_vs = max(start_line, int(chunk["version_start"]))
            overlap_ve = min(end_line, int(chunk["version_end"]))
            if overlap_vs > overlap_ve:
                continue
            local_lo = int(chunk["block_start"]) + (
                overlap_vs - int(chunk["version_start"])
            )
            local_hi = int(chunk["block_start"]) + (
                overlap_ve - int(chunk["version_start"])
            )
            rows = self._all(
                conn,
                "SELECT local_line,uid,text FROM lines WHERE block_id=? "
                "AND local_line BETWEEN ? AND ? ORDER BY local_line",
                (chunk["block_id"], local_lo, local_hi),
                kind="body",
            )
            for row in rows:
                version_line = int(chunk["version_start"]) + (
                    int(row["local_line"]) - int(chunk["block_start"])
                )
                lines.append(
                    {
                        "line": version_line,
                        "text": row["text"],
                        "line_uid": row["uid"],
                    }
                )
        lines.sort(key=lambda item: item["line"])
        return lines

    def _render_picture(
        self,
        conn: sqlite3.Connection,
        sheet: Dict[str, Any],
        screen_ids: Sequence[str],
        at_ms: int,
    ) -> Dict[str, Any]:
        """Render the complete all-screen picture at ``at_ms`` for a sheet."""
        cues_by_screen: Dict[str, List[Dict[str, Any]]] = {
            screen_id: [] for screen_id in screen_ids
        }
        for cue in sheet["cues"]:
            cues_by_screen.setdefault(cue["screen_id"], []).append(cue)
        for cues in cues_by_screen.values():
            cues.sort(key=lambda cue: (cue["start_ms"], cue["end_ms"]))

        screens_picture: Dict[str, Any] = {}
        for screen_id in screen_ids:
            active: Optional[Dict[str, Any]] = None
            for cue in cues_by_screen.get(screen_id, []):
                if int(cue["start_ms"]) <= at_ms < int(cue["end_ms"]):
                    active = cue
                    break
            if active is None:
                screens_picture[screen_id] = {
                    "screen_id": screen_id,
                    "active": False,
                    "cue_id": None,
                    "sheet_id": sheet["sheet_id"],
                    "version": sheet["version"],
                    "interval": None,
                    "lines": [],
                }
                continue

            resolved = self._read_version_lines(
                conn,
                sheet["play_id"],
                sheet["version"],
                int(active["start_line"]),
                int(active["end_line"]),
            )
            entries = [
                {
                    "cue_id": active["cue_id"],
                    "sheet_id": sheet["sheet_id"],
                    "version": sheet["version"],
                    "line": line["line"],
                    "text": line["text"],
                    "line_uid": line["line_uid"],
                }
                for line in resolved
            ]
            screens_picture[screen_id] = {
                "screen_id": screen_id,
                "active": True,
                "cue_id": active["cue_id"],
                "sheet_id": sheet["sheet_id"],
                "version": sheet["version"],
                "interval": {
                    "start_ms": int(active["start_ms"]),
                    "end_ms": int(active["end_ms"]),
                },
                "lines": entries,
            }

        return {
            "at_ms": at_ms,
            "sheet_id": sheet["sheet_id"],
            "screens": screens_picture,
        }

    def _boundary_moments(
        self, conn: sqlite3.Connection, sheet_id: str
    ) -> List[int]:
        rows = self._all(
            conn,
            "SELECT start_ms AS moment FROM cues WHERE sheet_id=? "
            "UNION SELECT end_ms FROM cues WHERE sheet_id=?",
            (sheet_id, sheet_id),
            kind="metadata",
        )
        return sorted({int(row["moment"]) for row in rows})

    # ------------------------------------------------------------- frames I/O

    def _confirmation_map(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        screen_ids: Sequence[str],
        frame_seqs: Sequence[int],
    ) -> Dict[int, Dict[str, Optional[Dict[str, Any]]]]:
        result: Dict[int, Dict[str, Optional[Dict[str, Any]]]] = {
            seq: {screen_id: None for screen_id in screen_ids}
            for seq in frame_seqs
        }
        if not frame_seqs:
            return result
        placeholders = ",".join("?" for _ in frame_seqs)
        rows = self._all(
            conn,
            f"SELECT frame_seq,screen_id,created_at FROM confirmations "
            f"WHERE session_id=? AND frame_seq IN ({placeholders})",
            (session_id, *frame_seqs),
            kind="metadata",
        )
        for row in rows:
            seq = int(row["frame_seq"])
            if seq in result:
                result[seq][row["screen_id"]] = {
                    "confirmed": True,
                    "confirmed_at": row["created_at"],
                }
        return result

    def _frame_dict(
        self,
        conn: sqlite3.Connection,
        row: Dict[str, Any],
        screen_ids: Sequence[str],
    ) -> Dict[str, Any]:
        seq = int(row["frame_seq"])
        confirm_map = self._confirmation_map(conn, row["session_id"], screen_ids, [seq])
        return {
            "frame_seq": seq,
            "frame_id": f"{row['session_id']}:{seq}",
            "at_ms": int(row["at_ms"]),
            "reason": row["reason"],
            "sheet_id": row["sheet_id"],
            "request_id": row["request_id"],
            "created_at": row["created_at"],
            "picture": json.loads(row["picture_json"]),
            "confirmations": confirm_map.get(seq, {}),
        }

    def list_frames(
        self,
        session_id: str,
        cursor: Optional[str] = None,
        after_frame: Optional[int] = None,
        limit: int = DEFAULT_FRAME_PAGE,
    ) -> Dict[str, Any]:
        if not isinstance(limit, int) or not 1 <= limit <= MAX_FRAME_PAGE:
            raise ValidationError(f"limit must be between 1 and {MAX_FRAME_PAGE}")
        conn = self.connect()
        try:
            sess = self._get_session_row(conn, session_id)
            if sess is None:
                raise NotFoundError(f"session {session_id!r} not found")
            screen_ids = json.loads(sess["screen_ids_json"])
            frame_count = int(sess["frame_count"])

            if cursor is not None:
                after_seq = decode_position_cursor(cursor, session_id)
                if after_seq > frame_count:
                    raise ValidationError("resume cursor is beyond the current frame")
            elif after_frame is not None:
                after_seq = coerce_int(after_frame, "after_frame", minimum=0)
                if after_seq > frame_count:
                    raise ValidationError(
                        f"after_frame {after_seq} is not a valid position "
                        f"(session has {frame_count} frames)"
                    )
            else:
                after_seq = 0

            rows = self._all(
                conn,
                "SELECT * FROM frames WHERE session_id=? AND frame_seq > ? "
                "ORDER BY frame_seq LIMIT ?",
                (session_id, after_seq, limit + 1),
            )
            has_more = len(rows) > limit
            page_rows = rows[:limit]
            seqs = [int(row["frame_seq"]) for row in page_rows]
            confirm_maps = self._confirmation_map(
                conn, session_id, screen_ids, seqs
            )
            frames: List[Dict[str, Any]] = []
            for row in page_rows:
                frame = self._frame_dict(conn, row, screen_ids)
                frame["confirmations"] = confirm_maps.get(int(row["frame_seq"]), {})
                frames.append(frame)

            last_seq = seqs[-1] if seqs else after_seq
            next_cursor = (
                encode_position_cursor(session_id, seqs[-1])
                if has_more and seqs
                else None
            )
            return {
                "session_id": session_id,
                "screen_ids": screen_ids,
                "frames": frames,
                "returned": len(frames),
                "after_frame": after_seq,
                "has_more": has_more,
                "next_cursor": next_cursor,
                "next_after_frame": seqs[-1] if has_more and seqs else None,
            }
        finally:
            conn.close()

    def get_frame(self, session_id: str, frame_seq: Any) -> Dict[str, Any]:
        seq = coerce_int(frame_seq, "frame_seq", minimum=1)
        conn = self.connect()
        try:
            sess = self._get_session_row(conn, session_id)
            if sess is None:
                raise NotFoundError(f"session {session_id!r} not found")
            row = self._one(
                conn,
                "SELECT * FROM frames WHERE session_id=? AND frame_seq=?",
                (session_id, seq),
            )
            if row is None:
                raise NotFoundError(
                    f"frame {seq} of session {session_id!r} not found"
                )
            return self._frame_dict(
                conn, row, json.loads(sess["screen_ids_json"])
            )
        finally:
            conn.close()

    def current_frame(self, session_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            sess = self._get_session_row(conn, session_id)
            if sess is None:
                raise NotFoundError(f"session {session_id!r} not found")
            screen_ids = json.loads(sess["screen_ids_json"])
            row = self._one(
                conn,
                "SELECT * FROM frames WHERE session_id=? ORDER BY frame_seq DESC "
                "LIMIT 1",
                (session_id,),
            )
            if row is None:  # pragma: no cover - invariant: open frame exists
                raise NotFoundError("session has no frames")
            frame = self._frame_dict(conn, row, screen_ids)
            return {
                "session_id": session_id,
                "session": self.session_dict(sess),
                "frame": frame,
                "resume_cursor": encode_position_cursor(
                    session_id, int(row["frame_seq"])
                ),
            }
        finally:
            conn.close()

    def screen_current(self, session_id: str, screen_id_raw: Any) -> Dict[str, Any]:
        screen_id = coerce_screen_id(screen_id_raw)
        current = self.current_frame(session_id)
        screen_ids = current["session"]["screen_ids"]
        if screen_id not in screen_ids:
            raise NotFoundError(
                f"screen {screen_id!r} is not part of session {session_id!r}"
            )
        frame = current["frame"]
        screen_picture = frame["picture"]["screens"].get(screen_id)
        return {
            "session_id": session_id,
            "screen_id": screen_id,
            "frame": frame,
            "screen_picture": screen_picture,
            "resume_cursor": current["resume_cursor"],
        }

    def screen_frames(
        self,
        session_id: str,
        screen_id_raw: Any,
        cursor: Optional[str] = None,
        after_frame: Optional[int] = None,
        limit: int = DEFAULT_FRAME_PAGE,
    ) -> Dict[str, Any]:
        screen_id = coerce_screen_id(screen_id_raw)
        session = self.get_session(session_id)
        if screen_id not in session["screen_ids"]:
            raise NotFoundError(
                f"screen {screen_id!r} is not part of session {session_id!r}"
            )
        page = self.list_frames(
            session_id, cursor=cursor, after_frame=after_frame, limit=limit
        )
        page["screen_id"] = screen_id
        return page

    # ----------------------------------------------------------- confirmations

    def confirm_frame(
        self,
        session_id: str,
        screen_id_raw: Any,
        frame_seq_raw: Any,
    ) -> Dict[str, Any]:
        screen_id = coerce_screen_id(screen_id_raw)
        frame_seq = coerce_int(frame_seq_raw, "frame_seq", minimum=1)
        conn = self.connect()
        try:
            sess = self._get_session_row(conn, session_id)
            if sess is None:
                raise NotFoundError(f"session {session_id!r} not found")
            if screen_id not in json.loads(sess["screen_ids_json"]):
                raise NotFoundError(
                    f"screen {screen_id!r} is not part of session {session_id!r}"
                )
            frame = self._one(
                conn,
                "SELECT frame_seq FROM frames WHERE session_id=? AND frame_seq=?",
                (session_id, frame_seq),
            )
            if frame is None:
                raise NotFoundError(
                    f"frame {frame_seq} of session {session_id!r} not found; "
                    "confirmations only accept this session's frame numbers"
                )

            now = utc_now()
            created = False
            try:
                conn.execute(
                    "INSERT INTO confirmations(session_id,frame_seq,screen_id,"
                    "created_at) VALUES (?,?,?,?)",
                    (session_id, frame_seq, screen_id, now),
                )
                self.meter.write("metadata", 1)
                created = True
            except sqlite3.IntegrityError:
                existing = self._one(
                    conn,
                    "SELECT created_at FROM confirmations WHERE session_id=? "
                    "AND frame_seq=? AND screen_id=?",
                    (session_id, frame_seq, screen_id),
                )
                assert existing is not None
                now = existing["created_at"]
            return {
                "session_id": session_id,
                "frame_seq": frame_seq,
                "screen_id": screen_id,
                "confirmed": True,
                "confirmed_at": now,
                "created": created,
                "duplicate": not created,
            }
        finally:
            conn.close()

    def list_confirmations(self, session_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            sess = self._get_session_row(conn, session_id)
            if sess is None:
                raise NotFoundError(f"session {session_id!r} not found")
            screen_ids = json.loads(sess["screen_ids_json"])
            frame_rows = self._all(
                conn,
                "SELECT frame_seq,at_ms,reason,sheet_id FROM frames "
                "WHERE session_id=? ORDER BY frame_seq",
                (session_id,),
            )
            seqs = [int(row["frame_seq"]) for row in frame_rows]
            maps = self._confirmation_map(conn, session_id, screen_ids, seqs)
            frames = []
            for row in frame_rows:
                seq = int(row["frame_seq"])
                frames.append(
                    {
                        "frame_seq": seq,
                        "at_ms": int(row["at_ms"]),
                        "reason": row["reason"],
                        "sheet_id": row["sheet_id"],
                        "confirmations": maps.get(seq, {}),
                    }
                )
            records = self._all(
                conn,
                "SELECT frame_seq,screen_id,created_at FROM confirmations "
                "WHERE session_id=? ORDER BY frame_seq,screen_id",
                (session_id,),
            )
            return {
                "session_id": session_id,
                "screen_ids": screen_ids,
                "frames": frames,
                "records": records,
            }
        finally:
            conn.close()

    # --------------------------------------------------------- control ops

    def list_requests(self, session_id: str) -> List[Dict[str, Any]]:
        conn = self.connect()
        try:
            sess = self._get_session_row(conn, session_id)
            if sess is None:
                raise NotFoundError(f"session {session_id!r} not found")
            rows = self._all(
                conn,
                "SELECT request_id,kind,params_json,response_json,"
                "control_version_seen,created_at FROM control_requests "
                "WHERE session_id=? ORDER BY control_version_seen, created_at",
                (session_id,),
            )
            for row in rows:
                row["params"] = json.loads(row.pop("params_json"))
                row["response"] = json.loads(row.pop("response_json"))
            return rows
        finally:
            conn.close()

    def _normalize_control(
        self, kind: str, body: Dict[str, Any]
    ) -> Tuple[str, int, Dict[str, Any]]:
        request_id = pick(body, "request_id", "request_no", "request_seq",
                          "request_number", "idempotency_key")
        if request_id is None or request_id == "":
            raise ValidationError("request_id is required for control operations")
        request_id = coerce_id(request_id, "request_id", REQUEST_ID_RE)

        control_version = coerce_int(
            pick(
                body,
                "control_version",
                "control_revision",
                "base_control_version",
                "control_seq",
            ),
            "control_version",
            minimum=0,
        )

        params: Dict[str, Any] = {}
        if kind == "advance":
            delta = coerce_optional_int(
                pick(body, "delta_ms", "delta", "advance_ms", "by_ms", "step_ms"),
                "delta_ms",
                minimum=0,
            )
            target = coerce_optional_int(
                pick(body, "to_ms", "target_ms", "position_ms", "at_ms",
                     "clock_ms", "target"),
                "to_ms",
                minimum=0,
            )
            if delta is None and target is None:
                raise ValidationError(
                    "advance requires delta_ms (or absolute to_ms)"
                )
            if delta is not None and target is not None:
                # Consistency is checked against the current clock inside the
                # transaction; store both for canonical comparison.
                params["delta_ms"] = delta
                params["to_ms"] = target
            elif delta is not None:
                params["delta_ms"] = delta
            else:
                params["to_ms"] = target
        elif kind == "jump":
            target = coerce_int(
                pick(body, "to_ms", "target_ms", "position_ms", "at_ms",
                     "clock_ms", "ms", "target"),
                "to_ms",
                minimum=0,
            )
            params["to_ms"] = target
        elif kind == "reserve":
            switch_at = coerce_int(
                pick(body, "switch_at_ms", "at_ms", "switch_time_ms", "when_ms",
                     "time_ms", "switch_at"),
                "switch_at_ms",
                minimum=0,
            )
            target_sheet = coerce_id(
                pick(body, "sheet_id", "target_sheet_id", "to_sheet_id",
                     "target_sheet", "target", "sheet"),
                "sheet_id",
                ID_RE,
            )
            params["switch_at_ms"] = switch_at
            params["sheet_id"] = target_sheet
        else:  # pragma: no cover - routing guarantees the kind
            raise ValidationError(f"unknown control operation {kind!r}")

        canonical = json.dumps(
            {"kind": kind, "request_id": request_id,
             "control_version": control_version, **params},
            sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        )
        return request_id, control_version, {
            "canonical": canonical,
            "params": params,
        }

    def apply_control(
        self, session_id: str, kind: str, body: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool]:
        """Apply one serialized console operation.

        Returns ``(response_payload, replayed)``.  The whole check/plan/commit
        happens in one immediate transaction under the process-wide control
        lock; any error rolls back all frame/session/request changes.
        """
        if not isinstance(body, dict):
            raise ValidationError("JSON request body must be an object")
        if kind not in ("advance", "jump", "reserve"):
            raise ValidationError(f"unknown control operation {kind!r}")
        request_id, seen_version, normalized = self._normalize_control(kind, body)
        canonical = normalized["canonical"]
        params = normalized["params"]

        with self._control_lock:
            conn = self.connect()
            try:
                with self.transaction(conn, immediate=True):
                    sess = self._get_session_row(conn, session_id)
                    if sess is None:
                        raise NotFoundError(f"session {session_id!r} not found")

                    prior = self._one(
                        conn,
                        "SELECT params_json,response_json FROM control_requests "
                        "WHERE session_id=? AND request_id=?",
                        (session_id, request_id),
                    )
                    if prior is not None:
                        if prior["params_json"] == canonical:
                            # Exact replay of the first successful result,
                            # regardless of the control version now current.
                            return json.loads(prior["response_json"]), True
                        raise ConflictError(
                            f"request_id {request_id!r} was already used with "
                            "different parameters; each request number may only "
                            "be reused for an identical resend"
                        )

                    current_version = int(sess["control_version"])
                    if seen_version != current_version:
                        raise ConflictError(
                            f"stale control version: request carries "
                            f"control_version={seen_version}, session is at "
                            f"control_version={current_version}; re-fetch the "
                            "session and retry with the current version"
                        )

                    current_sheet = self._load_sheet(
                        conn, sess["current_sheet_id"]
                    )
                    screen_ids = json.loads(sess["screen_ids_json"])
                    clock = int(sess["clock_ms"])
                    next_version = current_version + 1
                    now = utc_now()

                    new_clock = clock
                    new_current_sheet_id = sess["current_sheet_id"]
                    new_pending_sheet = sess["pending_sheet_id"]
                    new_pending_at = (
                        int(sess["pending_at_ms"])
                        if sess["pending_at_ms"] is not None
                        else None
                    )
                    new_pending_request = sess["pending_request_id"]
                    events: List[Tuple[int, str, str]] = []

                    if kind == "advance":
                        if "to_ms" in params:
                            target = int(params["to_ms"])
                            if "delta_ms" in params:
                                target_from_delta = clock + int(params["delta_ms"])
                                if target_from_delta != target:
                                    raise ValidationError(
                                        "delta_ms and to_ms disagree for the "
                                        "current clock position"
                                    )
                        else:
                            target = clock + int(params["delta_ms"])
                        if target < clock:
                            raise ValidationError(
                                "advance cannot move the clock backwards; "
                                "use the jump operation to reposition"
                            )
                        new_clock = target

                        pending_t = (
                            int(sess["pending_at_ms"])
                            if sess["pending_sheet_id"] is not None
                            else None
                        )
                        pending_sheet_id = sess["pending_sheet_id"]
                        crosses_switch = (
                            pending_t is not None
                            and pending_sheet_id is not None
                            and clock < pending_t <= target
                        )
                        if crosses_switch:
                            assert pending_t is not None and pending_sheet_id
                            # Changes strictly before the switch point use the
                            # old sheet.  Boundaries exactly at T are rendered
                            # by the switch frame under the new sheet.
                            for moment in self._boundary_moments(
                                conn, current_sheet["sheet_id"]
                            ):
                                if clock < moment < pending_t:
                                    events.append(
                                        (moment, "advance", current_sheet["sheet_id"])
                                    )
                            events.append(
                                (pending_t, "switch", pending_sheet_id)
                            )
                            target_sheet = self._load_sheet(conn, pending_sheet_id)
                            for moment in self._boundary_moments(
                                conn, pending_sheet_id
                            ):
                                if pending_t < moment <= target:
                                    events.append(
                                        (moment, "advance", pending_sheet_id)
                                    )
                            new_current_sheet_id = pending_sheet_id
                            new_pending_sheet = None
                            new_pending_at = None
                            new_pending_request = None
                        else:
                            for moment in self._boundary_moments(
                                conn, current_sheet["sheet_id"]
                            ):
                                if clock < moment <= target:
                                    events.append(
                                        (moment, "advance", current_sheet["sheet_id"])
                                    )

                    elif kind == "jump":
                        new_clock = int(params["to_ms"])
                        # A jump cancels every unexecuted reservation and
                        # re-positions under the currently active sheet.
                        new_pending_sheet = None
                        new_pending_at = None
                        new_pending_request = None
                        events.append(
                            (new_clock, "jump", current_sheet["sheet_id"])
                        )

                    else:  # reserve
                        switch_at = int(params["switch_at_ms"])
                        target_sheet_id = params["sheet_id"]
                        if switch_at <= clock:
                            raise ValidationError(
                                "reserved switch time must be strictly later "
                                f"than the current clock position {clock} ms"
                            )
                        target_sheet = self._load_sheet(conn, target_sheet_id)
                        if target_sheet["play_id"] != sess["play_id"]:
                            raise ValidationError(
                                "reserved sheet must belong to the same play "
                                "as the session"
                            )
                        if set(target_sheet["screen_ids"]) != set(screen_ids):
                            raise ValidationError(
                                "reserved sheet must use exactly the same "
                                "screen set as the session"
                            )
                        # A later reservation replaces the previous one.
                        new_pending_sheet = target_sheet_id
                        new_pending_at = switch_at
                        new_pending_request = request_id

                    # Materialize frames for this operation atomically.
                    next_seq = int(sess["frame_count"]) + 1
                    frame_payloads: List[Dict[str, Any]] = []
                    for at_ms, reason, sheet_id in events:
                        sheet = (
                            current_sheet
                            if sheet_id == current_sheet["sheet_id"]
                            else self._load_sheet(conn, sheet_id)
                        )
                        picture = self._render_picture(
                            conn, sheet, screen_ids, at_ms
                        )
                        conn.execute(
                            "INSERT INTO frames(session_id,frame_seq,at_ms,"
                            "reason,sheet_id,request_id,picture_json,"
                            "created_at) VALUES (?,?,?,?,?,?,?,?)",
                            (
                                session_id,
                                next_seq,
                                at_ms,
                                reason,
                                sheet_id,
                                request_id,
                                json.dumps(picture, ensure_ascii=False),
                                now,
                            ),
                        )
                        self.meter.write("metadata", 1)
                        frame_payloads.append(
                            {
                                "frame_seq": next_seq,
                                "frame_id": f"{session_id}:{next_seq}",
                                "at_ms": at_ms,
                                "reason": reason,
                                "sheet_id": sheet_id,
                                "request_id": request_id,
                                "created_at": now,
                                "picture": picture,
                                "confirmations": {
                                    screen_id: None for screen_id in screen_ids
                                },
                            }
                        )
                        next_seq += 1

                    conn.execute(
                        "UPDATE show_sessions SET clock_ms=?,"
                        "current_sheet_id=?,control_version=?,"
                        "frame_count=?,pending_sheet_id=?,pending_at_ms=?,"
                        "pending_request_id=?,updated_at=? WHERE session_id=?",
                        (
                            new_clock,
                            new_current_sheet_id,
                            next_version,
                            next_seq - 1,
                            new_pending_sheet,
                            new_pending_at,
                            new_pending_request,
                            now,
                            session_id,
                        ),
                    )
                    self.meter.write("metadata", 1)

                    updated = self._get_session_row(conn, session_id)
                    assert updated is not None
                    response = {
                        "session_id": session_id,
                        "request_id": request_id,
                        "operation": kind,
                        "control_version": next_version,
                        "clock_ms": new_clock,
                        "generated_frames": len(frame_payloads),
                        "frames": frame_payloads,
                        "session": self.session_dict(updated),
                    }
                    conn.execute(
                        "INSERT INTO control_requests(session_id,request_id,"
                        "kind,params_json,response_json,"
                        "control_version_seen,created_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        (
                            session_id,
                            request_id,
                            kind,
                            canonical,
                            json.dumps(response, ensure_ascii=False),
                            seen_version,
                            now,
                        ),
                    )
                    self.meter.write("metadata", 1)
                    return response, False
            finally:
                conn.close()
