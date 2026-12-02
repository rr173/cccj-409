"""SQLite-backed immutable subtitle archive.

The storage model is record-oriented at the logical level:

* ``lines`` and ``postings`` are body/index records.
* ``layout_chunks`` describe how a published version orders immutable line
  blocks.  A correction creates one new line block and only splits/reuses
  existing chunks; million-line blocks are never copied or re-indexed.
* Every physical line occurrence has a stable UID of the form
  ``block_id:local_line``.  Deleting a line and inserting identical text
  creates a new block and therefore a new UID, which makes old citations
  expire.

All publication changes are committed in one SQLite transaction, so a crash
between staging and publication leaves only the complete previous version or
the complete new version readable.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .errors import ConflictError, NotFoundError, ValidationError
from .meter import Meter
from .tokenize import count_words, split_lines, tokenize, unique_tokens

PLAY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
MAX_PAGE_SIZE = 50
POSTING_BATCH = 500
LINE_BATCH = 1000

SCHEMA = """
CREATE TABLE IF NOT EXISTS plays (
    play_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    current_version INTEGER NOT NULL CHECK (current_version >= 1),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS versions (
    play_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version >= 1),
    parent_version INTEGER,
    correction_id TEXT,
    note TEXT NOT NULL DEFAULT '',
    line_count INTEGER NOT NULL CHECK (line_count >= 0),
    created_at TEXT NOT NULL,
    PRIMARY KEY (play_id, version)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS blocks (
    block_id TEXT PRIMARY KEY,
    play_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('import', 'replacement')),
    created_version INTEGER NOT NULL,
    line_count INTEGER NOT NULL CHECK (line_count >= 0),
    word_count INTEGER NOT NULL CHECK (word_count >= 0)
);

