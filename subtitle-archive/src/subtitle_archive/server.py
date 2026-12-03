"""HTTP JSON API for the theater subtitle archive."""

from __future__ import annotations

import json
import logging
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlparse

from .errors import ArchiveError
from .finance import FinanceStore
from .meter import Meter
from .projection import MAX_FRAME_PAGE, ProjectionStore
from .store import MAX_PAGE_SIZE, ArchiveStore
from .tour import TourStore

LOG = logging.getLogger("subtitle_archive.http")
MAX_BODY_BYTES = 512 * 1024 * 1024


class ArchiveHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: Tuple[str, int],
        store: ArchiveStore,
        projection: Optional[ProjectionStore] = None,
        tour: Optional[TourStore] = None,
        finance: Optional[FinanceStore] = None,
    ):
        super().__init__(address, ArchiveHandler)
        self.store = store
        self.projection = projection or ProjectionStore(
            store.db_path, meter=store.meter
        )
        self.tour = tour or TourStore(
            store.db_path, projection=self.projection, meter=store.meter
        )
        self.finance = finance or FinanceStore(store.db_path, meter=store.meter)


class ArchiveHandler(BaseHTTPRequestHandler):
    server_version = "SubtitleArchive/1.1"
    protocol_version = "HTTP/1.1"

    @property
    def store(self) -> ArchiveStore:
        return self.server.store  # type: ignore[attr-defined]

    @property
    def projection(self) -> ProjectionStore:
        return self.server.projection  # type: ignore[attr-defined]

    @property
    def tour(self) -> TourStore:
        return self.server.tour  # type: ignore[attr-defined]

    @property
    def finance(self) -> FinanceStore:
        return self.server.finance  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        LOG.info("%s - %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------ responses

    def send_json(
        self,
        status: int,
        payload: Dict[str, Any],
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error_json(self, exc: Exception) -> None:
        if isinstance(exc, ArchiveError):
            status = exc.status_code
            code = type(exc).__name__
            message = str(exc)
        elif isinstance(exc, (ValueError, json.JSONDecodeError)):
            status = HTTPStatus.BAD_REQUEST
            code = "BadRequest"
            message = str(exc)
        else:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            code = "InternalError"
            message = "internal server error"
            LOG.exception("unhandled request error")
        self.send_json(status, {"error": {"code": code, "message": message}})

    def read_json_body(self) -> Dict[str, Any]:
        length_header = self.headers.get("Content-Length", "0")
        try:
            length = int(length_header)
        except ValueError:
            raise ValueError("invalid Content-Length")
        if length < 0:
            raise ValueError("invalid Content-Length")
        if length > MAX_BODY_BYTES:
            raise ArchiveError("request body is too large")
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise ValueError("request body must be UTF-8 JSON") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object")
        return data

    def enrich_control_headers(self, parts: list[str], body: Dict[str, Any]) -> None:
        """Allow control version / request id to travel in headers too."""
        is_control = (
            (
                len(parts) == 4
                and parts[0] == "sessions"
                and parts[2] in ("clock", "switch")
            )
            or (
                len(parts) == 3
                and parts[0] == "sessions"
                and parts[2] in (
                    "reservations", "advance", "jump", "schedule", "reserve", "switch"
                )
            )
        )
        if not is_control:
            return
        if not any(
            body.get(name) is not None
            for name in ("control_version", "control_revision", "base_control_version", "control_seq")
        ):
            header_version = self.headers.get("X-Control-Version")
            if header_version is not None:
                body["control_version"] = header_version
        if not any(
            body.get(name) is not None
            for name in ("request_id", "request_no", "request_seq", "request_number")
        ):
            header_request = self.headers.get("X-Request-Id")
            if header_request is not None:
                body["request_id"] = header_request

    @staticmethod
    def query_one(query: Dict[str, list[str]], name: str) -> Optional[str]:
        values = query.get(name)
        if not values:
            return None
        return values[0]

    @staticmethod
    def parse_int(value: Optional[str], name: str, default: Optional[int] = None,
                  minimum: Optional[int] = None, maximum: Optional[int] = None
                  ) -> Optional[int]:
        if value is None or value == "":
            return default
        try:
            result = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"query parameter {name} must be an integer") from exc
        if minimum is not None and result < minimum:
            raise ValueError(f"query parameter {name} must be >= {minimum}")
        if maximum is not None and result > maximum:
            raise ValueError(f"query parameter {name} must be <= {maximum}")
        return result

    # -------------------------------------------------------------- routing

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET,POST,OPTIONS")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            parts = [unquote(part) for part in parsed.path.split("/") if part != ""]
            if parts and parts[0] == "projection":
                # Optional unified prefix, e.g. /projection/sessions/...
                parts = parts[1:]
            query = parse_qs(parsed.query, keep_blank_values=True)
            self.route_get(parts, query)
        except Exception as exc:  # noqa: BLE001 - convert all API errors
            self.send_error_json(exc)

    def do_POST(self) -> None:  # noqa: N802
        try:
            parsed = urlparse(self.path)
            parts = [unquote(part) for part in parsed.path.split("/") if part != ""]
            if parts and parts[0] == "projection":
                parts = parts[1:]
            query = parse_qs(parsed.query, keep_blank_values=True)
            body = self.read_json_body()
            self.enrich_control_headers(parts, body)
            self.route_post(parts, query, body)
        except Exception as exc:  # noqa: BLE001 - convert all API errors
            self.send_error_json(exc)

    def route_get(self, parts: list[str], query: Dict[str, list[str]]) -> None:
        if parts == ["health"]:
            self.send_json(200, {"ok": True, "service": "subtitle-archive"})
            return

        if parts == ["admin", "metrics"]:
            self.send_json(200, {"counts": self.store.record_counts()})
            return

        if parts == ["plays"]:
            self.send_json(200, {"plays": self.store.list_plays()})
            return

        if len(parts) == 2 and parts[0] == "plays":
            play_id = parts[1]
            self.send_json(200, {"play": self.store.get_play(play_id)})
            return

        if len(parts) == 3 and parts[0] == "plays" and parts[2] == "versions":
            play_id = parts[1]
            self.send_json(200, {"versions": self.store.list_versions(play_id)})
            return

        if (
            len(parts) == 4
            and parts[0] == "plays"
            and parts[2] == "versions"
        ):
            play_id, version_text = parts[1], parts[3]
            version = self.parse_int(version_text, "version", minimum=1)
            assert version is not None
            self.send_json(
                200,
                {"version": self.store.get_version(play_id, version)},
            )
            return

        if (
            len(parts) == 6
            and parts[0] == "plays"
            and parts[2] == "versions"
            and parts[4] == "lines"
        ):
            play_id, version_text, line_text = parts[1], parts[3], parts[5]
            version = self.parse_int(version_text, "version", minimum=1)
            line = self.parse_int(line_text, "line", minimum=1)
            assert version is not None and line is not None
            self.send_json(
                200,
                {"line": self.store.get_line(play_id, version, line)},
            )
            return

        if (
            len(parts) == 5
            and parts[0] == "plays"
            and parts[2] == "versions"
            and parts[4] == "search"
        ):
            self.handle_search(parts[1], parts[3], query)
            return

        if len(parts) == 3 and parts[0] == "plays" and parts[2] == "corrections":
            self.send_json(
                200,
                {"corrections": self.store.list_corrections(parts[1])},
            )
            return

        if len(parts) == 2 and parts[0] == "corrections":
            self.send_json(200, {"correction": self.store.get_correction(parts[1])})
            return

        # --------------------------------------------------- tour scheduling
        if parts == ["tour"]:
            self.send_json(200, {"tour": self.tour.get_tour()})
            return

        if parts == ["tour", "registration"]:
            self.send_json(200, {"tour": self.tour.get_tour()})
            return

        if parts == ["bookings"] or parts == ["tour", "bookings"]:
            venue = self.query_one(query, "venue") or self.query_one(
                query, "venue_id"
            )
            status = self.query_one(query, "status") or self.query_one(
                query, "state"
            )
            self.send_json(
                200,
                {
                    "bookings": self.tour.list_bookings(
                        venue=venue, status=status
                    )
                },
            )
            return

        if (
            len(parts) == 2
            and parts[0] == "bookings"
        ) or (
            len(parts) == 3
            and parts[0] == "tour"
            and parts[1] == "bookings"
        ):
            self.send_json(
                200, {"booking": self.tour.get_booking(parts[-1])}
            )
            return

        if (
            len(parts) == 3
            and parts[0] == "bookings"
            and parts[2] in (
                "status", "pickup", "handoff", "manifest", "cancel",
                "assignment",
            )
        ):
            self.send_json(
                200, {"booking": self.tour.get_booking(parts[1])}
            )
            return

        # ------------------------------------------------- projection feature
        if parts == ["cue-sheets"]:
            self.send_json(200, {"sheets": self.projection.list_sheets()})
            return

        if len(parts) == 2 and parts[0] == "cue-sheets":
            self.send_json(200, {"sheet": self.projection.get_sheet(parts[1])})
            return

        if parts == ["sessions"]:
            self.send_json(200, {"sessions": self.projection.list_sessions()})
            return

        if len(parts) == 2 and parts[0] == "sessions":
            self.send_json(200, {"session": self.projection.get_session(parts[1])})
            return

        if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "frames":
            self.handle_frame_page(parts[1], query, screen_id=None)
            return

        if (
            len(parts) == 4
            and parts[0] == "sessions"
            and parts[2] == "frames"
            and parts[3] == "current"
        ):
            self.send_json(200, self.projection.current_frame(parts[1]))
            return

        if (
            len(parts) == 4
            and parts[0] == "sessions"
            and parts[2] == "frames"
        ):
            seq = self.parse_int(parts[3], "frame_seq", minimum=1)
            assert seq is not None
            self.send_json(
                200, {"frame": self.projection.get_frame(parts[1], seq)}
            )
            return

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] == "confirmations"
        ):
            self.send_json(
                200,
                {"confirmations": self.projection.list_confirmations(parts[1])},
            )
            return

        if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "requests":
            self.send_json(
                200, {"requests": self.projection.list_requests(parts[1])}
            )
            return

        if (
            len(parts) == 5
            and parts[0] == "sessions"
            and parts[2] in ("screens", "screen")
            and parts[4] == "current"
        ):
            self.send_json(
                200, self.projection.screen_current(parts[1], parts[3])
            )
            return

        if (
            len(parts) == 5
            and parts[0] == "sessions"
            and parts[2] in ("screens", "screen")
            and parts[4] == "frames"
        ):
            self.handle_frame_page(parts[1], query, screen_id=parts[3])
            return

        if self._route_finance_get(parts):
            return

        self.send_json(
            HTTPStatus.NOT_FOUND,
            {"error": {"code": "NotFound", "message": f"unknown path: /{'/'.join(parts)}"}},
        )

    def _route_finance_get(self, parts: list[str]) -> bool:
        # ------------------------------------------------------ finance reads
        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("royalty-contract", "finance-contract", "contract")
        ):
            self.send_json(200, self.finance.get_contract(parts[1]))
            return True

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("royalty-bills", "bills")
        ):
            self.send_json(200, self.finance.list_bills(parts[1]))
            return True

        if (
            len(parts) == 4
            and parts[0] == "sessions"
            and parts[2] in ("royalty-bills", "bills")
        ):
            self.send_json(
                200, self.finance.get_bill(parts[1], parts[3])
            )
            return True

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("payments", "payment-instructions")
        ):
            self.send_json(200, self.finance.list_payments(parts[1]))
            return True

        if (
            len(parts) == 4
            and parts[0] == "sessions"
            and parts[2] in ("payments", "payment-instructions")
        ):
            self.send_json(
                200, self.finance.get_payment(parts[1], parts[3])
            )
            return True

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("refunds", "refund-vouchers")
        ):
            self.send_json(200, self.finance.list_refunds(parts[1]))
            return True

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in (
                "reconciliation", "finance", "royalty", "royalty-summary",
                "payment-reconciliation",
            )
        ):
            self.send_json(200, self.finance.reconciliation(parts[1]))
            return True

        # Top-level finance aliases: /finance/sessions/{id}/...
        if len(parts) >= 3 and parts[0] == "finance" and parts[1] == "sessions":
            sub = parts[2:]
            if len(sub) == 2 and sub[1] in (
                "royalty-contract", "finance-contract", "contract",
            ):
                self.send_json(200, self.finance.get_contract(sub[0]))
                return True
            if len(sub) == 2 and sub[1] in ("royalty-bills", "bills"):
                self.send_json(200, self.finance.list_bills(sub[0]))
                return True
            if len(sub) == 3 and sub[1] in ("royalty-bills", "bills"):
                self.send_json(200, self.finance.get_bill(sub[0], sub[2]))
                return True
            if len(sub) == 2 and sub[1] in ("payments", "payment-instructions"):
                self.send_json(200, self.finance.list_payments(sub[0]))
                return True
            if len(sub) == 3 and sub[1] in ("payments", "payment-instructions"):
                self.send_json(200, self.finance.get_payment(sub[0], sub[2]))
                return True
            if len(sub) == 2 and sub[1] in ("refunds", "refund-vouchers"):
                self.send_json(200, self.finance.list_refunds(sub[0]))
                return True
            if len(sub) == 2 and sub[1] in (
                "reconciliation", "finance", "royalty", "royalty-summary",
                "payment-reconciliation",
            ):
                self.send_json(200, self.finance.reconciliation(sub[0]))
                return True
        return False

    def route_post(
        self,
        parts: list[str],
        query: Dict[str, list[str]],
        body: Dict[str, Any],
    ) -> None:
        if parts == ["admin", "metrics", "reset"]:
            self.send_json(200, {"counts": self.store.reset_counts()})
            return

        if parts == ["plays"]:
            result = self.store.import_play(
                play_id=body.get("play_id"),
                title=body.get("title"),
                text=body.get("text"),
                lines=body.get("lines"),
            )
            version = self.store.get_version(result["play_id"], 1)
            self.send_json(
                HTTPStatus.CREATED,
                {"play": result, "version": version},
            )
            return

        if (
            len(parts) == 3
            and parts[0] == "plays"
            and parts[2] == "corrections"
        ):
            self.handle_stage_correction(parts[1], body)
            return

        if (
            len(parts) == 4
            and parts[0] == "plays"
            and parts[2] == "citations"
            and parts[3] == "verify"
        ):
            self.handle_verify_citation(parts[1], body)
            return

        if (
            len(parts) == 4
            and parts[0] == "plays"
            and parts[2] == "corrections"
            and parts[3] == "verify-citation"
        ):
            # Compatibility-friendly nested verification path.
            self.handle_verify_citation(parts[1], body)
            return

        if (
            len(parts) == 3
            and parts[0] == "corrections"
            and parts[2] == "publish"
        ):
            self.handle_publish(parts[1])
            return

        if (
            len(parts) == 3
            and parts[0] == "corrections"
            and parts[2] == "cancel"
        ):
            self.send_json(
                200,
                {"correction": self.store.cancel_correction(parts[1])},
            )
            return

        if (
            len(parts) == 5
            and parts[0] == "plays"
            and parts[2] == "corrections"
            and parts[4] == "publish"
        ):
            self.handle_publish(parts[3])
            return

        if (
            len(parts) == 5
            and parts[0] == "plays"
            and parts[2] == "corrections"
            and parts[4] == "cancel"
        ):
            self.send_json(
                200,
                {"correction": self.store.cancel_correction(parts[3])},
            )
            return

        # --------------------------------------------------- tour scheduling
        if parts in (
            ["tour"], ["tour", "registration"], ["tour", "register"],
            ["tour", "setup"], ["tours"],
        ):
            registered = self.tour.register_tour(body)
            status = (
                HTTPStatus.CREATED if registered["created"] else HTTPStatus.OK
            )
            self.send_json(
                status,
                {
                    "tour": registered["tour"],
                    "created": registered["created"],
                },
            )
            return

        if parts == ["bookings"] or parts == ["tour", "bookings"]:
            booked = self.tour.book(body)
            status = (
                HTTPStatus.CREATED if booked["created"] else HTTPStatus.OK
            )
            self.send_json(
                status,
                {"booking": booked["booking"], "created": booked["created"]},
            )
            return

        if (
            len(parts) == 3
            and parts[0] == "bookings"
            and parts[2] in ("cancel", "cancellation")
        ) or (
            len(parts) == 4
            and parts[0] == "tour"
            and parts[1] == "bookings"
            and parts[3] in ("cancel", "cancellation")
        ):
            booking_id = parts[1] if len(parts) == 3 else parts[2]
            cancelled = self.tour.cancel_booking(booking_id)
            self.send_json(200, cancelled)
            return

        if (
            len(parts) == 3
            and parts[0] == "bookings"
            and parts[2] in ("pickup", "handoff", "open", "open-session",
                             "issue", "dispatch", "accept", "deploy")
        ) or (
            len(parts) == 4
            and parts[0] == "tour"
            and parts[1] == "bookings"
            and parts[3] in ("pickup", "handoff", "open", "open-session",
                             "issue", "dispatch", "accept", "deploy")
        ):
            booking_id = parts[1] if len(parts) == 3 else parts[2]
            picked = self.tour.pickup_booking(booking_id, body)
            status = (
                HTTPStatus.CREATED if picked["created"] else HTTPStatus.OK
            )
            self.send_json(status, picked)
            return

        # ------------------------------------------------- projection feature
        if parts == ["cue-sheets"]:
            sheet = self.projection.register_sheet(body)
            self.send_json(HTTPStatus.CREATED, {"sheet": sheet})
            return

        if len(parts) == 3 and parts[0] == "plays" and parts[2] == "cue-sheets":
            path_play = parts[1]
            body_play = body.get("play_id")
            if body_play is not None and str(body_play) != path_play:
                raise ValueError("play_id in body does not match the URL play_id")
            body["play_id"] = path_play
            sheet = self.projection.register_sheet(body)
            self.send_json(HTTPStatus.CREATED, {"sheet": sheet})
            return

        if parts == ["sessions"]:
            opened = self.projection.open_session(body)
            status = HTTPStatus.CREATED if opened["created"] else HTTPStatus.OK
            self.send_json(
                status,
                {
                    "session": opened["session"],
                    "frame": opened["frame"],
                    "created": opened["created"],
                },
            )
            return

        if (
            len(parts) == 4
            and parts[0] == "sessions"
            and parts[2] == "clock"
            and parts[3] in ("advance", "jump")
        ):
            payload, replayed = self.projection.apply_control(
                parts[1], parts[3], body
            )
            extra = {"X-Idempotent-Replay": "1"} if replayed else None
            self.send_json(200, payload, extra_headers=extra)
            return

        if (
            len(parts) == 4
            and parts[0] == "sessions"
            and parts[2] == "switch"
            and parts[3] == "reserve"
        ):
            payload, replayed = self.projection.apply_control(
                parts[1], "reserve", body
            )
            extra = {"X-Idempotent-Replay": "1"} if replayed else None
            self.send_json(200, payload, extra_headers=extra)
            return

        if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "reservations":
            payload, replayed = self.projection.apply_control(
                parts[1], "reserve", body
            )
            extra = {"X-Idempotent-Replay": "1"} if replayed else None
            self.send_json(200, payload, extra_headers=extra)
            return

        # Short-form control aliases: /sessions/{id}/advance|jump|schedule|reserve
        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("advance", "jump")
        ):
            payload, replayed = self.projection.apply_control(
                parts[1], parts[2], body
            )
            extra = {"X-Idempotent-Replay": "1"} if replayed else None
            self.send_json(200, payload, extra_headers=extra)
            return

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("schedule", "reserve", "switch")
        ):
            payload, replayed = self.projection.apply_control(
                parts[1], "reserve", body
            )
            extra = {"X-Idempotent-Replay": "1"} if replayed else None
            self.send_json(200, payload, extra_headers=extra)
            return

        if (
            len(parts) == 5
            and parts[0] == "sessions"
            and parts[2] == "frames"
            and parts[4] in ("confirm", "confirmations")
        ):
            screen_id = body.get("screen_id") or body.get("screen")
            result = self.projection.confirm_frame(parts[1], screen_id, parts[3])
            self.send_json(
                HTTPStatus.CREATED if result["created"] else HTTPStatus.OK,
                {"confirmation": result},
            )
            return

        if (
            len(parts) == 5
            and parts[0] == "sessions"
            and parts[2] in ("screens", "screen")
            and parts[4] == "confirmations"
        ):
            result = self.projection.confirm_frame(
                parts[1], parts[3], body.get("frame_seq", body.get("frame"))
            )
            self.send_json(
                HTTPStatus.CREATED if result["created"] else HTTPStatus.OK,
                {"confirmation": result},
            )
            return

        if len(parts) == 3 and parts[0] == "sessions" and parts[2] == "confirmations":
            screen_id = body.get("screen_id") or body.get("screen")
            frame_seq = body.get("frame_seq", body.get("frame", body.get("frame_no")))
            result = self.projection.confirm_frame(parts[1], screen_id, frame_seq)
            self.send_json(
                HTTPStatus.CREATED if result["created"] else HTTPStatus.OK,
                {"confirmation": result},
            )
            return

        if self._route_finance_post(parts, body):
            return

        self.send_json(
            HTTPStatus.NOT_FOUND,
            {"error": {"code": "NotFound", "message": f"unknown path: /{'/'.join(parts)}"}},
        )

    def _finance_response(
        self,
        payload: Dict[str, Any],
        replayed: bool,
        *,
        created_flag: Optional[str] = None,
    ) -> None:
        created = True
        if created_flag is not None:
            created = bool(payload.get(created_flag, False))
        status = HTTPStatus.OK if (replayed or not created) else HTTPStatus.CREATED
        extra = {"X-Idempotent-Replay": "1"} if replayed else None
        self.send_json(status, payload, extra_headers=extra)

    def _route_finance_post(self, parts: list[str], body: Dict[str, Any]) -> bool:
        # ----------------------------------------------------- finance writes
        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("royalty-contract", "finance-contract", "contract")
        ):
            payload, replayed = self.finance.register_contract(parts[1], body)
            self._finance_response(payload, replayed, created_flag="created")
            return True

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("royalty-bills", "bills", "bill", "billing",
                             "royalty-billing")
        ):
            payload, replayed = self.finance.issue_bill(parts[1], body)
            self._finance_response(payload, replayed)
            return True

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("payments", "payment-instructions", "payment")
        ):
            payload, replayed = self.finance.issue_payment(parts[1], body)
            self._finance_response(payload, replayed)
            return True

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("refunds", "refund-vouchers", "refund")
        ):
            payload, replayed = self.finance.record_refund(parts[1], body)
            self._finance_response(payload, replayed)
            return True

        if (
            len(parts) == 5
            and parts[0] == "sessions"
            and parts[2] in ("payments", "payment-instructions")
            and parts[4] in ("bank-result", "bank-results", "result",
                              "settle", "settlement")
        ):
            payload, replayed = self.finance.record_bank_result(
                parts[1], parts[3], body
            )
            self._finance_response(payload, replayed)
            return True

        if (
            len(parts) == 3
            and parts[0] == "sessions"
            and parts[2] in ("bank-results", "bank-result", "settlements")
        ):
            instruction_id = body.get("instruction_id") or body.get("payment_id")
            if not instruction_id:
                raise ValueError("instruction_id is required")
            payload, replayed = self.finance.record_bank_result(
                parts[1], str(instruction_id), body
            )
            self._finance_response(payload, replayed)
            return True

        # Top-level finance aliases: /finance/sessions/{id}/...
        if len(parts) >= 3 and parts[0] == "finance" and parts[1] == "sessions":
            sub = parts[2:]
            if len(sub) == 2 and sub[1] in (
                "royalty-contract", "finance-contract", "contract",
            ):
                payload, replayed = self.finance.register_contract(sub[0], body)
                self._finance_response(payload, replayed, created_flag="created")
                return True
            if len(sub) == 2 and sub[1] in (
                "royalty-bills", "bills", "bill", "billing", "royalty-billing",
            ):
                payload, replayed = self.finance.issue_bill(sub[0], body)
                self._finance_response(payload, replayed)
                return True
            if len(sub) == 2 and sub[1] in (
                "payments", "payment-instructions", "payment",
            ):
                payload, replayed = self.finance.issue_payment(sub[0], body)
                self._finance_response(payload, replayed)
                return True
            if len(sub) == 2 and sub[1] in (
                "refunds", "refund-vouchers", "refund",
            ):
                payload, replayed = self.finance.record_refund(sub[0], body)
                self._finance_response(payload, replayed)
                return True
            if (
                len(sub) == 4
                and sub[1] in ("payments", "payment-instructions")
                and sub[3] in (
                    "bank-result", "bank-results", "result", "settle",
                    "settlement",
                )
            ):
                payload, replayed = self.finance.record_bank_result(
                    sub[0], sub[2], body
                )
                self._finance_response(payload, replayed)
                return True
        return False

    # ----------------------------------------------------------- endpoints

    def handle_search(
        self, play_id: str, version_text: str, query: Dict[str, list[str]]
    ) -> None:
        version = self.parse_int(version_text, "version", minimum=1)
        assert version is not None
        q = self.query_one(query, "q") or self.query_one(query, "query") or ""
        if not q:
            raise ValueError("query parameter 'q' is required")

        limit = self.parse_int(
            self.query_one(query, "limit")
            or self.query_one(query, "page_size"),
            "limit",
            default=MAX_PAGE_SIZE,
            minimum=1,
            maximum=MAX_PAGE_SIZE,
        )
        assert limit is not None

        cursor = self.query_one(query, "cursor")
        after_line = self.parse_int(
            self.query_one(query, "after_line"), "after_line", minimum=0
        )
        offset = self.parse_int(
            self.query_one(query, "offset"), "offset", default=0, minimum=0
        )
        page = self.parse_int(self.query_one(query, "page"), "page", minimum=1)
        if page is not None:
            if cursor is not None or after_line is not None or offset != 0:
                raise ValueError("page cannot be combined with cursor/after_line/offset")
            offset = (page - 1) * limit

        payload = self.store.search(
            play_id=play_id,
            version=version,
            query=q,
            limit=limit,
            cursor=cursor,
            after_line=after_line,
            offset=offset,
        )
        if page is not None:
            payload["page"] = page
            if payload["has_more"]:
                payload["next_page"] = page + 1
        self.send_json(200, payload)

    def handle_stage_correction(self, play_id: str, body: Dict[str, Any]) -> None:
        operation = body.get("operation", "replace")
        if operation not in ("insert", "replace"):
            raise ValueError("operation must be 'insert' or 'replace'")

        def body_int(name: str) -> Optional[int]:
            value = body.get(name)
            if value is None or value == "":
                return None
            if isinstance(value, bool):
                raise ValueError(f"{name} must be an integer")
            if isinstance(value, int):
                return value
            try:
                return int(str(value))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name} must be an integer") from exc

        before_line = body_int("before_line")
        if before_line is None:
            before_line = body_int("at_line")
        correction = self.store.stage_correction(
            play_id=play_id,
            operation=operation,
            lines=body.get("lines"),
            text=body.get("text"),
            base_version=body_int("base_version"),
            start_line=body_int("start_line"),
            end_line=body_int("end_line"),
            before_line=before_line,
        )
        self.send_json(HTTPStatus.CREATED, {"correction": correction})

    def handle_publish(self, correction_id: str) -> None:
        result = self.store.publish_correction(correction_id)
        correction = self.store.get_correction(correction_id)
        self.send_json(200, {"publication": result, "correction": correction})

    def handle_verify_citation(self, play_id: str, body: Dict[str, Any]) -> None:
        if not play_id or play_id == "":
            play_id = body.get("play_id")
        if not play_id:
            raise ValueError("play_id is required")

        old_version = body.get("old_version")
        line = body.get("line")
        if isinstance(old_version, str):
            old_version = int(old_version)
        if isinstance(line, str):
            line = int(line)
        if not isinstance(old_version, int) or not isinstance(line, int):
            raise ValueError("old_version and line are required integers")

        target_version = body.get("target_version")
        if isinstance(target_version, str):
            target_version = int(target_version)
        if target_version is not None and not isinstance(target_version, int):
            raise ValueError("target_version must be an integer")

        quote = body.get("quote")
        if quote is not None and not isinstance(quote, str):
            raise ValueError("quote must be a string")

        payload = self.store.verify_citation(
            play_id=str(play_id),
            old_version=old_version,
            line=line,
            quote=quote,
            target_version=target_version,
        )
        # An expired citation is a successful verification result, not an HTTP
        # transport failure; missing versions/lines still produce 404/422.
        self.send_json(200, {"verification": payload})

    # ------------------------------------------------------- projection reads

    def handle_frame_page(
        self,
        session_id: str,
        query: Dict[str, list[str]],
        screen_id: Optional[str],
    ) -> None:
        limit = self.parse_int(
            self.query_one(query, "limit") or self.query_one(query, "page_size"),
            "limit",
            default=50,
            minimum=1,
            maximum=MAX_FRAME_PAGE,
        )
        assert limit is not None
        cursor = self.query_one(query, "cursor") or self.query_one(query, "resume")
        after_frame = self.parse_int(
            self.query_one(query, "after_frame")
            or self.query_one(query, "after")
            or self.query_one(query, "position"),
            "after_frame",
            minimum=0,
        )
        if screen_id is None:
            payload = self.projection.list_frames(
                session_id,
                cursor=cursor,
                after_frame=after_frame,
                limit=limit,
            )
        else:
            payload = self.projection.screen_frames(
                session_id,
                screen_id,
                cursor=cursor,
                after_frame=after_frame,
                limit=limit,
            )
        self.send_json(200, payload)


def build_server(db_path: str, host: str = "127.0.0.1", port: int = 8080,
                meter: Optional[Meter] = None) -> ArchiveHTTPServer:
    store = ArchiveStore(db_path, meter=meter)
    projection = ProjectionStore(db_path, meter=store.meter)
    tour = TourStore(db_path, projection=projection, meter=store.meter)
    finance = FinanceStore(db_path, meter=store.meter)
    return ArchiveHTTPServer(
        (host, port), store, projection=projection, tour=tour, finance=finance
    )


def serve(db_path: str, host: str = "127.0.0.1", port: int = 8080) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    server = build_server(db_path, host, port)
    LOG.info("subtitle archive listening on http://%s:%s db=%s", host, port, db_path)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        LOG.info("shutting down")
    finally:
        server.server_close()
