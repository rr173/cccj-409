"""Tour scheduling for a shared pool of physical subtitle screens.

The archive/projection service simulates one cinema.  A *tour* is a group of
venues that share one batch of physical subtitle screen devices.  This module
adds the logistics layer around the existing cue sheets and show sessions:

* **Tour registration** happens once and is fixed for the whole tour: venues,
  directed routes with positive integer travel minutes, and every device with
  the venue it starts in at minute 0.
* **Booking** (接单) pins one cue sheet, one venue and a half-open occupancy
  interval ``[start, end)`` measured in non-negative integer minutes on this
  tour, independent of the projection clock.  Accepting a booking promises
  that every active (not cancelled) booking -- old and new -- can be served:
  each screen of a show gets its own device, a device stays at the booked
  venue for the entire interval, and enough directed-route travel time exists
  before its first use and between successive uses (paths through other
  venues are allowed; arriving exactly on time is sufficient; a same-venue
  handoff needs no travel time).  Bookings that have not been picked up may
  be re-assigned to make room.  If no complete assignment exists the booking
  is rejected and nothing is persisted.
* **Pickup** (领用) for a booked, non-cancelled show fixes one device per
  logical screen and creates the show's projection session and opening frame
  in the *same* SQLite transaction.  The handoff manifest is immutable once
  issued.  The chosen devices must leave all other active bookings
  schedulable.  Each show is picked up at most once; an identical resend
  returns the original manifest/session.  Only un-picked bookings may be
  cancelled, and cancellation releases their device commitments.
* The original ``POST /sessions`` endpoint keeps working; sessions opened
  directly consume no tour devices.

The feasibility question is an exact chronological constraint search over
per-device timelines.  A timeline holds ``(venue, start, end)`` uses; a
new use is legal when it overlaps nothing and every gap between consecutive
uses covers the shortest directed travel distance.  Devices and screens are
both small in practice, so exhaustive search with most-constrained-first
ordering is fast and always finds a schedule if one exists.

All state (registration, bookings, fixed manifests) is stored in the same
SQLite database as the archive and projection tables, so restart preserves
device commitments and pickup results.
"""

from __future__ import annotations

import itertools
import json
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .errors import ConflictError, NotFoundError, ValidationError
from .meter import Meter
from .projection import (
    ID_RE,
    ProjectionStore,
    coerce_id,
    coerce_int,
    pick,
    utc_now,
)

TOUR_SCHEMA = """
CREATE TABLE IF NOT EXISTS tour_registration (
    tour_id TEXT PRIMARY KEY,
    venues_json TEXT NOT NULL,
    routes_json TEXT NOT NULL,
    devices_json TEXT NOT NULL,
    params_json TEXT NOT NULL,
    created_at TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS tour_bookings (
    booking_id TEXT PRIMARY KEY,
    sheet_id TEXT NOT NULL,
    play_id TEXT NOT NULL,
    venue_id TEXT NOT NULL,
    start_min INTEGER NOT NULL CHECK (start_min >= 0),
    end_min INTEGER NOT NULL CHECK (end_min > start_min),
    screen_ids_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('booked', 'picked_up', 'cancelled')),
    assignment_json TEXT NOT NULL DEFAULT '{}',
    candidates_json TEXT NOT NULL DEFAULT '{}',
    params_json TEXT NOT NULL,
    session_id TEXT,
    picked_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS tour_manifests (
    booking_id TEXT NOT NULL,
    screen_id TEXT NOT NULL,
    device_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (booking_id, screen_id)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_tour_manifests_device
    ON tour_manifests(device_id, booking_id);
"""

MAX_SEARCH_NODES = 2_000_000


def new_booking_id() -> str:
    return "booking_" + secrets.token_hex(8)


def new_pickup_session_id() -> str:
    return "sess_" + secrets.token_hex(8)


class _SearchLimit(Exception):
    """Raised internally when the exact search exceeds its node budget."""


class _Infeasible(Exception):
    """Raised internally when a forced partial assignment cannot work."""


# ------------------------------------------------------------------ parsing


def _venue_list(payload: Dict[str, Any]) -> List[str]:
    raw = pick(payload, "venues", "venue_ids", "venue_list", "locations")
    if not isinstance(raw, list) or not raw:
        raise ValidationError("venues must be a non-empty array of venue ids")
    venues: List[str] = []
    for index, item in enumerate(raw, start=1):
        if isinstance(item, dict):
            value = pick(item, "venue_id", "id", "venue", "name")
        else:
            value = item
        if value is None:
            raise ValidationError(f"venue #{index} is missing its id")
        venue_id = coerce_id(value, f"venue #{index}", ID_RE)
        if venue_id in venues:
            raise ValidationError(f"duplicate venue id {venue_id!r}")
        venues.append(venue_id)
    return venues