CREATE TABLE IF NOT EXISTS lines (
    block_id TEXT NOT NULL,
    local_line INTEGER NOT NULL CHECK (local_line >= 1),
    uid TEXT NOT NULL UNIQUE,
    text TEXT NOT NULL,
    word_count INTEGER NOT NULL CHECK (word_count >= 0),
    PRIMARY KEY (block_id, local_line)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS postings (
    block_id TEXT NOT NULL,
    token TEXT NOT NULL,
    local_line INTEGER NOT NULL CHECK (local_line >= 1),
    uid TEXT NOT NULL,
    PRIMARY KEY (block_id, token, local_line)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS layout_chunks (
    play_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    position INTEGER NOT NULL CHECK (position >= 1),
    chunk_id TEXT NOT NULL UNIQUE,
    block_id TEXT NOT NULL,
    block_start INTEGER NOT NULL CHECK (block_start >= 1),
    block_end INTEGER NOT NULL CHECK (block_end >= block_start),
    version_start INTEGER NOT NULL CHECK (version_start >= 1),
    version_end INTEGER NOT NULL CHECK (version_end >= version_start),
    PRIMARY KEY (play_id, version, position)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS corrections (
    correction_id TEXT PRIMARY KEY,
    play_id TEXT NOT NULL,
    base_version INTEGER NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('insert', 'replace')),
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    new_lines_json TEXT NOT NULL,
    new_line_count INTEGER NOT NULL,
    new_word_count INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('staged', 'published', 'canceled')),
    created_at TEXT NOT NULL,
    published_at TEXT,
    published_version INTEGER
);

CREATE INDEX IF NOT EXISTS idx_blocks_play ON blocks(play_id);
CREATE INDEX IF NOT EXISTS idx_postings_token ON postings(token, block_id);
CREATE INDEX IF NOT EXISTS idx_chunks_lookup
    ON layout_chunks(play_id, version, version_end);
CREATE INDEX IF NOT EXISTS idx_corrections_play_status
    ON corrections(play_id, status);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def new_play_id() -> str:
    return "play_" + secrets.token_hex(10)


def new_block_id(kind: str = "replacement") -> str:
    prefix = "bimp_" if kind == "import" else "brep_"
    return prefix + uuid.uuid4().hex


def new_correction_id() -> str:
    return "corr_" + uuid.uuid4().hex


def encode_cursor(version: int, line: int) -> str:
    payload = json.dumps({"v": version, "line": line}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")


def decode_cursor(cursor: str, expected_version: int) -> int:
    try:
        padded = cursor.encode("ascii")
        padded += b"=" * (-len(padded) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
        version = int(data["v"])
        line = int(data["line"])
    except (Exception,):  # noqa: BLE001 - any malformed cursor is a client error
        raise ValidationError("invalid pagination cursor")
    if version != expected_version or line < 1:
        raise ValidationError("pagination cursor does not belong to this version")
    return line


class ArchiveStore:
    def __init__(self, db_path: str | Path, meter: Optional[Meter] = None):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.meter = meter or Meter()
        self._initialize_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None, timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _initialize_schema(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(SCHEMA)
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=FULL")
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

    # ------------------------------------------------------------------ plays

    def import_play(
        self,
        play_id: Optional[str] = None,
        title: Optional[str] = None,
        text: Optional[str] = None,
        lines: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        if lines is None:
            if text is not None and not isinstance(text, str):
                raise ValidationError("text must be a string")
            physical_lines = split_lines(text or "")
        else:
            if not isinstance(lines, (list, tuple)):
                raise ValidationError("lines must be an array of strings")
            physical_lines = [str(line) for line in lines]

        if not physical_lines:
            raise ValidationError("subtitle archive must contain at least one line")

        if play_id is None:
            play_id = new_play_id()
        elif not isinstance(play_id, str) or not PLAY_ID_RE.match(play_id):
            raise ValidationError(
                "play_id must be 1-64 characters: letters, digits, '_', '.' or '-'"
            )
        if title is None or not str(title).strip():
            title = play_id

        conn = self.connect()
        try:
            with self.transaction(conn, immediate=True):
                existing = self._one(
                    conn, "SELECT play_id FROM plays WHERE play_id=?", (play_id,)
                )
                if existing is not None:
                    raise ConflictError(f"play {play_id!r} already exists")

                now = utc_now()
                conn.execute(
                    "INSERT INTO plays(play_id,title,current_version,created_at) "
                    "VALUES (?,?,1,?)",
                    (play_id, str(title), now),
                )
                self.meter.write("metadata", 1)

                total_words = sum(count_words(line) for line in physical_lines)
                conn.execute(
                    "INSERT INTO versions(play_id,version,parent_version,"
                    "correction_id,note,line_count,created_at) "
                    "VALUES (?,1,NULL,NULL,'initial import',?,?)",
                    (play_id, len(physical_lines), now),
                )
                self.meter.write("metadata", 1)

                block_id = new_block_id("import")
                conn.execute(
                    "INSERT INTO blocks(block_id,play_id,kind,created_version,"
                    "line_count,word_count) VALUES (?,?, 'import',1,?,?)",
                    (block_id, play_id, len(physical_lines), total_words),
                )
                self.meter.write("metadata", 1)

                line_batch: List[Tuple[Any, ...]] = []
                for index, line in enumerate(physical_lines, start=1):
                    uid = f"{block_id}:{index}"
                    line_batch.append(
                        (block_id, index, uid, line, count_words(line))
                    )
                    if len(line_batch) >= LINE_BATCH:
                        conn.executemany(
                            "INSERT INTO lines(block_id,local_line,uid,text,"
                            "word_count) VALUES (?,?,?,?,?)",
                            line_batch,
                        )
                        self.meter.write("body", len(line_batch))
                        line_batch.clear()
                if line_batch:
                    conn.executemany(
                        "INSERT INTO lines(block_id,local_line,uid,text,"
                        "word_count) VALUES (?,?,?,?,?)",
                        line_batch,
                    )
                    self.meter.write("body", len(line_batch))

                posting_batch: List[Tuple[Any, ...]] = []
                for index, line in enumerate(physical_lines, start=1):
                    uid = f"{block_id}:{index}"
                    for token in unique_tokens(line):
                        posting_batch.append((block_id, token, index, uid))
                        if len(posting_batch) >= POSTING_BATCH:
                            conn.executemany(
                                "INSERT INTO postings(block_id,token,local_line,"
                                "uid) VALUES (?,?,?,?)",
                                posting_batch,
                            )
                            self.meter.write("index", len(posting_batch))
                            posting_batch.clear()
                if posting_batch:
                    conn.executemany(
                        "INSERT INTO postings(block_id,token,local_line,uid) "
                        "VALUES (?,?,?,?)",
                        posting_batch,
                    )
                    self.meter.write("index", len(posting_batch))

                chunk_id = f"{block_id}:chunk:1"
                conn.execute(
                    "INSERT INTO layout_chunks(play_id,version,position,chunk_id,"
                    "block_id,block_start,block_end,version_start,version_end) "
                    "VALUES (?,1,1,?,?,1,?,1,?)",
                    (
                        play_id,
                        chunk_id,
                        block_id,
                        len(physical_lines),
                        len(physical_lines),
                    ),
                )
                self.meter.write("metadata", 1)

            return self.get_play(play_id)
        finally:
            conn.close()

    def get_play(self, play_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            play = self._one(
                conn, "SELECT * FROM plays WHERE play_id=?", (play_id,)
            )
            if play is None:
                raise NotFoundError(f"play {play_id!r} not found")
            return play
        finally:
            conn.close()

    def list_plays(self) -> List[Dict[str, Any]]:
        conn = self.connect()
        try:
            return self._all(
                conn,
                "SELECT play_id,title,current_version,created_at FROM plays "
                "ORDER BY created_at, play_id",
            )
        finally:
            conn.close()

    def list_versions(self, play_id: str) -> List[Dict[str, Any]]:
        self.get_play(play_id)
        conn = self.connect()
        try:
            return self._all(
                conn,
                "SELECT play_id,version,parent_version,correction_id,note,"
                "line_count,created_at FROM versions WHERE play_id=? "
                "ORDER BY version",
                (play_id,),
            )
        finally:
            conn.close()

    def get_version(self, play_id: str, version: int) -> Dict[str, Any]:
        conn = self.connect()
        try:
            row = self._one(
                conn,
                "SELECT * FROM versions WHERE play_id=? AND version=?",
                (play_id, version),
            )
            if row is None:
                raise NotFoundError(
                    f"version {version} of play {play_id!r} not found"
                )
            return row
        finally:
            conn.close()

    # -------------------------------------------------------------- line reads

    def _chunk_for_line(
        self,
        conn: sqlite3.Connection,
        play_id: str,
        version: int,
        line: int,
    ) -> Optional[Dict[str, Any]]:
        return self._one(
            conn,
            "SELECT * FROM layout_chunks WHERE play_id=? AND version=? "
            "AND version_start <= ? AND version_end >= ? "
            "ORDER BY position LIMIT 1",
            (play_id, version, line, line),
        )

    def get_line(
        self, play_id: str, version: int, line: int
    ) -> Dict[str, Any]:
        if not isinstance(line, int) or line < 1:
            raise ValidationError("line must be a positive integer")
        self.get_version(play_id, version)
        conn = self.connect()
        try:
            chunk = self._chunk_for_line(conn, play_id, version, line)
            if chunk is None:
                raise NotFoundError(
                    f"line {line} does not exist in version {version}"
                )
            local_line = chunk["block_start"] + (
                line - chunk["version_start"]
            )
            row = self._one(
                conn,
                "SELECT block_id,local_line,uid,text,word_count FROM lines "
                "WHERE block_id=? AND local_line=?",
                (chunk["block_id"], local_line),
                kind="body",
            )
            if row is None:  # pragma: no cover - integrity invariant
                raise NotFoundError("physical line record is missing")
            return {
                "play_id": play_id,
                "version": version,
                "line": line,
                "text": row["text"],
                "line_uid": row["uid"],
                "block_id": row["block_id"],
                "local_line": row["local_line"],
                "word_count": row["word_count"],
            }
        finally:
            conn.close()

    # ----------------------------------------------------------------- search

    def search(
        self,
        play_id: str,
        version: int,
        query: str,
        limit: int = MAX_PAGE_SIZE,
        cursor: Optional[str] = None,
        after_line: Optional[int] = None,
        offset: int = 0,
    ) -> Dict[str, Any]:
        if not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValidationError(f"limit must be between 1 and {MAX_PAGE_SIZE}")
        if not isinstance(offset, int) or offset < 0:
            raise ValidationError("offset must be a non-negative integer")

        query_tokens = tokenize(query or "")
        if not query_tokens:
            raise ValidationError(
                "query must contain at least one Unicode letter or digit"
            )
        if len(query_tokens) > 1:
            raise ValidationError(
                "this endpoint searches one word run; pass a single "
                "Unicode letter/digit sequence"
            )
        token = query_tokens[0]

        anchor = 0
        if cursor is not None:
            if after_line is not None or offset:
                raise ValidationError(
                    "cursor cannot be combined with after_line or offset"
                )
            anchor = decode_cursor(cursor, version)
            offset = 0
        elif after_line is not None:
            if not isinstance(after_line, int) or after_line < 0:
                raise ValidationError("after_line must be a non-negative integer")
            anchor = after_line

        conn = self.connect()
        try:
            conn.execute("BEGIN")
            try:
                version_row = self._one(
                    conn,
                    "SELECT * FROM versions WHERE play_id=? AND version=?",
                    (play_id, version),
                )
                if version_row is None:
                    raise NotFoundError(
                        f"version {version} of play {play_id!r} not found"
                    )

                need = offset + limit + 1
                candidates: List[Dict[str, Any]] = []
                last_position = 0

                while len(candidates) < need:
                    chunk = self._one(
                        conn,
                        "SELECT * FROM layout_chunks WHERE play_id=? "
                        "AND version=? AND position > ? AND version_end > ? "
                        "ORDER BY position LIMIT 1",
                        (play_id, version, last_position, anchor),
                    )
                    if chunk is None:
                        break
                    last_position = chunk["position"]

                    if chunk["version_start"] > anchor:
                        local_low = chunk["block_start"]
                    else:
                        anchor_local = chunk["block_start"] + (
                            anchor - chunk["version_start"]
                        )
                        local_low = anchor_local + 1

                    remaining = need - len(candidates)
                    posting_rows = self._all(
                        conn,
                        "SELECT local_line,uid FROM postings "
                        "WHERE block_id=? AND token=? AND local_line BETWEEN ? "
                        "AND ? ORDER BY local_line LIMIT ?",
                        (
                            chunk["block_id"],
                            token,
                            local_low,
                            chunk["block_end"],
                            remaining,
                        ),
                        kind="index",
                    )
                    for posting in posting_rows:
                        version_line = chunk["version_start"] + (
                            posting["local_line"] - chunk["block_start"]
                        )
                        candidates.append(
                            {
                                "line": version_line,
                                "line_uid": posting["uid"],
                                "block_id": chunk["block_id"],
                                "local_line": posting["local_line"],
                            }
                        )

                has_more = len(candidates) > offset + limit
                page_candidates = candidates[offset : offset + limit]

                results: List[Dict[str, Any]] = []
                for candidate in page_candidates:
                    row = self._one(
                        conn,
                        "SELECT text FROM lines WHERE block_id=? AND local_line=?",
                        (candidate["block_id"], candidate["local_line"]),
                        kind="body",
                    )
                    if row is None:  # pragma: no cover - integrity invariant
                        raise NotFoundError("indexed line record is missing")
                    results.append(
                        {
                            "line": candidate["line"],
                            "text": row["text"],
                            "line_uid": candidate["line_uid"],
                        }
                    )

                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

        next_cursor = None
        next_offset = None
        if has_more and results:
            if cursor is not None or after_line is not None or offset == 0:
                next_cursor = encode_cursor(version, results[-1]["line"])
            if offset > 0:
                next_offset = offset + len(results)

        return {
            "play_id": play_id,
            "version": version,
            "query": query,
            "normalized_query": token,
            "limit": limit,
            "offset": offset,
            "results": results,
            "returned": len(results),
            "has_more": has_more,
            "next_cursor": next_cursor,
            "next_offset": next_offset,
        }

    # ------------------------------------------------------------- citations

    def verify_citation(
        self,
        play_id: str,
        old_version: int,
        line: int,
        quote: Optional[str] = None,
        target_version: Optional[int] = None,
    ) -> Dict[str, Any]:
        play = self.get_play(play_id)
        if target_version is None:
            target_version = int(play["current_version"])
        if not isinstance(old_version, int) or old_version < 1:
            raise ValidationError("old_version must be a positive integer")
        if not isinstance(target_version, int) or target_version < 1:
            raise ValidationError("target_version must be a positive integer")

        old_line = self.get_line(play_id, old_version, line)
        old_citation = {
            "version": old_version,
            "line": line,
            "text": old_line["text"],
            "line_uid": old_line["line_uid"],
        }

        quote_match = True
        if quote is not None:
            quote_match = quote == old_line["text"]

        result: Dict[str, Any] = {
            "play_id": play_id,
            "valid": False,
            "reason": None,
            "old_citation": old_citation,
            "target_version": target_version,
            "quote_match": quote_match,
            "target_line": None,
            "target_text": None,
            "target_line_uid": None,
        }

        if not quote_match:
            result["reason"] = "quote_mismatch"
            return result

        self.get_version(play_id, target_version)
        if target_version == old_version:
            result.update(
                valid=True,
                reason="same_version",
                target_line=line,
                target_text=old_line["text"],
                target_line_uid=old_line["line_uid"],
            )
            return result

        conn = self.connect()
        try:
            chunks = self._all(
                conn,
                "SELECT * FROM layout_chunks WHERE play_id=? AND version=? "
                "AND block_id=? ORDER BY position",
                (play_id, target_version, old_line["block_id"]),
                kind="metadata",
            )
            target_chunk = None
            for chunk in chunks:
                if (
                    chunk["block_start"]
                    <= old_line["local_line"]
                    <= chunk["block_end"]
                ):
                    target_chunk = chunk
                    break

            if target_chunk is None:
                result["reason"] = "line_occurrence_removed"
                return result

            target_line_number = target_chunk["version_start"] + (
                old_line["local_line"] - target_chunk["block_start"]
            )
            target_row = self._one(
                conn,
                "SELECT text,uid FROM lines WHERE block_id=? AND local_line=?",
                (target_chunk["block_id"], old_line["local_line"]),
                kind="body",
            )
            if target_row is None:  # pragma: no cover - integrity invariant
                result["reason"] = "line_occurrence_removed"
                return result

            result.update(
                valid=True,
                reason="same_line_present",
                target_line=target_line_number,
                target_text=target_row["text"],
                target_line_uid=target_row["uid"],
            )
            return result
        finally:
            conn.close()

    # ------------------------------------------------------------ corrections

    def stage_correction(
        self,
        play_id: str,
        operation: str,
        lines: Optional[Sequence[str]] = None,
        text: Optional[str] = None,
        base_version: Optional[int] = None,
        start_line: Optional[int] = None,
        end_line: Optional[int] = None,
        before_line: Optional[int] = None,
    ) -> Dict[str, Any]:
        play = self.get_play(play_id)
        current_version = int(play["current_version"])
        if base_version is None:
            base_version = current_version
        base = self.get_version(play_id, base_version)
        line_count = int(base["line_count"])

        if operation not in ("insert", "replace"):
            raise ValidationError("operation must be 'insert' or 'replace'")

        if lines is None:
            if text is not None and not isinstance(text, str):
                raise ValidationError("text must be a string")
            new_lines = split_lines(text or "")
        else:
            if not isinstance(lines, (list, tuple)):
                raise ValidationError("lines must be an array of strings")
            new_lines = [str(item) for item in lines]

        if operation == "insert":
            if before_line is None and start_line is not None:
                before_line = start_line
            if not isinstance(before_line, int) or isinstance(before_line, bool):
                raise ValidationError("insert requires integer before_line")
            if not 1 <= before_line <= line_count + 1:
                raise ValidationError(
                    f"before_line must be between 1 and {line_count + 1}"
                )
            stored_start = before_line
            stored_end = before_line - 1
            if not new_lines:
                raise ValidationError("an insertion must contain at least one line")
        else:
            if not isinstance(start_line, int) or not isinstance(end_line, int):
                raise ValidationError("replace requires integer start_line and end_line")
            if not 1 <= start_line <= end_line <= line_count:
                raise ValidationError(
                    f"replace range must satisfy 1 <= start <= end <= {line_count}"
                )
            stored_start = start_line
            stored_end = end_line

        correction_id = new_correction_id()
        now = utc_now()
        new_word_count = sum(count_words(line) for line in new_lines)
        conn = self.connect()
        try:
            conn.execute(
                "INSERT INTO corrections(correction_id,play_id,base_version,"
                "operation,start_line,end_line,new_lines_json,new_line_count,"
                "new_word_count,status,created_at) VALUES "
                "(?,?,?,?,?,?,?,?,?,'staged',?)",
                (
                    correction_id,
                    play_id,
                    base_version,
                    operation,
                    stored_start,
                    stored_end,
                    json.dumps(new_lines, ensure_ascii=False),
                    len(new_lines),
                    new_word_count,
                    now,
                ),
            )
            self.meter.write("metadata", 1)
        finally:
            conn.close()
        return self.get_correction(correction_id)

    def get_correction(self, correction_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            row = self._one(
                conn, "SELECT * FROM corrections WHERE correction_id=?",
                (correction_id,),
            )
            if row is None:
                raise NotFoundError(f"correction {correction_id!r} not found")
            row["new_lines"] = json.loads(row.pop("new_lines_json"))
            return row
        finally:
            conn.close()

    def list_corrections(self, play_id: str) -> List[Dict[str, Any]]:
        self.get_play(play_id)
        conn = self.connect()
        try:
            rows = self._all(
                conn,
                "SELECT * FROM corrections WHERE play_id=? ORDER BY created_at",
                (play_id,),
            )
            for row in rows:
                row["new_lines"] = json.loads(row.pop("new_lines_json"))
            return rows
        finally:
            conn.close()

    def cancel_correction(self, correction_id: str) -> Dict[str, Any]:
        correction = self.get_correction(correction_id)
        if correction["status"] != "staged":
            raise ConflictError("only staged corrections can be canceled")
        conn = self.connect()
        try:
            conn.execute(
                "UPDATE corrections SET status='canceled' WHERE correction_id=?",
                (correction_id,),
            )
            self.meter.write("metadata", 1)
        finally:
            conn.close()
        return self.get_correction(correction_id)

    @staticmethod
    def _clip_overlap(
        chunk: Dict[str, Any], old_lo: int, old_hi: int
    ) -> Optional[Tuple[int, int, int, int]]:
        """Return (block_start, block_end, old_version_start, old_version_end)."""
        overlap_start = max(int(chunk["version_start"]), old_lo)
        overlap_end = min(int(chunk["version_end"]), old_hi)
        if overlap_start > overlap_end:
            return None
        block_start = int(chunk["block_start"]) + (
            overlap_start - int(chunk["version_start"])
        )
        block_end = int(chunk["block_start"]) + (
            overlap_end - int(chunk["version_start"])
        )
        return block_start, block_end, overlap_start, overlap_end

    def publish_correction(self, correction_id: str) -> Dict[str, Any]:
        conn = self.connect()
        try:
            with self.transaction(conn, immediate=True):
                correction = self._one(
                    conn,
                    "SELECT * FROM corrections WHERE correction_id=?",
                    (correction_id,),
                )
                if correction is None:
                    raise NotFoundError(
                        f"correction {correction_id!r} not found"
                    )
                if correction["status"] == "published":
                    published_version = int(correction["published_version"])
                    return {
                        "correction_id": correction_id,
                        "play_id": correction["play_id"],
                        "version": published_version,
                        "idempotent": True,
                    }
                if correction["status"] != "staged":
                    raise ConflictError(
                        f"correction {correction_id!r} is {correction['status']}"
                    )

                play = self._one(
                    conn, "SELECT * FROM plays WHERE play_id=?",
                    (correction["play_id"],),
                )
                if play is None:
                    raise NotFoundError("play for correction not found")
                current_version = int(play["current_version"])
                base_version = int(correction["base_version"])
                if base_version != current_version:
                    raise ConflictError(
                        f"correction is based on version {base_version}, "
                        f"but current version is {current_version}; restage it"
                    )

                base = self._one(
                    conn,
                    "SELECT * FROM versions WHERE play_id=? AND version=?",
                    (correction["play_id"], base_version),
                )
                if base is None:
                    raise NotFoundError("base version for correction not found")
                old_count = int(base["line_count"])

                operation = correction["operation"]
                r_start = int(correction["start_line"])
                r_end = int(correction["end_line"])
                if operation == "insert":
                    if not (1 <= r_start <= old_count + 1 and r_end == r_start - 1):
                        raise ValidationError("invalid insert coordinates")
                    removed_count = 0
                else:
                    if not (1 <= r_start <= r_end <= old_count):
                        raise ValidationError("invalid replace coordinates")
                    removed_count = r_end - r_start + 1

                new_lines = json.loads(correction["new_lines_json"])
                if not isinstance(new_lines, list) or not all(
                    isinstance(item, str) for item in new_lines
                ):
                    raise ValidationError("stored correction lines are invalid")
                new_count = len(new_lines)
                shift = new_count - removed_count
                new_count_total = old_count + shift
                if new_count_total < 0:
                    raise ValidationError("correction removes more lines than exist")

                old_chunks = self._all(
                    conn,
                    "SELECT * FROM layout_chunks WHERE play_id=? AND version=? "
                    "ORDER BY position",
                    (correction["play_id"], base_version),
                    kind="metadata",
                )

                new_version = current_version + 1
                now = utc_now()
                block_id = new_block_id("replacement")
                new_word_count = sum(count_words(line) for line in new_lines)
                conn.execute(
                    "INSERT INTO blocks(block_id,play_id,kind,created_version,"
                    "line_count,word_count) VALUES (?,?, 'replacement',?,?,?)",
                    (
                        block_id,
                        correction["play_id"],
                        new_version,
                        new_count,
                        new_word_count,
                    ),
                )
                self.meter.write("metadata", 1)

                line_rows: List[Tuple[Any, ...]] = []
                posting_rows: List[Tuple[Any, ...]] = []
                for index, line in enumerate(new_lines, start=1):
                    uid = f"{block_id}:{index}"
                    line_rows.append(
                        (block_id, index, uid, line, count_words(line))
                    )
                    for token in unique_tokens(line):
                        posting_rows.append((block_id, token, index, uid))
                if line_rows:
                    conn.executemany(
                        "INSERT INTO lines(block_id,local_line,uid,text,"
                        "word_count) VALUES (?,?,?,?,?)",
                        line_rows,
                    )
                    self.meter.write("body", len(line_rows))
                if posting_rows:
                    conn.executemany(
                        "INSERT INTO postings(block_id,token,local_line,uid) "
                        "VALUES (?,?,?,?)",
                        posting_rows,
                    )
                    self.meter.write("index", len(posting_rows))

                new_chunks: List[Dict[str, int | str]] = []

                # Prefix: old lines [1, r_start - 1] keep their numbers.
                prefix_hi = r_start - 1
                if prefix_hi >= 1:
                    for chunk in old_chunks:
                        clipped = self._clip_overlap(chunk, 1, prefix_hi)
                        if clipped is None:
                            continue
                        block_start, block_end, ov_vs, ov_ve = clipped
                        new_chunks.append(
                            {
                                "block_id": chunk["block_id"],
                                "block_start": block_start,
                                "block_end": block_end,
                                "version_start": ov_vs,
                                "version_end": ov_ve,
                            }
                        )

                # The replacement/inserted block occupies the edit start.
                if new_count > 0:
                    new_chunks.append(
                        {
                            "block_id": block_id,
                            "block_start": 1,
                            "block_end": new_count,
                            "version_start": r_start,
                            "version_end": r_start + new_count - 1,
                        }
                    )

                # Suffix: old lines [r_end + 1, old_count] shift by `shift`.
                suffix_lo = r_end + 1
                if suffix_lo <= old_count:
                    for chunk in old_chunks:
                        clipped = self._clip_overlap(
                            chunk, suffix_lo, old_count
                        )
                        if clipped is None:
                            continue
                        block_start, block_end, ov_vs, ov_ve = clipped
                        new_chunks.append(
                            {
                                "block_id": chunk["block_id"],
                                "block_start": block_start,
                                "block_end": block_end,
                                "version_start": ov_vs + shift,
                                "version_end": ov_ve + shift,
                            }
                        )

                expected_next = 1
                for position, chunk_data in enumerate(new_chunks, start=1):
                    if int(chunk_data["version_start"]) != expected_next:
                        raise RuntimeError(
                            "internal layout construction gap at "
                            f"position {position}: expected {expected_next}, "
                            f"got {chunk_data['version_start']}"
                        )
                    expected_next = int(chunk_data["version_end"]) + 1
                if expected_next != new_count_total + 1:
                    raise RuntimeError("internal layout length mismatch")

                for position, chunk_data in enumerate(new_chunks, start=1):
                    chunk_id = "chunk_" + uuid.uuid4().hex
                    conn.execute(
                        "INSERT INTO layout_chunks(play_id,version,position,"
                        "chunk_id,block_id,block_start,block_end,"
                        "version_start,version_end) VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            correction["play_id"],
                            new_version,
                            position,
                            chunk_id,
                            chunk_data["block_id"],
                            chunk_data["block_start"],
                            chunk_data["block_end"],
                            chunk_data["version_start"],
                            chunk_data["version_end"],
                        ),
                    )
                    self.meter.write("metadata", 1)

                note = (
                    f"{operation} lines {r_start}-{r_end} -> {new_count} lines"
                )
                conn.execute(
                    "INSERT INTO versions(play_id,version,parent_version,"
                    "correction_id,note,line_count,created_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (
                        correction["play_id"],
                        new_version,
                        base_version,
                        correction_id,
                        note,
                        new_count_total,
                        now,
                    ),
                )
                self.meter.write("metadata", 1)

                conn.execute(
                    "UPDATE plays SET current_version=? WHERE play_id=?",
                    (new_version, correction["play_id"]),
                )
                self.meter.write("metadata", 1)

                conn.execute(
                    "UPDATE corrections SET status='published',"
                    "published_at=?,published_version=? WHERE correction_id=?",
                    (now, new_version, correction_id),
                )
                self.meter.write("metadata", 1)

                return {
                    "correction_id": correction_id,
                    "play_id": correction["play_id"],
                    "version": new_version,
                    "parent_version": base_version,
                    "line_count": new_count_total,
                    "chunks": len(new_chunks),
                    "idempotent": False,
                }
        finally:
            conn.close()

    # ------------------------------------------------------------- diagnostics

    def record_counts(self) -> Dict[str, int]:
        return self.meter.snapshot()

    def reset_counts(self) -> Dict[str, int]:
        return self.meter.reset()
