"""Independent logical record counters.

The acceptance budget is stated in terms of index/body records.  SQLite is
the persistence engine, but this meter counts the logical records touched by
the archive repository: every posting row, every line row and every layout /
version / correction record.  Batch operations add one count per record and
every item returned while scanning an oversized list is counted.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Dict


@dataclass
class Meter:
    lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    index_reads: int = 0
    body_reads: int = 0
    metadata_reads: int = 0
    index_writes: int = 0
    body_writes: int = 0
    metadata_writes: int = 0

    def _add(self, attr: str, amount: int) -> None:
        if amount < 0:
            raise ValueError("record counts cannot be negative")
        with self.lock:
            setattr(self, attr, getattr(self, attr) + amount)

    def read(self, kind: str = "metadata", amount: int = 1) -> None:
        if kind == "index":
            self._add("index_reads", amount)
        elif kind == "body":
            self._add("body_reads", amount)
        elif kind == "metadata":
            self._add("metadata_reads", amount)
        else:
            raise ValueError(f"unknown read kind: {kind}")

    def write(self, kind: str = "metadata", amount: int = 1) -> None:
        if kind == "index":
            self._add("index_writes", amount)
        elif kind == "body":
            self._add("body_writes", amount)
        elif kind == "metadata":
            self._add("metadata_writes", amount)
        else:
            raise ValueError(f"unknown write kind: {kind}")

    @property
    def reads(self) -> int:
        return self.index_reads + self.body_reads + self.metadata_reads

    @property
    def writes(self) -> int:
        return self.index_writes + self.body_writes + self.metadata_writes

    @property
    def total(self) -> int:
        return self.reads + self.writes

    def snapshot(self) -> Dict[str, int]:
        with self.lock:
            return {
                "index_reads": self.index_reads,
                "body_reads": self.body_reads,
                "metadata_reads": self.metadata_reads,
                "reads": self.reads,
                "index_writes": self.index_writes,
                "body_writes": self.body_writes,
                "metadata_writes": self.metadata_writes,
                "writes": self.writes,
                "total_records": self.total,
            }

    def reset(self) -> Dict[str, int]:
        with self.lock:
            for name in (
                "index_reads",
                "body_reads",
                "metadata_reads",
                "index_writes",
                "body_writes",
                "metadata_writes",
            ):
                setattr(self, name, 0)
            return self.snapshot()