def _device_list(raw: Any, venues: Sequence[str]) -> List[Dict[str, str]]:
    if isinstance(raw, dict) and not any(
        key in raw for key in ("devices", "items", "device_list")
    ):
        # Mapping form: {"D1": "V1", "D2": "V2"}.
        raw = [
            {"device_id": device_id, "venue_id": venue_id}
            for device_id, venue_id in raw.items()
        ]
    if not isinstance(raw, list) or not raw:
        raise ValidationError(
            "devices must be a non-empty array (or a map of device -> venue)"
        )
    devices: List[Dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if isinstance(item, (list, tuple)):
            if len(item) != 2:
                raise ValidationError(
                    f"device #{index} tuple must be (device_id, venue_id)"
                )
            device_id_raw, venue_raw = item
        elif isinstance(item, dict):
            device_id_raw = pick(
                item, "device_id", "device", "id", "screen_id", "number", "no"
            )
            venue_raw = pick(
                item,
                "venue_id",
                "venue",
                "initial_venue",
                "home_venue",
                "start_venue",
                "at_venue",
                "location",
            )
        elif isinstance(item, str):
            # "D1@V1" shorthand.
            if "@" not in item:
                raise ValidationError(
                    f"device #{index} must give its initial venue"
                )
            device_id_raw, venue_raw = item.split("@", 1)
        else:
            raise ValidationError(f"device #{index} must be an object")
        if device_id_raw is None or venue_raw is None:
            raise ValidationError(
                f"device #{index} needs device_id and its minute-0 venue"
            )
        device_id = coerce_id(device_id_raw, f"device #{index}", ID_RE)
        venue_id = coerce_id(venue_raw, f"device #{index} venue", ID_RE)
        if device_id in seen:
            raise ConflictError(f"device id {device_id!r} is duplicated")
        if venue_id not in venues:
            raise ValidationError(
                f"device {device_id!r} starts at unknown venue {venue_id!r}"
            )
        seen.add(device_id)
        devices.append({"device_id": device_id, "venue_id": venue_id})
    return devices


def _route_list(raw: Any, venues: Sequence[str]) -> List[Dict[str, Any]]:
    if isinstance(raw, dict) and not any(
        key in raw for key in ("routes", "items", "route_list", "edges")
    ):
        # Nested mapping: {"V1": {"V2": 5}, "V2": {"V1": 7}}.
        expanded: List[Dict[str, Any]] = []
        for source, targets in raw.items():
            if isinstance(targets, dict):
                for target, minutes in targets.items():
                    expanded.append(
                        {"from": source, "to": target, "minutes": minutes}
                    )
            elif isinstance(targets, list):
                for target in targets:
                    if isinstance(target, dict):
                        expanded.append(dict(target, **{"from": source}))
                    else:
                        expanded.append(
                            {"from": source, "to": target, "minutes": 1}
                        )
            else:
                raise ValidationError(
                    "route map values must be target -> minutes maps"
                )
        raw = expanded
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError("routes must be an array")
    routes: List[Dict[str, Any]] = []
    seen: Dict[Tuple[str, str], int] = {}
    for index, item in enumerate(raw, start=1):
        if isinstance(item, (list, tuple)):
            if len(item) != 3:
                raise ValidationError(
                    f"route #{index} tuple must be (from, to, minutes)"
                )
            source_raw, target_raw, minutes_raw = item
        elif isinstance(item, dict):
            source_raw = pick(
                item, "from", "from_venue", "source", "origin", "start_venue"
            )
            target_raw = pick(
                item, "to", "to_venue", "target", "destination", "end_venue"
            )
            minutes_raw = pick(
                item,
                "minutes",
                "travel_minutes",
                "time_minutes",
                "duration_minutes",
                "weight",
                "cost",
                "min",
            )
        else:
            raise ValidationError(f"route #{index} must be an object")
        if source_raw is None or target_raw is None or minutes_raw is None:
            raise ValidationError(
                f"route #{index} needs from, to and positive integer minutes"
            )
        source = coerce_id(source_raw, f"route #{index} from", ID_RE)
        target = coerce_id(target_raw, f"route #{index} to", ID_RE)
        minutes = coerce_int(minutes_raw, f"route #{index} minutes")
        if minutes <= 0:
            raise ValidationError(
                f"route #{index} travel minutes must be a positive integer"
            )
        for venue in (source, target):
            if venue not in venues:
                raise ValidationError(
                    f"route #{index} references unknown venue {venue!r}"
                )
        if source == target:
            raise ValidationError(
                f"route #{index} must connect two different venues"
            )
        key = (source, target)
        if key in seen:
            if seen[key] != minutes:
                raise ValidationError(
                    f"route {source!r} -> {target!r} is declared twice "
                    "with different travel minutes"
                )
            continue
        seen[key] = minutes
        routes.append({"from": source, "to": target, "minutes": minutes})
    return routes


def _interval(payload: Mapping[str, Any]) -> Tuple[int, int]:
    interval = pick(payload, "interval", "occupancy", "window")
    if isinstance(interval, (list, tuple)):
        if len(interval) != 2:
            raise ValidationError(
                "interval array must be [start, end)"
            )
        start_raw, end_raw = interval
    elif isinstance(interval, dict):
        start_raw = pick(interval, "start", "start_min", "begin")
        end_raw = pick(interval, "end", "end_min", "finish")
    else:
        start_raw = pick(
            payload,
            "start",
            "start_min",
            "start_minute",
            "start_at",
            "begin_min",
            "begin_minute",
            "from_minute",
        )
        end_raw = pick(
            payload,
            "end",
            "end_min",
            "end_minute",
            "end_at",
            "finish_min",
            "finish_minute",
            "to_minute",
        )
    start = coerce_int(start_raw, "start", minimum=0)
    end = coerce_int(end_raw, "end", minimum=0)
    if end <= start:
        raise ValidationError(
            "occupancy interval must satisfy start < end (half-open [start, end))"
        )
    return start, end


# ----------------------------------------------------------------- distance


def shortest_distances(
    venues: Sequence[str], routes: Sequence[Mapping[str, Any]]
) -> Dict[str, Dict[str, Optional[int]]]:
    """All-pairs shortest directed travel minutes (None = unreachable)."""
    index = {venue: i for i, venue in enumerate(venues)}
    size = len(venues)
    distance: List[List[Optional[int]]] = [
        [0 if i == j else None for j in range(size)] for i in range(size)
    ]
    for route in routes:
        i = index[route["from"]]
        j = index[route["to"]]
        weight = int(route["minutes"])
        current = distance[i][j]
        if current is None or weight < current:
            distance[i][j] = weight
    for k in range(size):
        for i in range(size):
            if distance[i][k] is None:
                continue
            for j in range(size):
                if distance[k][j] is None:
                    continue
                candidate = distance[i][k] + distance[k][j]  # type: ignore[operator]
                if distance[i][j] is None or candidate < distance[i][j]:  # type: ignore[operator]
                    distance[i][j] = candidate
    return {
        venues[i]: {venues[j]: distance[i][j] for j in range(size)}
        for i in range(size)
    }


# ------------------------------------------------------------------- solver


def _comb_count(n: int, k: int) -> int:
    """Number of k-combinations of n, capped to avoid huge integers."""
    if k < 0 or n < k:
        return 0
    if k == 0:
        return 1
    value = 1
    for i in range(min(k, n - k)):
        value = value * (n - i) // (i + 1)
        if value > 1_000_000_000:
            return 1_000_000_000
    return value


class _Solver:
    """Exact feasibility/assignment search over per-device timelines."""

    def __init__(
        self,
        tour: Dict[str, Any],
        bookings: Sequence[Dict[str, Any]],
        *,
        extra_fixed: Optional[Mapping[Tuple[str, str], str]] = None,
    ):
        self.devices = [d["device_id"] for d in tour["devices"]]
        self.initial_venue = {
            d["device_id"]: d["venue_id"] for d in tour["devices"]
        }
        self.distance = tour["distance"]
        self.bookings = list(bookings)
        self.nodes = 0
        # Booking-level fixed assignments: {booking_id: {screen_id: device}}.
        self.fixed: Dict[str, Dict[str, str]] = {
            b["booking_id"]: dict(b.get("fixed") or {}) for b in self.bookings
        }
        for (booking_id, screen_id), device_id in (extra_fixed or {}).items():
            self.fixed.setdefault(booking_id, {})[screen_id] = device_id
        self.timelines: Dict[str, List[Tuple[int, int, str]]] = {
            device: [] for device in self.devices
        }
        self.assignment: Dict[str, Dict[str, str]] = {
            b["booking_id"]: {} for b in self.bookings
        }

    def _extend_for(
        self,
        device: str,
        timeline: Sequence[Tuple[int, int, str]],
        start: int,
        end: int,
        venue: str,
    ) -> Optional[List[Tuple[int, int, str]]]:
        new_uses = list(timeline)
        new_uses.append((start, end, venue))
        new_uses.sort(key=lambda use: (use[0], use[1], use[2]))
        previous_venue = self.initial_venue[device]
        previous_end = 0
        for use_start, use_end, use_venue in new_uses:
            gap = use_start - previous_end
            travel = self.distance.get(previous_venue, {}).get(use_venue)
            if travel is None or travel > gap:
                return None
            previous_venue = use_venue
            previous_end = use_end
        return new_uses

    def _place(
        self, device: str, start: int, end: int, venue: str
    ) -> Optional[List[Tuple[int, int, str]]]:
        return self._extend_for(
            device, self.timelines[device], start, end, venue
        )

    # -- pinned uses -------------------------------------------------------

    def _install_fixed(self) -> None:
        pinned = [
            b for b in self.bookings if self.fixed.get(b["booking_id"])
        ]
        pinned.sort(key=lambda b: (b["start"], b["end"], b["booking_id"]))
        for booking in pinned:
            booking_id = booking["booking_id"]
            fixed = self.fixed[booking_id]
            screens = list(booking["screens"])
            unknown = set(fixed) - set(screens)
            if unknown:
                raise _Infeasible()
            if len(set(fixed.values())) != len(fixed):
                raise _Infeasible()
            for screen_id in screens:
                device = fixed.get(screen_id)
                if device is None:
                    continue
                if device not in self.timelines:
                    raise _Infeasible()
                extended = self._place(
                    device, booking["start"], booking["end"], booking["venue"]
                )
                if extended is None:
                    raise _Infeasible()
                self.timelines[device] = extended
                self.assignment[booking_id][screen_id] = device

    # -- recursive search ---------------------------------------------------

    def _candidates(
        self, booking: Dict[str, Any], used: Sequence[str]
    ) -> List[str]:
        venue = booking["venue"]
        start = booking["start"]
        end = booking["end"]
        result: List[str] = []
        for device in self.devices:
            if device in used:
                continue
            if self._place(device, start, end, venue) is not None:
                result.append(device)
        return result

    def solve(self) -> Optional[Dict[str, Dict[str, str]]]:
        try:
            self._install_fixed()
            remaining = [
                b for b in self.bookings
                if len(self.fixed.get(b["booking_id"], {})) < len(b["screens"])
            ]
            if not remaining:
                return {k: dict(v) for k, v in self.assignment.items()}
            self._dfs(remaining)
            return {k: dict(v) for k, v in self.assignment.items()}
        except (_Infeasible, _SearchLimit):
            return None

    def _dfs(self, remaining: List[Dict[str, Any]]) -> bool:
        self.nodes += 1
        if self.nodes > MAX_SEARCH_NODES:
            raise _SearchLimit()
        if not remaining:
            return True

        # Most-constrained first: the booking with the fewest legal device
        # combinations under the current timelines.
        chosen: Optional[Dict[str, Any]] = None
        chosen_candidates: List[str] = []
        chosen_need = 0
        chosen_count = 0
        for booking in remaining:
            fixed = self.fixed.get(booking["booking_id"], {})
            used = list(fixed.values())
            need = len(booking["screens"]) - len(fixed)
            candidates = self._candidates(booking, used)
            count = (
                _comb_count(len(candidates), need)
                if len(candidates) >= need else 0
            )
            if count == 0:
                raise _Infeasible()
            if chosen is None or count < chosen_count:
                chosen = booking
                chosen_candidates = candidates
                chosen_need = need
                chosen_count = count
        assert chosen is not None
        booking_id = chosen["booking_id"]
        fixed = self.fixed.get(booking_id, {})
        screens = [
            screen for screen in chosen["screens"] if screen not in fixed
        ]
        for combo in itertools.combinations(chosen_candidates, chosen_need):
            previous: List[Optional[List[Tuple[int, int, str]]]] = []
            ok = True
            for device, screen_id in zip(combo, screens):
                extended = self._place(
                    device, chosen["start"], chosen["end"], chosen["venue"]
                )
                if extended is None:  # pragma: no cover - candidates checked
                    ok = False
                    break
                previous.append(self.timelines[device])
                self.timelines[device] = extended
                self.assignment[booking_id][screen_id] = device
            if ok:
                rest = [
                    b for b in remaining if b["booking_id"] != booking_id
                ]
                if self._dfs(rest):
                    return True
                for screen_id in screens:
                    self.assignment[booking_id].pop(screen_id, None)
            for device, old in zip(combo, previous):
                self.timelines[device] = old
        return False


def find_assignment(
    tour: Dict[str, Any],
    bookings: Sequence[Dict[str, Any]],
    *,
    extra_fixed: Optional[Mapping[Tuple[str, str], str]] = None,
) -> Optional[Dict[str, Dict[str, str]]]:
    return _Solver(tour, bookings, extra_fixed=extra_fixed).solve()


# -------------------------------------------------------------------- store


class TourStore:
    """Persistence and scheduling for tour bookings, pickups and manifests."""

    def __init__(
        self,
        db_path: str | Path,
        projection: Optional[ProjectionStore] = None,
        meter: Optional[Meter] = None,
    ):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.projection = projection or ProjectionStore(db_path)
        self.meter = meter or self.projection.meter
        # Serializes booking/cancel/pickup in this process.  SQLite's
        # BEGIN IMMEDIATE plus busy_timeout gives the cross-process equivalent.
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
            conn.executescript(TOUR_SCHEMA)
            columns = {
                row["name"]
                for row in conn.execute(
                    "PRAGMA table_info(tour_bookings)"
                ).fetchall()
            }
            if "candidates_json" not in columns:  # migration from early schema
                conn.execute(
                    "ALTER TABLE tour_bookings ADD COLUMN "
                    "candidates_json TEXT NOT NULL DEFAULT '{}'"
                )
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

    def _one(self, conn: sqlite3.Connection, sql: str,
             params: Sequence[Any] = ()) -> Optional[Dict[str, Any]]:
        row = conn.execute(sql, params).fetchone()
        if row is None:
            return None
        self.meter.read("metadata", 1)
        return dict(row)

    def _all(self, conn: sqlite3.Connection, sql: str,
             params: Sequence[Any] = ()) -> List[Dict[str, Any]]:
        rows = conn.execute(sql, params).fetchall()
        self.meter.read("metadata", len(rows))
        return [dict(row) for row in rows]

    def _write(self, conn: sqlite3.Connection, sql: str,
               params: Sequence[Any] = ()) -> None:
        conn.execute(sql, params)
        self.meter.write("metadata", 1)

    # --------------------------------------------------------- registration

    def register_tour(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("JSON request body must be an object")
        venues = _venue_list(payload)
        devices = _device_list(
            pick(
                payload,
                "devices",
                "screen_devices",
                "hardware",
                "screens",
                "device_list",
            ),
            venues,
        )
        routes = _route_list(
            pick(payload, "routes", "edges", "travel", "route_list", "legs"),
            venues,
        )
        tour_id = pick(payload, "tour_id", "id", "tour", "name")
        if tour_id is None or tour_id == "":
            tour_id = "tour"
        else:
            tour_id = coerce_id(tour_id, "tour_id", ID_RE)

        canonical = json.dumps(
            {
                "tour_id": tour_id,
                "venues": venues,
                "routes": routes,
                "devices": devices,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )

        with self._lock:
            conn = self.connect()
            try:
                with self.transaction(conn, immediate=True):
                    existing = self._one(
                        conn, "SELECT * FROM tour_registration"
                    )
                    if existing is not None:
                        if existing["params_json"] == canonical:
                            return {
                                "tour": self._tour_dict(existing),
                                "created": False,
                            }
                        raise ConflictError(
                            "tour registration is already fixed; venues, "
                            "routes and devices cannot change during the tour"
                        )
                    now = utc_now()
                    self._write(
                        conn,
                        "INSERT INTO tour_registration(tour_id,venues_json,"
                        "routes_json,devices_json,params_json,created_at) "
                        "VALUES (?,?,?,?,?,?)",
                        (
                            tour_id,
                            json.dumps(venues, ensure_ascii=False),
                            json.dumps(routes, ensure_ascii=False),
                            json.dumps(devices, ensure_ascii=False),
                            canonical,
                            now,
                        ),
                    )
                    row = self._one(conn, "SELECT * FROM tour_registration")
                    assert row is not None
                    return {
                        "tour": self._tour_dict(row),
                        "created": True,
                    }
            finally:
                conn.close()

    def _tour_dict(self, row: Dict[str, Any]) -> Dict[str, Any]:
        venues = json.loads(row["venues_json"])
        routes = json.loads(row["routes_json"])
        devices = json.loads(row["devices_json"])
        distance = shortest_distances(venues, routes)
        return {
            "tour_id": row["tour_id"],
            "venues": venues,
            "venue_ids": list(venues),
            "routes": routes,
            "devices": devices,
            "device_ids": [d["device_id"] for d in devices],
            "distance": distance,
            "created_at": row["created_at"],
        }

    def get_tour(self) -> Dict[str, Any]:
        conn = self.connect()
        try:
            row = self._one(conn, "SELECT * FROM tour_registration")
            if row is None:
                raise NotFoundError("no tour has been registered")
            return self._tour_dict(row)
        finally:
            conn.close()

    def _require_tour(self, conn: sqlite3.Connection) -> Dict[str, Any]:
        row = self._one(conn, "SELECT * FROM tour_registration")
        if row is None:
            raise ConflictError(
                "no tour registration exists; register venues, routes and "
                "devices before booking"
            )
        return self._tour_dict(row)

    # ----------------------------------------------------------- booking rows

    @staticmethod
    def _booking_dict(
        row: Dict[str, Any],
        manifest: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, Any]:
        assignment = json.loads(row["assignment_json"] or "{}")
        candidates = json.loads(row.get("candidates_json") or "{}")
        screens = json.loads(row["screen_ids_json"])
        manifest = dict(manifest or {})
        screen_entries = []
        for screen_id in screens:
            available = list(candidates.get(screen_id, []))
            assigned = manifest.get(screen_id) or assignment.get(screen_id)
            if assigned is not None and assigned not in available:
                available.insert(0, assigned)
            screen_entries.append(
                {
                    "screen_id": screen_id,
                    "devices": available,
                    "device_ids": list(available),
                    "available": list(available),
                    "assigned_device": assigned,
                    "device_id": assigned,
                }
            )
        return {
            "booking_id": row["booking_id"],
            "acceptance_id": row["booking_id"],
            "ticket_id": row["booking_id"],
            "sheet_id": row["sheet_id"],
            "play_id": row["play_id"],
            "venue_id": row["venue_id"],
            "start": int(row["start_min"]),
            "end": int(row["end_min"]),
            "start_min": int(row["start_min"]),
            "end_min": int(row["end_min"]),
            "interval": {
                "start": int(row["start_min"]),
                "end": int(row["end_min"]),
            },
            "occupied_interval": [int(row["start_min"]), int(row["end_min"])],
            "window": [int(row["start_min"]), int(row["end_min"])],
            "devices_by_screen": {
                entry["screen_id"]: entry["devices"]
                for entry in screen_entries
            },
            "status": row["status"],
            "state": row["status"],
            "screen_ids": screens,
            "screens": screen_entries,
            "assignment": assignment if row["status"] != "cancelled" else {},
            "manifest": (
                manifest if row["status"] == "picked_up" else None
            ),
            "session_id": row["session_id"],
            "cancelled": row["status"] == "cancelled",
            "picked_up": row["status"] == "picked_up",
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def _manifest_for(
        self, conn: sqlite3.Connection, booking_id: str
    ) -> Dict[str, str]:
        rows = self._all(
            conn,
            "SELECT screen_id,device_id FROM tour_manifests "
            "WHERE booking_id=? ORDER BY screen_id",
            (booking_id,),
        )
        return {row["screen_id"]: row["device_id"] for row in rows}

    def _booking_response(
        self, conn: sqlite3.Connection, row: Dict[str, Any]
    ) -> Dict[str, Any]:
        manifest = (
            self._manifest_for(conn, row["booking_id"])
            if row["status"] == "picked_up" else None
        )
        return self._booking_dict(row, manifest)

    def _active_slots(
        self,
        conn: sqlite3.Connection,
        *,
        include: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        rows = self._all(
            conn,
            "SELECT * FROM tour_bookings WHERE status IN "
            "('booked','picked_up') ORDER BY start_min,end_min,booking_id",
        )
        if include is not None:
            rows.append(include)
        result: List[Dict[str, Any]] = []
        for row in rows:
            fixed = None
            if row.get("status") == "picked_up":
                fixed = self._manifest_for(conn, row["booking_id"])
            result.append(
                {
                    "booking_id": row["booking_id"],
                    "venue": row["venue_id"],
                    "start": int(row["start_min"]),
                    "end": int(row["end_min"]),
                    "screens": json.loads(row["screen_ids_json"]),
                    "fixed": fixed,
                }
            )
        return result

    def booking_by_id_row(
        self, conn: sqlite3.Connection, booking_id: str
    ) -> Optional[Dict[str, Any]]:
        return self._one(
            conn,
            "SELECT * FROM tour_bookings WHERE booking_id=?",
            (booking_id,),
        )

    def get_booking(self, booking_id: str) -> Dict[str, Any]:
        booking_id = coerce_id(booking_id, "booking_id", ID_RE)
        conn = self.connect()
        try:
            row = self.booking_by_id_row(conn, booking_id)
            if row is None:
                raise NotFoundError(f"booking {booking_id!r} not found")
            return self._booking_response(conn, row)
        finally:
            conn.close()

    def list_bookings(
        self,
        venue: Optional[str] = None,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        conn = self.connect()
        try:
            sql = "SELECT * FROM tour_bookings"
            clauses: List[str] = []
            params: List[Any] = []
            if venue is not None:
                venue = coerce_id(venue, "venue_id", ID_RE)
                clauses.append("venue_id=?")
                params.append(venue)
            if status is not None:
                if status not in ("booked", "picked_up", "cancelled"):
                    raise ValidationError(
                        "status must be booked, picked_up or cancelled"
                    )
                clauses.append("status=?")
                params.append(status)
            if clauses:
                sql += " WHERE " + " AND ".join(clauses)
            sql += " ORDER BY start_min,end_min,booking_id"
            rows = self._all(conn, sql, params)
            return [self._booking_response(conn, row) for row in rows]
        finally:
            conn.close()

    # -------------------------------------------------------------- booking

    def book(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValidationError("JSON request body must be an object")

        booking_id = pick(
            payload, "booking_id", "acceptance_id", "id", "booking_no"
        )
        if booking_id is None or booking_id == "":
            booking_id = new_booking_id()
        else:
            booking_id = coerce_id(booking_id, "booking_id", ID_RE)
        sheet_id = pick(
            payload, "sheet_id", "cue_sheet_id", "sheet", "cue_sheet"
        )
        if not sheet_id:
            raise ValidationError("sheet_id is required")
        sheet_id = coerce_id(sheet_id, "sheet_id", ID_RE)
        venue_id = pick(payload, "venue_id", "venue", "at_venue", "location")
        if venue_id is None:
            raise ValidationError("venue_id is required")
        venue_id = coerce_id(venue_id, "venue_id", ID_RE)
        start, end = _interval(payload)

        canonical = json.dumps(
            {
                "sheet_id": sheet_id,
                "venue_id": venue_id,
                "start": start,
                "end": end,
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        sheet = self.projection.get_sheet(sheet_id)
        screens = list(sheet["screen_ids"])

        with self._lock:
            conn = self.connect()
            try:
                with self.transaction(conn, immediate=True):
                    tour = self._require_tour(conn)
                    if venue_id not in tour["venues"]:
                        raise ValidationError(
                            f"venue {venue_id!r} is not part of the "
                            "registered tour"
                        )
                    existing = self.booking_by_id_row(conn, booking_id)
                    if existing is not None:
                        if existing["params_json"] == canonical:
                            # A cancelled booking is kept as a tombstone;
                            # identical resends report it as still cancelled.
                            return {
                                "booking": self._booking_response(
                                    conn, existing
                                ),
                                "created": False,
                            }
                        raise ConflictError(
                            f"booking_id {booking_id!r} was already used "
                            "with different parameters"
                        )

                    candidate_slot = {
                        "booking_id": booking_id,
                        "venue_id": venue_id,
                        "start_min": start,
                        "end_min": end,
                        "screen_ids_json": json.dumps(
                            screens, ensure_ascii=False
                        ),
                        "status": "booked",
                        "fixed": None,
                    }
                    slots = self._active_slots(
                        conn, include=candidate_slot
                    )
                    assignment = find_assignment(tour, slots)
                    if assignment is None:
                        raise ConflictError(
                            "booking rejected: no assignment of tour devices "
                            "can serve all active bookings with the required "
                            "venue stays and travel times"
                        )
                    chosen = assignment.get(booking_id, {})
                    if len(chosen) != len(screens):
                        raise ConflictError(
                            "booking rejected: not enough usable devices for "
                            "every screen of this show"
                        )

                    candidates = self._screen_candidates(
                        tour, slots, booking_id, screens, chosen
                    )
                    now = utc_now()
                    self._write(
                        conn,
                        "INSERT INTO tour_bookings(booking_id,sheet_id,"
                        "play_id,venue_id,start_min,end_min,screen_ids_json,"
                        "status,assignment_json,candidates_json,params_json,"
                        "session_id,picked_at,created_at,updated_at) "
                        "VALUES (?,?,?,?,?,?,?,'booked',?,?,?,NULL,NULL,?,?)",
                        (
                            booking_id,
                            sheet_id,
                            sheet["play_id"],
                            venue_id,
                            start,
                            end,
                            json.dumps(screens, ensure_ascii=False),
                            json.dumps(chosen, ensure_ascii=False),
                            json.dumps(candidates, ensure_ascii=False),
                            canonical,
                            now,
                            now,
                        ),
                    )
                    # Un-picked bookings may be re-assigned.  Persist one
                    # current witness per booked show; picked-up manifests
                    # are immutable and never rewritten.
                    for other, other_assignment in assignment.items():
                        if other == booking_id:
                            continue
                        other_row = self.booking_by_id_row(conn, other)
                        if other_row is None:
                            continue
                        if other_row["status"] != "booked":
                            continue
                        if other_assignment != json.loads(
                            other_row["assignment_json"] or "{}"
                        ):
                            self._write(
                                conn,
                                "UPDATE tour_bookings SET assignment_json=?,"
                                "updated_at=? WHERE booking_id=? AND "
                                "status='booked'",
                                (
                                    json.dumps(
                                        other_assignment, ensure_ascii=False
                                    ),
                                    now,
                                    other,
                                ),
                            )
                    row = self.booking_by_id_row(conn, booking_id)
                    assert row is not None
                    return {
                        "booking": self._booking_response(conn, row),
                        "created": True,
                    }
            finally:
                conn.close()

    def _screen_candidates(
        self,
        tour: Dict[str, Any],
        slots: Sequence[Dict[str, Any]],
        booking_id: str,
        screens: Sequence[str],
        base_assignment: Mapping[str, Mapping[str, str]],
    ) -> Dict[str, List[str]]:
        """Per screen, devices usable in *some* complete schedule.

        A device is listed only when pinning that screen to it still leaves
        every active booking schedulable.  The base witness is always
        available, so the list is never empty.  Lists are per screen: not
        every cross-product of choices is jointly feasible, which pickup
        re-checks against the whole tour.
        """
        result: Dict[str, List[str]] = {}
        for screen_id in screens:
            candidates: List[str] = []
            witness = base_assignment.get(booking_id, {}).get(screen_id)
            if witness is not None:
                candidates.append(witness)
            for device in tour["device_ids"]:
                if device in candidates:
                    continue
                if find_assignment(
                    tour,
                    slots,
                    extra_fixed={(booking_id, screen_id): device},
                ) is not None:
                    candidates.append(device)
            result[screen_id] = candidates
        return result

    # --------------------------------------------------------------- cancel

    def cancel_booking(self, booking_id: str) -> Dict[str, Any]:
        booking_id = coerce_id(booking_id, "booking_id", ID_RE)
        with self._lock:
            conn = self.connect()
            try:
                with self.transaction(conn, immediate=True):
                    row = self.booking_by_id_row(conn, booking_id)
                    if row is None:
                        raise NotFoundError(
                            f"booking {booking_id!r} not found"
                        )
                    if row["status"] == "picked_up":
                        raise ConflictError(
                            f"booking {booking_id!r} has already been picked "
                            "up and its handoff manifest is fixed; it cannot "
                            "be cancelled"
                        )
                    if row["status"] != "cancelled":
                        now = utc_now()
                        self._write(
                            conn,
                            "UPDATE tour_bookings SET status='cancelled',"
                            "assignment_json='{}',candidates_json='{}',"
                            "updated_at=? WHERE booking_id=?",
                            (now, booking_id),
                        )
                        row = self.booking_by_id_row(conn, booking_id)
                        assert row is not None
                    return {
                        "booking": self._booking_response(conn, row),
                        "cancelled": True,
                    }
            finally:
                conn.close()

    # --------------------------------------------------------------- pickup

    def pickup_booking(
        self,
        booking_id: str,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        booking_id = coerce_id(booking_id, "booking_id", ID_RE)
        payload = payload or {}
        if not isinstance(payload, dict):
            raise ValidationError("JSON request body must be an object")
        requested_session = pick(
            payload, "session_id", "show_session_id", "projection_session_id"
        )
        if requested_session is not None and requested_session != "":
            requested_session = coerce_id(
                requested_session, "session_id", ID_RE
            )
        else:
            requested_session = None

        # Hold both locks: the tour lock serializes bookings/cancels/pickups,
        # the projection control lock serializes opening sessions directly.
        with self._lock, self.projection._control_lock:
            conn = self.connect()
            try:
                with self.transaction(conn, immediate=True):
                    row = self.booking_by_id_row(conn, booking_id)
                    if row is None:
                        raise NotFoundError(
                            f"booking {booking_id!r} not found"
                        )
                    if row["status"] == "cancelled":
                        raise ConflictError(
                            f"booking {booking_id!r} is cancelled and cannot "
                            "be picked up"
                        )
                    if row["status"] == "picked_up":
                        session, frame = self._session_and_frame(
                            conn, row["session_id"]
                        )
                        return self._pickup_payload(
                            row,
                            self._manifest_for(conn, booking_id),
                            session,
                            frame,
                            created=False,
                        )

                    tour = self._require_tour(conn)
                    screens = json.loads(row["screen_ids_json"])
                    slots = self._active_slots(conn)
                    assignment = find_assignment(tour, slots)
                    if assignment is None:
                        raise ConflictError(
                            "pickup rejected: no device assignment can "
                            "serve this booking together with every other "
                            "active booking"
                        )
                    chosen = assignment.get(booking_id)
                    if not chosen or len(chosen) != len(screens):
                        raise ConflictError(
                            "pickup rejected: no complete device assignment "
                            "for this booking"
                        )

                    session_id = requested_session or new_pickup_session_id()
                    if self.projection._get_session_row(
                        conn, session_id
                    ) is not None:
                        raise ConflictError(
                            f"projection session {session_id!r} already "
                            "exists; choose another session id for this "
                            "pickup"
                        )
                    sheet = self.projection._load_sheet(conn, row["sheet_id"])
                    if sheet["play_id"] != row["play_id"]:
                        raise ConflictError(
                            "booking sheet no longer belongs to the booked "
                            "play"
                        )
                    opened = self.projection.open_session_in_transaction(
                        conn,
                        sheet,
                        session_id=session_id,
                        title=booking_id,
                        open_request_id=booking_id,
                    )
                    if not opened["created"]:  # pragma: no cover - guarded
                        raise ConflictError(
                            f"projection session {session_id!r} already "
                            "exists"
                        )

                    now = utc_now()
                    for screen_id in screens:
                        self._write(
                            conn,
                            "INSERT INTO tour_manifests(booking_id,screen_id,"
                            "device_id,session_id,created_at) "
                            "VALUES (?,?,?,?,?)",
                            (
                                booking_id,
                                screen_id,
                                chosen[screen_id],
                                session_id,
                                now,
                            ),
                        )
                    self._write(
                        conn,
                        "UPDATE tour_bookings SET status='picked_up',"
                        "assignment_json=?,session_id=?,picked_at=?,"
                        "updated_at=? WHERE booking_id=?",
                        (
                            json.dumps(chosen, ensure_ascii=False),
                            session_id,
                            now,
                            now,
                            booking_id,
                        ),
                    )
                    row = self.booking_by_id_row(conn, booking_id)
                    assert row is not None
                    session, frame = self._session_and_frame(
                        conn, session_id
                    )
                    return self._pickup_payload(
                        row, chosen, session, frame, created=True
                    )
            finally:
                conn.close()

    def _session_and_frame(
        self, conn: sqlite3.Connection, session_id: str
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        session_row = self.projection._get_session_row(conn, session_id)
        if session_row is None:
            raise NotFoundError(
                f"projection session {session_id!r} not found"
            )
        frame_row = self.projection._one(
            conn,
            "SELECT * FROM frames WHERE session_id=? AND frame_seq=1",
            (session_id,),
        )
        if frame_row is None:  # pragma: no cover - invariant
            raise NotFoundError(
                f"projection session {session_id!r} has no opening frame"
            )
        frame = self.projection._frame_dict(conn, frame_row, [])
        return self.projection.session_dict(session_row), frame

    def _pickup_payload(
        self,
        row: Dict[str, Any],
        manifest: Mapping[str, str],
        session: Dict[str, Any],
        frame: Dict[str, Any],
        *,
        created: bool,
    ) -> Dict[str, Any]:
        booking = self._booking_dict(row, manifest)
        screens = [
            {
                "screen_id": screen_id,
                "device_id": manifest[screen_id],
                "session_id": session["session_id"],
            }
            for screen_id in json.loads(row["screen_ids_json"])
        ]
        booking["screens"] = screens
        return {
            "booking": booking,
            "pickup": {
                "booking_id": row["booking_id"],
                "session_id": session["session_id"],
                "venue_id": row["venue_id"],
                "start": int(row["start_min"]),
                "end": int(row["end_min"]),
                "screens": screens,
                "devices": dict(manifest),
                "manifest": dict(manifest),
                "session": session,
                "frame": frame,
            },
            "session_id": session["session_id"],
            "session": session,
            "frame": frame,
            "screens": screens,
            "devices": dict(manifest),
            "manifest": dict(manifest),
            "created": created,
        }
