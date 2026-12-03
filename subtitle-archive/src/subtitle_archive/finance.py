"""Royalty billing and payment reconciliation for show sessions.

The finance subsystem sits on top of the immutable archive and the projection
subsystem.  Every monetary rule below is evaluated inside one SQLite
transaction under a process-wide lock, so a billing run, a late screen
confirmation and a funds operation committing at the same time linearize into
some serial order.

Concepts and invariants
-----------------------

* **Contract** (固定合同): a session registers at most one fixed royalty
  contract: a positive integer budget in whole cents and the assignment of
  archive subtitle lines to rightsholders.  Lines are named by a *published*
  archive version and a version line number, then resolved to the immutable
  line UID and stored on the line identity.  A line moving to another line
  number in a later version keeps its owner; deleting a line and re-inserting
  the same text mints a new UID, so the new line is unowned.  One line can
  only have one owner; unowned lines never share in the budget.
* **Played time**: the console's successful advances are the only source of
  duration.  An advance from ``a`` to ``b`` contributes the half-open
  interval ``[a, b)``; the picture active at each millisecond is the most
  recently generated frame.  Jumps and reservations have zero duration, so
  re-playing the same millisecond after a jump is counted again under the new
  frame numbers.  The first billing run *locks* the projection progress
  submitted up to that moment (clock, control version and frame count).  The
  original show may keep running afterwards, but none of that later progress
  ever enters this session's royalty account.
* **Confirmed screens**: a frame only provides its subtitles from screens
  that have confirmed that exact frame number at billing time.  When the same
  line appears on several confirmed screens within one frame/millisecond it
  is counted once; distinct lines are counted separately.  A rightsholder's
  weight is the sum of counted milliseconds over all owned line identities.
* **Bills** (账单): billing may be repeated.  Every run recomputes weights over
  the same locked range, picking up confirmations that arrived late, and
  distributes the *whole* budget among owners with positive weight: each
  owner first receives the integer-cent floor of its proportional share; the
  remaining cents go one each to the largest fractional remainders, ties
  broken by owner id lexicographic order.  With zero total weight the budget
  stays unallocated.  Every bill retains the adopted pictures, per-screen
  confirmation evidence, weights, shares and the signed delta versus the
  previous bill (the first bill compares against zero).  Historical bills are
  immutable snapshots: later confirmations, sheet switches or archive edits
  never change them.
* **Payments** (付款指令): an instruction for one owner is a positive integer
  amount no larger than the current positive balance
  ``entitlement - net_paid - in_flight``; issuing it immediately consumes the
  capacity.  The simulated bank settles the whole instruction as succeeded or
  failed exactly once, and a settled result can never flip.  In-flight
  instructions always wait for their original bank result; a success that
  arrives after the entitlement dropped is still booked at the original
  amount.  ``net_paid`` subtracts booked refund vouchers.  When net paid
  exceeds the latest entitlement the difference is shown as the amount to
  recover (应追回); partial refunds may be recorded while each stays within
  the currently recoverable amount.  In-flight money is never treated as
  received or refunded.
* **Idempotency**: every finance write carries a per-session request id.  An
  identical resend returns the first successful response; reusing the id with
  another operation or different parameters is a conflict.  All state lives
  in the same SQLite database, so a restart simply continues the books and
  can still ingest late reports.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import ConflictError, NotFoundError, ValidationError
from .meter import Meter
from .projection import (
    ID_RE,
    REQUEST_ID_RE,
    coerce_id,
    coerce_int,
    pick,
    utc_now,
)

FINANCE_SCHEMA = """
CREATE TABLE IF NOT EXISTS royalty_contracts (
    session_id TEXT PRIMARY KEY,
    play_id TEXT NOT NULL,
    budget_cents INTEGER NOT NULL CHECK (budget_cents >= 1),
    locked_control_version INTEGER,
    locked_clock_ms INTEGER,
    locked_frame_seq INTEGER,
    locked_at TEXT,
    params_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS royalty_owners (
    session_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, owner_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS royalty_ownership (
    session_id TEXT NOT NULL,
    line_uid TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    version_line INTEGER NOT NULL CHECK (version_line >= 1),
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, line_uid)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_royalty_ownership_owner
    ON royalty_ownership(session_id, owner_id);

CREATE TABLE IF NOT EXISTS royalty_bills (
    session_id TEXT NOT NULL,
    bill_seq INTEGER NOT NULL CHECK (bill_seq >= 1),
    locked_control_version INTEGER NOT NULL,
    locked_clock_ms INTEGER NOT NULL,
    locked_frame_seq INTEGER NOT NULL,
    total_weight INTEGER NOT NULL CHECK (total_weight >= 0),
    budget_cents INTEGER NOT NULL CHECK (budget_cents >= 1),
    allocated INTEGER NOT NULL CHECK (allocated IN (0, 1)),
    weights_json TEXT NOT NULL,
    shares_json TEXT NOT NULL,
    deltas_json TEXT NOT NULL,
    basis_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, bill_seq)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS finance_requests (
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    op TEXT NOT NULL,
    params_json TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, request_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS payment_instructions (
    session_id TEXT NOT NULL,
    instruction_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 1),
    status TEXT NOT NULL CHECK (status IN ('in_flight', 'succeeded', 'failed')),
    request_id TEXT NOT NULL,
    bank_reference TEXT,
    created_at TEXT NOT NULL,
    settled_at TEXT,
    PRIMARY KEY (session_id, instruction_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_payment_instructions_owner
    ON payment_instructions(session_id, owner_id);

CREATE TABLE IF NOT EXISTS refund_records (
    session_id TEXT NOT NULL,
    refund_id TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 1),
    reference TEXT NOT NULL DEFAULT '',
    request_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, refund_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_refund_records_owner
    ON refund_records(session_id, owner_id);
"""


def new_instruction_id() -> str:
    return "pay_" + secrets.token_hex(8)


def new_refund_id() -> str:
    return "ref_" + secrets.token_hex(8)


def distribute_budget(
    budget_cents: int, weights: Mapping[str, int]
) -> Tuple[Dict[str, int], bool]:
    """Split a whole-cent budget by integer weights.

    Returns ``(shares_by_owner, allocated)``.  Every owner (including
    zero-weight ones) appears in the result; when the total weight is zero the
    budget is not allocated.
    """
    owners = sorted(weights)
    shares = {owner: 0 for owner in owners}
    positive = [(owner, int(weights[owner])) for owner in owners if weights[owner] > 0]
    total_weight = sum(weight for _, weight in positive)
    if total_weight <= 0:
        return shares, False

    floors: Dict[str, int] = {}
    remainders: List[Tuple[int, str]] = []
    for owner, weight in positive:
        scaled = budget_cents * weight
        floors[owner] = scaled // total_weight
        # Largest fractional remainder first; tie broken by owner id order
        # (lexicographic).  Negating the remainder makes a plain ascending sort
        # do exactly that.
        remainders.append((-(scaled % total_weight), owner))
    remaining = budget_cents - sum(floors.values())
    # The number of fractional parts bounds the leftover cents.
    assert 0 <= remaining <= len(positive)
    for _, owner in sorted(remainders)[:remaining]:
        floors[owner] += 1
    shares.update(floors)
    return shares, True


class FinanceStore:
    """Persistence and domain logic for royalty bills and money movements."""

    def __init__(
        self,
        db_path: str | Path,
        meter: Optional[Meter] = None,
    ):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.meter = meter or Meter()
        # One finance mutation at a time in this process; SQLite BEGIN
        # IMMEDIATE plus busy_timeout provides the cross-process equivalent.
        self._lock = threading.RLock()
        self._initialize_schema()

    # ------------------------------------------------------------- plumbing

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _initialize_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(FINANCE_SCHEMA)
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
    ) -> Optional[Dict[str, Any]]:
        row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        self.meter.read("metadata", 1)
        return dict(row)

    def _all(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: Sequence[Any] = (),
    ) -> List[Dict[str, Any]]:
        rows = conn.execute(sql, params).fetchall()
        self.meter.read("metadata", len(rows))
        return [dict(row) for row in rows]

    def _write(
        self,
        conn: sqlite3.Connection,
        sql: str,
        params: Sequence[Any] = (),
    ) -> None:
        conn.execute(sql, params)
        self.meter.write("metadata", 1)

    # ---------------------------------------------------------- idempotency

    def _begin_idempotent(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        request_id: str,
        op: str,
        canonical_params: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Return the stored first response for a replay, else None.

        Raises ``ConflictError`` when the request id was already consumed by
        another operation or by different parameters.
        """
        prior = self._one(
            conn,
            "SELECT op,params_json,response_json FROM finance_requests "
            "WHERE session_id=? AND request_id=?",
            (session_id, request_id),
        )
        if prior is None:
            return None
        if prior["op"] != op or prior["params_json"] != canonical_params:
            raise ConflictError(
                f"finance request_id {request_id!r} was already used with a "
                "different operation or parameters; each request number may "
                "only be reused for an identical resend"
            )
        return json.loads(prior["response_json"])

    def _finish_idempotent(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        request_id: str,
        op: str,
        canonical_params: str,
        response: Dict[str, Any],
        now: str,
    ) -> None:
        self._write(
            conn,
            "INSERT INTO finance_requests(session_id,request_id,op,"
            "params_json,response_json,created_at) VALUES (?,?,?,?,?,?)",
            (
                session_id,
                request_id,
                op,
                canonical_params,
                json.dumps(response, ensure_ascii=False),
                now,
            ),
        )

    def _run(
        self,
        session_id: str,
        op: str,
        request_id: str,
        params: Dict[str, Any],
        worker: Callable[[sqlite3.Connection], Dict[str, Any]],
    ) -> Tuple[Dict[str, Any], bool]:
        canonical = json.dumps(
            {"op": op, **params},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with self._lock:
            conn = self.connect()
            try:
                with self.transaction(conn, immediate=True):
                    replayed = self._begin_idempotent(
                        conn, session_id, request_id, op, canonical
                    )
                    if replayed is not None:
                        return replayed, True
                    response = worker(conn)
                    self._finish_idempotent(
                        conn, session_id, request_id, op, canonical,
                        response, utc_now(),
                    )
                    return response, False
            finally:
                conn.close()

    # ------------------------------------------------------------- contract

    @staticmethod
    def _require_request_id(body: Dict[str, Any]) -> str:
        request_id = pick(
            body, "request_id", "request_no", "request_seq",
            "request_number", "idempotency_key",
        )
        if request_id is None or request_id == "":
            raise ValidationError(
                "request_id is required for finance write operations"
            )
        return coerce_id(request_id, "request_id", REQUEST_ID_RE)

    def _resolve_line(
        self,
        conn: sqlite3.Connection,
        play_id: str,
        version: int,
        line: int,
    ) -> Dict[str, Any]:
        version_row = self._one(
            conn,
            "SELECT version,line_count FROM versions "
            "WHERE play_id=? AND version=?",
            (play_id, version),
        )
        if version_row is None:
            raise NotFoundError(
                f"version {version} of play {play_id!r} is not published"
            )
        if not 1 <= line <= int(version_row["line_count"]):
            raise ValidationError(
                f"line {line} does not exist in version {version} of play "
                f"{play_id!r} (that version has {version_row['line_count']} lines)"
            )
        chunk = self._one(
            conn,
            "SELECT block_id,block_start,version_start FROM layout_chunks "
            "WHERE play_id=? AND version=? AND version_start <= ? "
            "AND version_end >= ? ORDER BY position LIMIT 1",
            (play_id, version, line, line),
        )
        if chunk is None:  # pragma: no cover - invariant of published versions
            raise NotFoundError(
                f"line {line} cannot be resolved in version {version}"
            )
        local_line = int(chunk["block_start"]) + (
            line - int(chunk["version_start"])
        )
        row = self._one(
            conn,
            "SELECT uid,text FROM lines WHERE block_id=? AND local_line=?",
            (chunk["block_id"], local_line),
        )
        if row is None:  # pragma: no cover - invariant of published versions
            raise NotFoundError("physical line record is missing")
        return {"line_uid": row["uid"], "text": row["text"]}

    def _parse_contract_assignments(
        self,
        conn: sqlite3.Connection,
        play_id: str,
        current_version: int,
        body: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        raw_groups = pick(
            body, "assignments", "ownership", "owners", "lines", "royalties"
        )
        if raw_groups is None:
            raise ValidationError(
                "assignments are required: map subtitle lines to rightsholders"
            )
        if isinstance(raw_groups, dict):
            # Convenience mapping: {"A": [{"version":1,"line":2}, ...], ...}
            raw_groups = [
                {"owner_id": owner, "lines": lines}
                for owner, lines in raw_groups.items()
            ]
        if not isinstance(raw_groups, list):
            raise ValidationError("assignments must be an array or an object")

        resolved: List[Dict[str, Any]] = []
        seen_uids: Dict[str, str] = {}
        for index, group in enumerate(raw_groups, start=1):
            if not isinstance(group, dict):
                raise ValidationError(f"assignment #{index} must be an object")
            owner_id = pick(group, "owner_id", "owner", "rightsholder", "holder")
            if owner_id is None or owner_id == "":
                raise ValidationError(f"assignment #{index} is missing owner_id")
            owner_id = coerce_id(owner_id, f"assignment #{index} owner_id", ID_RE)

            refs: List[Any] = []
            inline_lines = pick(group, "lines", "line_numbers", "line_refs")
            if inline_lines is not None:
                if not isinstance(inline_lines, list):
                    raise ValidationError(
                        f"assignment #{index} lines must be an array"
                    )
                refs.extend(inline_lines)
            if pick(group, "line", "line_no", "line_number") is not None:
                refs.append(
                    {
                        "version": pick(group, "version", "version_number"),
                        "line": pick(group, "line", "line_no", "line_number"),
                    }
                )
            if not refs and "version" in group and "start_line" in group:
                start = coerce_int(group["start_line"], "start_line", minimum=1)
                end = coerce_int(
                    pick(group, "end_line", "to_line"), "end_line", minimum=start
                )
                refs.extend(
                    {"version": group["version"], "line": number}
                    for number in range(start, end + 1)
                )
            if not refs:
                raise ValidationError(
                    f"assignment #{index} for owner {owner_id!r} names no lines"
                )

            for ref_index, ref in enumerate(refs, start=1):
                if isinstance(ref, int) and not isinstance(ref, bool):
                    version, line = current_version, ref
                elif isinstance(ref, dict):
                    version = coerce_int(
                        pick(ref, "version", "version_number", "archive_version"),
                        f"assignment #{index} ref #{ref_index} version",
                        minimum=1,
                    )
                    line = coerce_int(
                        pick(ref, "line", "line_no", "line_number"),
                        f"assignment #{index} ref #{ref_index} line",
                        minimum=1,
                    )
                else:
                    raise ValidationError(
                        f"assignment #{index} ref #{ref_index} must be an "
                        "integer line number or {version, line} object"
                    )
                identity = self._resolve_line(conn, play_id, version, line)
                prior_owner = seen_uids.get(identity["line_uid"])
                if prior_owner is not None and prior_owner != owner_id:
                    raise ValidationError(
                        f"line version={version} line={line} "
                        f"(uid {identity['line_uid']}) is assigned to both "
                        f"{prior_owner!r} and {owner_id!r}; one line can only "
                        "have one rightsholder"
                    )
                if prior_owner == owner_id:
                    continue
                seen_uids[identity["line_uid"]] = owner_id
                resolved.append(
                    {
                        "owner_id": owner_id,
                        "version": version,
                        "line": line,
                        "line_uid": identity["line_uid"],
                        "text": identity["text"],
                    }
                )
        resolved.sort(key=lambda item: (item["owner_id"], item["line_uid"]))
        return resolved

    def register_contract(
        self, session_id: str, body: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool]:
        if not isinstance(body, dict):
            raise ValidationError("JSON request body must be an object")
        request_id = self._require_request_id(body)
        budget = coerce_int(
            pick(body, "budget_cents", "budget", "royalty_budget"),
            "budget_cents",
            minimum=1,
        )

        def worker(conn: sqlite3.Connection) -> Dict[str, Any]:
            session = self._one(
                conn,
                "SELECT session_id,play_id FROM show_sessions WHERE session_id=?",
                (session_id,),
            )
            if session is None:
                raise NotFoundError(f"session {session_id!r} not found")
            play_id = session["play_id"]
            play = self._one(
                conn, "SELECT current_version FROM plays WHERE play_id=?",
                (play_id,),
            )
            assert play is not None
            assignments = self._parse_contract_assignments(
                conn, play_id, int(play["current_version"]), body
            )
            canonical_assignments = [
                {
                    "owner_id": item["owner_id"],
                    "version": item["version"],
                    "line": item["line"],
                    "line_uid": item["line_uid"],
                }
                for item in assignments
            ]
            now = utc_now()

            existing = self._one(
                conn,
                "SELECT * FROM royalty_contracts WHERE session_id=?",
                (session_id,),
            )
            if existing is not None:
                same_budget = int(existing["budget_cents"]) == budget
                same_assignments = (
                    json.loads(existing["params_json"]) == canonical_assignments
                )
                if not (same_budget and same_assignments):
                    raise ConflictError(
                        f"session {session_id!r} already has a fixed royalty "
                        "contract; budget and line ownership cannot change"
                    )
                return {
                    "contract": self._contract_dict(conn, existing),
                    "created": False,
                }

            self._write(
                conn,
                "INSERT INTO royalty_contracts(session_id,play_id,budget_cents,"
                "locked_control_version,locked_clock_ms,locked_frame_seq,"
                "locked_at,params_json,created_at,updated_at) "
                "VALUES (?,?,?,NULL,NULL,NULL,NULL,?,?,?)",
                (
                    session_id,
                    play_id,
                    budget,
                    json.dumps(canonical_assignments, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            owners: List[str] = []
            for item in assignments:
                if item["owner_id"] not in owners:
                    owners.append(item["owner_id"])
                    self._write(
                        conn,
                        "INSERT INTO royalty_owners(session_id,owner_id,created_at)"
                        " VALUES (?,?,?)",
                        (session_id, item["owner_id"], now),
                    )
                self._write(
                    conn,
                    "INSERT INTO royalty_ownership(session_id,line_uid,owner_id,"
                    "version,version_line,text,created_at) VALUES (?,?,?,?,?,?,?)",
                    (
                        session_id,
                        item["line_uid"],
                        item["owner_id"],
                        item["version"],
                        item["line"],
                        item["text"],
                        now,
                    ),
                )
            row = self._one(
                conn,
                "SELECT * FROM royalty_contracts WHERE session_id=?",
                (session_id,),
            )
            assert row is not None
            return {"contract": self._contract_dict(conn, row), "created": True}

        params = {"budget_cents": budget}
        return self._run(session_id, "register_contract", request_id, params, worker)

    def _contract_dict(
        self, conn: sqlite3.Connection, row: Dict[str, Any]
    ) -> Dict[str, Any]:
        ownership = self._all(
            conn,
            "SELECT line_uid,owner_id,version,version_line,text "
            "FROM royalty_ownership WHERE session_id=? "
            "ORDER BY owner_id, version, version_line, line_uid",
            (row["session_id"],),
        )
        owners = sorted({item["owner_id"] for item in ownership})
        return {
            "session_id": row["session_id"],
            "play_id": row["play_id"],
            "budget_cents": int(row["budget_cents"]),
            "owner_ids": owners,
            "ownership": [
                {
                    "owner_id": item["owner_id"],
                    "version": int(item["version"]),
                    "line": int(item["version_line"]),
                    "line_uid": item["line_uid"],
                    "text": item["text"],
                }
                for item in ownership
            ],
            "lock": (
                None
                if row["locked_control_version"] is None
                else {
                    "control_version": int(row["locked_control_version"]),
                    "clock_ms": int(row["locked_clock_ms"]),
                    "frame_seq": int(row["locked_frame_seq"]),
                    "locked_at": row["locked_at"],
                }
            ),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def get_contract(self, session_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            row = self._one(
                conn,
                "SELECT * FROM royalty_contracts WHERE session_id=?",
                (session_id,),
            )
            if row is None:
                raise NotFoundError(
                    f"no royalty contract registered for session {session_id!r}"
                )
            return {"contract": self._contract_dict(conn, row)}
        finally:
            conn.close()

    def _require_contract(
        self, conn: sqlite3.Connection, session_id: str
    ) -> Dict[str, Any]:
        row = self._one(
            conn,
            "SELECT * FROM royalty_contracts WHERE session_id=?",
            (session_id,),
        )
        if row is None:
            raise ConflictError(
                f"session {session_id!r} has no royalty contract; register "
                "the fixed contract before billing or payments"
            )
        return row

    # --------------------------------------------------------- weight engine

    def _compute_weights(
        self,
        conn: sqlite3.Connection,
        contract: Dict[str, Any],
    ) -> Tuple[Dict[str, int], Dict[str, Any]]:
        """Replay locked projection progress and derive owner weights.

        Returns the per-owner weights plus the retained billing evidence
        (adopted frames, per-screen confirmations and per-line milliseconds).
        """
        session_id = contract["session_id"]
        locked_cv = int(contract["locked_control_version"])
        locked_frame_seq = int(contract["locked_frame_seq"])

        frame_rows = self._all(
            conn,
            "SELECT frame_seq,at_ms,reason,sheet_id,request_id,picture_json "
            "FROM frames WHERE session_id=? AND frame_seq <= ? ORDER BY frame_seq",
            (session_id, locked_frame_seq),
        )
        frames: List[Dict[str, Any]] = []
        for row in frame_rows:
            frame = dict(row)
            frame["picture"] = json.loads(row["picture_json"])
            frames.append(frame)

        confirmation_rows = self._all(
            conn,
            "SELECT frame_seq,screen_id,created_at FROM confirmations "
            "WHERE session_id=? AND frame_seq <= ?",
            (session_id, locked_frame_seq),
        )
        confirmations: Dict[int, Dict[str, str]] = {}
        for row in confirmation_rows:
            confirmations.setdefault(int(row["frame_seq"]), {})[
                row["screen_id"]
            ] = row["created_at"]

        ownership_rows = self._all(
            conn,
            "SELECT line_uid,owner_id,version,version_line,text "
            "FROM royalty_ownership WHERE session_id=?",
            (session_id,),
        )
        owner_of_uid = {row["line_uid"]: row["owner_id"] for row in ownership_rows}
        owners = sorted({row["owner_id"] for row in ownership_rows})

        # Walk the frame stream in occurrence order.  Between two consecutive
        # non-jump frames the elapsed wall-clock milliseconds were rendered by
        # the earlier frame; a jump frame merely swaps the active picture with
        # zero duration (advancing/jumping to the same millisecond likewise
        # contributes nothing).  After the last frame, the remaining clock up
        # to the locked position keeps that frame on screen.
        active_ms_by_frame: Dict[int, int] = {}
        segments: List[Tuple[int, int, int]] = []
        active_seq = 1
        segment_start = 0
        for frame in frames[1:]:
            seq = int(frame["frame_seq"])
            at_ms = int(frame["at_ms"])
            if frame["reason"] == "jump":
                # Close whatever segment the previous picture was accruing.
                if at_ms > segment_start:
                    segments.append((segment_start, at_ms, active_seq))
                    active_ms_by_frame[active_seq] = (
                        active_ms_by_frame.get(active_seq, 0)
                        + (at_ms - segment_start)
                    )
                active_seq = seq
                segment_start = at_ms
            else:
                if at_ms > segment_start:
                    segments.append((segment_start, at_ms, active_seq))
                    active_ms_by_frame[active_seq] = (
                        active_ms_by_frame.get(active_seq, 0)
                        + (at_ms - segment_start)
                    )
                active_seq = seq
                segment_start = at_ms
        locked_clock = int(contract["locked_clock_ms"])
        if locked_clock > segment_start:
            segments.append((segment_start, locked_clock, active_seq))
            active_ms_by_frame[active_seq] = (
                active_ms_by_frame.get(active_seq, 0)
                + (locked_clock - segment_start)
            )

        frames_by_seq = {int(frame["frame_seq"]): frame for frame in frames}
        uid_ms: Dict[str, int] = {}
        frame_line_uids: Dict[int, List[str]] = {}
        for start_ms, end_ms, frame_seq in segments:
            duration = end_ms - start_ms
            if duration <= 0:
                continue
            frame = frames_by_seq[frame_seq]
            confirmed_screens = confirmations.get(frame_seq, {})
            line_uids = frame_line_uids.setdefault(frame_seq, [])
            seen_here: set[str] = set()
            for screen_id, screen_picture in frame["picture"]["screens"].items():
                if screen_id not in confirmed_screens:
                    continue
                for entry in screen_picture.get("lines", []):
                    uid = entry["line_uid"]
                    if uid in seen_here:
                        # Same line on several confirmed screens within one
                        # frame/millisecond counts only once.
                        continue
                    seen_here.add(uid)
                    if uid not in line_uids:
                        line_uids.append(uid)
                    # A line spanning several frames accrues time in each one.
                    uid_ms[uid] = uid_ms.get(uid, 0) + duration

        weights = {owner: 0 for owner in owners}
        for uid, milliseconds in uid_ms.items():
            owner = owner_of_uid.get(uid)
            if owner is not None:
                weights[owner] += milliseconds

        frame_evidence: List[Dict[str, Any]] = []
        for frame in frames:
            seq = int(frame["frame_seq"])
            screen_confirmation: Dict[str, Any] = {}
            for screen_id in sorted(frame["picture"]["screens"]):
                confirmed_at = confirmations.get(seq, {}).get(screen_id)
                screen_confirmation[screen_id] = (
                    None if confirmed_at is None
                    else {"confirmed": True, "confirmed_at": confirmed_at}
                )
            frame_evidence.append(
                {
                    "frame_seq": seq,
                    "at_ms": int(frame["at_ms"]),
                    "reason": frame["reason"],
                    "sheet_id": frame["sheet_id"],
                    "active_ms": active_ms_by_frame.get(seq, 0),
                    "confirmations": screen_confirmation,
                    "confirmed_screens": sorted(confirmations.get(seq, {})),
                    "picture": frame["picture"],
                    "counted_line_uids": frame_line_uids.get(seq, []),
                }
            )

        line_evidence: List[Dict[str, Any]] = []
        for row in ownership_rows:
            line_evidence.append(
                {
                    "owner_id": row["owner_id"],
                    "version": int(row["version"]),
                    "line": int(row["version_line"]),
                    "line_uid": row["line_uid"],
                    "text": row["text"],
                    "counted_ms": int(uid_ms.get(row["line_uid"], 0)),
                }
            )

        basis = {
            "locked": {
                "control_version": locked_cv,
                "clock_ms": int(contract["locked_clock_ms"]),
                "frame_seq": locked_frame_seq,
            },
            "segments": [
                {"start_ms": start, "end_ms": end, "frame_seq": seq}
                for start, end, seq in segments
            ],
            "frames": frame_evidence,
            "lines": line_evidence,
        }
        return weights, basis

    # ------------------------------------------------------------------ bills

    def issue_bill(
        self, session_id: str, body: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool]:
        if not isinstance(body, dict):
            raise ValidationError("JSON request body must be an object")
        request_id = self._require_request_id(body)

        def worker(conn: sqlite3.Connection) -> Dict[str, Any]:
            contract = self._require_contract(conn, session_id)
            now = utc_now()
            if contract["locked_control_version"] is None:
                # First bill: lock the projection progress committed so far.
                session = self._one(
                    conn,
                    "SELECT control_version,clock_ms,frame_count "
                    "FROM show_sessions WHERE session_id=?",
                    (session_id,),
                )
                if session is None:  # pragma: no cover - invariant
                    raise NotFoundError(f"session {session_id!r} not found")
                self._write(
                    conn,
                    "UPDATE royalty_contracts SET locked_control_version=?,"
                    "locked_clock_ms=?,locked_frame_seq=?,locked_at=?,"
                    "updated_at=? WHERE session_id=?",
                    (
                        int(session["control_version"]),
                        int(session["clock_ms"]),
                        int(session["frame_count"]),
                        now,
                        now,
                        session_id,
                    ),
                )
                contract = self._require_contract(conn, session_id)

            weights, basis = self._compute_weights(conn, contract)
            budget = int(contract["budget_cents"])
            shares, allocated = distribute_budget(budget, weights)

            previous = self._one(
                conn,
                "SELECT bill_seq,shares_json FROM royalty_bills "
                "WHERE session_id=? ORDER BY bill_seq DESC LIMIT 1",
                (session_id,),
            )
            prev_shares = (
                json.loads(previous["shares_json"]) if previous is not None else {}
            )
            prev_seq = int(previous["bill_seq"]) if previous is not None else 0
            bill_seq = prev_seq + 1
            deltas = {
                owner: shares[owner] - int(prev_shares.get(owner, 0))
                for owner in sorted(shares)
            }
            total_weight = sum(weights.values())
            ordered_owners = sorted(weights)
            weights_json = json.dumps(weights, ensure_ascii=False, sort_keys=True)
            shares_json = json.dumps(shares, ensure_ascii=False, sort_keys=True)
            deltas_json = json.dumps(deltas, ensure_ascii=False, sort_keys=True)
            self._write(
                conn,
                "INSERT INTO royalty_bills(session_id,bill_seq,"
                "locked_control_version,locked_clock_ms,locked_frame_seq,"
                "total_weight,budget_cents,allocated,weights_json,shares_json,"
                "deltas_json,basis_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session_id,
                    bill_seq,
                    int(contract["locked_control_version"]),
                    int(contract["locked_clock_ms"]),
                    int(contract["locked_frame_seq"]),
                    total_weight,
                    budget,
                    1 if allocated else 0,
                    weights_json,
                    shares_json,
                    deltas_json,
                    json.dumps(basis, ensure_ascii=False),
                    now,
                ),
            )
            return self._bill_payload(
                conn,
                session_id,
                bill_seq,
                contract,
                weights,
                shares,
                deltas,
                total_weight,
                allocated,
                basis,
                now,
            )

        return self._run(session_id, "issue_bill", request_id, {}, worker)

    def _bill_payload(
        self,
        conn: sqlite3.Connection,
        session_id: str,
        bill_seq: int,
        contract: Dict[str, Any],
        weights: Dict[str, int],
        shares: Dict[str, int],
        deltas: Dict[str, int],
        total_weight: int,
        allocated: bool,
        basis: Dict[str, Any],
        created_at: str,
    ) -> Dict[str, Any]:
        owners = sorted(weights)
        return {
            "bill": {
                "session_id": session_id,
                "bill_seq": bill_seq,
                "budget_cents": int(contract["budget_cents"]),
                "allocated": allocated,
                "total_weight": total_weight,
                "lock": {
                    "control_version": int(contract["locked_control_version"]),
                    "clock_ms": int(contract["locked_clock_ms"]),
                    "frame_seq": int(contract["locked_frame_seq"]),
                    "locked_at": contract["locked_at"],
                },
                "owners": [
                    {
                        "owner_id": owner,
                        "weight": int(weights[owner]),
                        "share_cents": int(shares[owner]),
                        "delta_cents": int(deltas[owner]),
                    }
                    for owner in owners
                ],
                "weights": {owner: int(weights[owner]) for owner in owners},
                "shares_cents": {
                    owner: int(shares[owner]) for owner in owners
                },
                "deltas_cents": {
                    owner: int(deltas[owner]) for owner in owners
                },
                "basis": basis,
                "created_at": created_at,
            }
        }

    def _row_to_bill(self, conn: sqlite3.Connection, row: Dict[str, Any]
                     ) -> Dict[str, Any]:
        weights = json.loads(row["weights_json"])
        shares = json.loads(row["shares_json"])
        deltas = json.loads(row["deltas_json"])
        owners = sorted(weights)
        return {
            "session_id": row["session_id"],
            "bill_seq": int(row["bill_seq"]),
            "budget_cents": int(row["budget_cents"]),
            "allocated": bool(row["allocated"]),
            "total_weight": int(row["total_weight"]),
            "lock": {
                "control_version": int(row["locked_control_version"]),
                "clock_ms": int(row["locked_clock_ms"]),
                "frame_seq": int(row["locked_frame_seq"]),
            },
            "owners": [
                {
                    "owner_id": owner,
                    "weight": int(weights[owner]),
                    "share_cents": int(shares[owner]),
                    "delta_cents": int(deltas[owner]),
                }
                for owner in owners
            ],
            "weights": {owner: int(weights[owner]) for owner in owners},
            "shares_cents": {owner: int(shares[owner]) for owner in owners},
            "deltas_cents": {owner: int(deltas[owner]) for owner in owners},
            "basis": json.loads(row["basis_json"]),
            "created_at": row["created_at"],
        }

    def list_bills(self, session_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            self._require_contract(conn, session_id)
            rows = self._all(
                conn,
                "SELECT * FROM royalty_bills WHERE session_id=? ORDER BY bill_seq",
                (session_id,),
            )
            summaries = []
            for row in rows:
                bill = self._row_to_bill(conn, row)
                # Listing stays compact; full evidence is available per bill.
                bill.pop("basis")
                summaries.append(bill)
            return {"session_id": session_id, "bills": summaries}
        finally:
            conn.close()

    def get_bill(self, session_id: str, bill_seq_raw: Any) -> Dict[str, Any]:
        bill_seq = coerce_int(bill_seq_raw, "bill_seq", minimum=1)
        conn = self.connect()
        try:
            self._require_contract(conn, session_id)
            row = self._one(
                conn,
                "SELECT * FROM royalty_bills WHERE session_id=? AND bill_seq=?",
                (session_id, bill_seq),
            )
            if row is None:
                raise NotFoundError(
                    f"bill {bill_seq} of session {session_id!r} not found"
                )
            return {"bill": self._row_to_bill(conn, row)}
        finally:
            conn.close()

    # -------------------------------------------------------------- payments

    def _owner_totals(
        self, conn: sqlite3.Connection, session_id: str
    ) -> Dict[str, Dict[str, int]]:
        contract = self._require_contract(conn, session_id)
        owner_rows = self._all(
            conn,
            "SELECT owner_id FROM royalty_owners WHERE session_id=? "
            "ORDER BY owner_id",
            (session_id,),
        )
        owners = [row["owner_id"] for row in owner_rows]
        latest = self._one(
            conn,
            "SELECT shares_json FROM royalty_bills WHERE session_id=? "
            "ORDER BY bill_seq DESC LIMIT 1",
            (session_id,),
        )
        shares = json.loads(latest["shares_json"]) if latest is not None else {}

        instruction_rows = self._all(
            conn,
            "SELECT owner_id,status,amount_cents FROM payment_instructions "
            "WHERE session_id=?",
            (session_id,),
        )
        succeeded: Dict[str, int] = {owner: 0 for owner in owners}
        in_flight: Dict[str, int] = {owner: 0 for owner in owners}
        for row in instruction_rows:
            owner = row["owner_id"]
            amount = int(row["amount_cents"])
            if row["status"] == "succeeded":
                succeeded[owner] = succeeded.get(owner, 0) + amount
            elif row["status"] == "in_flight":
                in_flight[owner] = in_flight.get(owner, 0) + amount

        refund_rows = self._all(
            conn,
            "SELECT owner_id,amount_cents FROM refund_records WHERE session_id=?",
            (session_id,),
        )
        refunded: Dict[str, int] = {owner: 0 for owner in owners}
        for row in refund_rows:
            owner = row["owner_id"]
            refunded[owner] = refunded.get(owner, 0) + int(row["amount_cents"])

        totals: Dict[str, Dict[str, int]] = {}
        for owner in owners:
            entitlement = int(shares.get(owner, 0))
            net_paid = succeeded.get(owner, 0) - refunded.get(owner, 0)
            inflight = in_flight.get(owner, 0)
            payable = max(0, entitlement - net_paid - inflight)
            clawback = max(0, net_paid - entitlement)
            totals[owner] = {
                "entitlement_cents": entitlement,
                "in_flight_cents": inflight,
                "succeeded_cents": succeeded.get(owner, 0),
                "refunded_cents": refunded.get(owner, 0),
                "net_paid_cents": net_paid,
                "payable_cents": payable,
                "recoverable_cents": clawback,
            }
        return totals

    def issue_payment(
        self, session_id: str, body: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool]:
        if not isinstance(body, dict):
            raise ValidationError("JSON request body must be an object")
        request_id = self._require_request_id(body)
        owner_id = pick(body, "owner_id", "owner", "rightsholder", "holder")
        if owner_id is None or owner_id == "":
            raise ValidationError("owner_id is required")
        owner_id = coerce_id(owner_id, "owner_id", ID_RE)
        amount = coerce_int(
            pick(body, "amount_cents", "amount", "cents", "sum_cents"),
            "amount_cents",
            minimum=1,
        )
        instruction_id = pick(body, "instruction_id", "payment_id", "id")
        if instruction_id is None or instruction_id == "":
            instruction_id = new_instruction_id()
        else:
            instruction_id = coerce_id(
                instruction_id, "instruction_id", ID_RE
            )

        def worker(conn: sqlite3.Connection) -> Dict[str, Any]:
            totals = self._owner_totals(conn, session_id)
            if owner_id not in totals:
                raise NotFoundError(
                    f"rightsholder {owner_id!r} is not part of session "
                    f"{session_id!r}'s royalty contract"
                )
            payable = totals[owner_id]["payable_cents"]
            if amount > payable:
                raise ValidationError(
                    f"payment amount {amount} exceeds the payable positive "
                    f"balance {payable} for owner {owner_id!r} (entitlement - "
                    "net paid - in flight, floored at zero)"
                )
            duplicate = self._one(
                conn,
                "SELECT instruction_id FROM payment_instructions "
                "WHERE session_id=? AND instruction_id=?",
                (session_id, instruction_id),
            )
            if duplicate is not None:
                raise ConflictError(
                    f"payment instruction {instruction_id!r} already exists"
                )
            now = utc_now()
            self._write(
                conn,
                "INSERT INTO payment_instructions(session_id,instruction_id,"
                "owner_id,amount_cents,status,request_id,bank_reference,"
                "created_at,settled_at) VALUES (?,?,?,?,'in_flight',?,NULL,?,NULL)",
                (session_id, instruction_id, owner_id, amount, request_id, now),
            )
            row = self._one(
                conn,
                "SELECT * FROM payment_instructions WHERE session_id=? "
                "AND instruction_id=?",
                (session_id, instruction_id),
            )
            assert row is not None
            return {
                "instruction": self._instruction_dict(row),
                "owner_totals": self._owner_totals(conn, session_id)[owner_id],
            }

        params = {
            "owner_id": owner_id,
            "amount_cents": amount,
            "instruction_id": instruction_id,
        }
        return self._run(session_id, "issue_payment", request_id, params, worker)

    @staticmethod
    def _instruction_dict(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "session_id": row["session_id"],
            "instruction_id": row["instruction_id"],
            "owner_id": row["owner_id"],
            "amount_cents": int(row["amount_cents"]),
            "status": row["status"],
            "request_id": row["request_id"],
            "bank_reference": row["bank_reference"],
            "created_at": row["created_at"],
            "settled_at": row["settled_at"],
        }

    def list_payments(self, session_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            self._require_contract(conn, session_id)
            rows = self._all(
                conn,
                "SELECT * FROM payment_instructions WHERE session_id=? "
                "ORDER BY created_at, instruction_id",
                (session_id,),
            )
            return {
                "session_id": session_id,
                "instructions": [self._instruction_dict(row) for row in rows],
            }
        finally:
            conn.close()

    def get_payment(self, session_id: str, instruction_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            self._require_contract(conn, session_id)
            row = self._one(
                conn,
                "SELECT * FROM payment_instructions WHERE session_id=? "
                "AND instruction_id=?",
                (session_id, instruction_id),
            )
            if row is None:
                raise NotFoundError(
                    f"payment instruction {instruction_id!r} of session "
                    f"{session_id!r} not found"
                )
            return {"instruction": self._instruction_dict(row)}
        finally:
            conn.close()

    def record_bank_result(
        self,
        session_id: str,
        instruction_id: str,
        body: Dict[str, Any],
    ) -> Tuple[Dict[str, Any], bool]:
        if not isinstance(body, dict):
            raise ValidationError("JSON request body must be an object")
        request_id = self._require_request_id(body)
        result = pick(body, "result", "status", "outcome", "bank_result")
        if result not in ("succeeded", "failed", "success", "failure"):
            raise ValidationError(
                "result must be 'succeeded' or 'failed' (the whole instruction "
                "settles as one bank result)"
            )
        result = "succeeded" if result in ("succeeded", "success") else "failed"
        bank_reference = pick(
            body, "bank_reference", "reference", "bank_id", "voucher"
        )
        if bank_reference is not None:
            bank_reference = str(bank_reference)[:200]

        def worker(conn: sqlite3.Connection) -> Dict[str, Any]:
            row = self._one(
                conn,
                "SELECT * FROM payment_instructions WHERE session_id=? "
                "AND instruction_id=?",
                (session_id, instruction_id),
            )
            if row is None:
                raise NotFoundError(
                    f"payment instruction {instruction_id!r} of session "
                    f"{session_id!r} not found"
                )
            if row["status"] != "in_flight":
                if row["status"] != result:
                    raise ConflictError(
                        f"instruction {instruction_id!r} already settled as "
                        f"{row['status']!r}; a bank result cannot be reversed"
                    )
                # Identical re-settlement: leave the row untouched and return it.
                return {
                    "instruction": self._instruction_dict(row),
                    "owner_totals": self._owner_totals(conn, session_id)[
                        row["owner_id"]
                    ],
                }
            now = utc_now()
            self._write(
                conn,
                "UPDATE payment_instructions SET status=?,bank_reference=?,"
                "settled_at=? WHERE session_id=? AND instruction_id=?",
                (
                    result,
                    bank_reference,
                    now,
                    session_id,
                    instruction_id,
                ),
            )
            updated = self._one(
                conn,
                "SELECT * FROM payment_instructions WHERE session_id=? "
                "AND instruction_id=?",
                (session_id, instruction_id),
            )
            assert updated is not None
            return {
                "instruction": self._instruction_dict(updated),
                "owner_totals": self._owner_totals(conn, session_id)[
                    updated["owner_id"]
                ],
            }

        params = {
            "instruction_id": instruction_id,
            "result": result,
            "bank_reference": bank_reference,
        }
        return self._run(
            session_id, "record_bank_result", request_id, params, worker
        )

    # ---------------------------------------------------------------- refunds

    def record_refund(
        self, session_id: str, body: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], bool]:
        if not isinstance(body, dict):
            raise ValidationError("JSON request body must be an object")
        request_id = self._require_request_id(body)
        owner_id = pick(body, "owner_id", "owner", "rightsholder", "holder")
        if owner_id is None or owner_id == "":
            raise ValidationError("owner_id is required")
        owner_id = coerce_id(owner_id, "owner_id", ID_RE)
        amount = coerce_int(
            pick(body, "amount_cents", "amount", "cents", "sum_cents"),
            "amount_cents",
            minimum=1,
        )
        refund_id = pick(body, "refund_id", "id")
        if refund_id is None or refund_id == "":
            refund_id = new_refund_id()
        else:
            refund_id = coerce_id(refund_id, "refund_id", ID_RE)
        reference = pick(
            body, "reference", "voucher", "voucher_id", "bank_reference", "proof"
        )
        reference = "" if reference is None else str(reference)[:200]

        def worker(conn: sqlite3.Connection) -> Dict[str, Any]:
            totals = self._owner_totals(conn, session_id)
            if owner_id not in totals:
                raise NotFoundError(
                    f"rightsholder {owner_id!r} is not part of session "
                    f"{session_id!r}'s royalty contract"
                )
            recoverable = totals[owner_id]["recoverable_cents"]
            if amount > recoverable:
                raise ValidationError(
                    f"refund amount {amount} exceeds the currently recoverable "
                    f"amount {recoverable} for owner {owner_id!r} (net paid "
                    "above the latest entitlement)"
                )
            duplicate = self._one(
                conn,
                "SELECT refund_id FROM refund_records WHERE session_id=? "
                "AND refund_id=?",
                (session_id, refund_id),
            )
            if duplicate is not None:
                raise ConflictError(f"refund {refund_id!r} already exists")
            now = utc_now()
            self._write(
                conn,
                "INSERT INTO refund_records(session_id,refund_id,owner_id,"
                "amount_cents,reference,request_id,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    session_id,
                    refund_id,
                    owner_id,
                    amount,
                    reference,
                    request_id,
                    now,
                ),
            )
            row = self._one(
                conn,
                "SELECT * FROM refund_records WHERE session_id=? AND refund_id=?",
                (session_id, refund_id),
            )
            assert row is not None
            return {
                "refund": self._refund_dict(row),
                "owner_totals": self._owner_totals(conn, session_id)[owner_id],
            }

        params = {
            "owner_id": owner_id,
            "amount_cents": amount,
            "refund_id": refund_id,
            "reference": reference,
        }
        return self._run(session_id, "record_refund", request_id, params, worker)

    @staticmethod
    def _refund_dict(row: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "session_id": row["session_id"],
            "refund_id": row["refund_id"],
            "owner_id": row["owner_id"],
            "amount_cents": int(row["amount_cents"]),
            "reference": row["reference"],
            "request_id": row["request_id"],
            "created_at": row["created_at"],
        }

    def list_refunds(self, session_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            self._require_contract(conn, session_id)
            rows = self._all(
                conn,
                "SELECT * FROM refund_records WHERE session_id=? "
                "ORDER BY created_at, refund_id",
                (session_id,),
            )
            return {
                "session_id": session_id,
                "refunds": [self._refund_dict(row) for row in rows],
            }
        finally:
            conn.close()

    # --------------------------------------------------------- reconciliation

    def reconciliation(self, session_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            contract = self._require_contract(conn, session_id)
            totals = self._owner_totals(conn, session_id)
            bill_rows = self._all(
                conn,
                "SELECT bill_seq,allocated,total_weight,created_at "
                "FROM royalty_bills WHERE session_id=? ORDER BY bill_seq",
                (session_id,),
            )
            payment_rows = self._all(
                conn,
                "SELECT instruction_id,owner_id,amount_cents,status "
                "FROM payment_instructions WHERE session_id=? "
                "ORDER BY created_at, instruction_id",
                (session_id,),
            )
            refund_rows = self._all(
                conn,
                "SELECT refund_id,owner_id,amount_cents,reference "
                "FROM refund_records WHERE session_id=? "
                "ORDER BY created_at, refund_id",
                (session_id,),
            )
            return {
                "session_id": session_id,
                "budget_cents": int(contract["budget_cents"]),
                "lock": (
                    None
                    if contract["locked_control_version"] is None
                    else {
                        "control_version": int(contract["locked_control_version"]),
                        "clock_ms": int(contract["locked_clock_ms"]),
                        "frame_seq": int(contract["locked_frame_seq"]),
                        "locked_at": contract["locked_at"],
                    }
                ),
                "bill_count": len(bill_rows),
                "bills": [
                    {
                        "bill_seq": int(row["bill_seq"]),
                        "allocated": bool(row["allocated"]),
                        "total_weight": int(row["total_weight"]),
                        "created_at": row["created_at"],
                    }
                    for row in bill_rows
                ],
                "owners": [
                    {"owner_id": owner, **totals[owner]}
                    for owner in sorted(totals)
                ],
                "instructions": [
                    {
                        "instruction_id": row["instruction_id"],
                        "owner_id": row["owner_id"],
                        "amount_cents": int(row["amount_cents"]),
                        "status": row["status"],
                    }
                    for row in payment_rows
                ],
                "refunds": [
                    {
                        "refund_id": row["refund_id"],
                        "owner_id": row["owner_id"],
                        "amount_cents": int(row["amount_cents"]),
                        "reference": row["reference"],
                    }
                    for row in refund_rows
                ],
            }
        finally:
            conn.close()
