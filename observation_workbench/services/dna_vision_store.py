"""Permanent memory of DNA + Vision ID: what was handled, and what Vision said.

Lives in its own database beside the other durable ones (never in the cache), because
losing it would spend the Vision allowance again. iNaturalist and Mushroom Observer
have separate reviewed lists.

A row is written as soon as an observation has been through Vision. ``needs_review``
rows are waiting for a person; every other status means "done, don't look again".
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from observation_workbench.services.dna_vision import SOURCE_INAT, SOURCE_MO

IDENTIFIED = "identified"  # posted automatically
APPROVED = "approved"  # posted after a person looked
CORRECTED = "corrected"  # an earlier ID was replaced
REMOVED = "removed"  # an earlier ID was deleted and nothing put in its place
SKIPPED = "skipped"
ALREADY = "already_identified"
NOT_ITS = "not_its"
NO_PHOTOS = "no_photos"
NEEDS_REVIEW = "needs_review"
# Identified together with its record on the other site, whose list shows it.
LINKED = "linked"

POSTED = (IDENTIFIED, APPROVED, CORRECTED)
STATUSES = (*POSTED, REMOVED, SKIPPED, ALREADY, NOT_ITS, NO_PHOTOS, NEEDS_REVIEW, LINKED)

_TABLES = {SOURCE_INAT: "reviewed_inat", SOURCE_MO: "reviewed_mo"}
_COLUMNS = (
    "status",
    "name",
    "taxon_id",
    "score",
    "evidence",
    "write_ref",
    "posted_at",
)


def _table_sql(table: str) -> str:
    return f"""
CREATE TABLE IF NOT EXISTS {table} (
    account TEXT NOT NULL,
    observation_id INTEGER NOT NULL,
    status TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    taxon_id INTEGER NOT NULL DEFAULT 0,
    score INTEGER,
    evidence TEXT NOT NULL DEFAULT '{{}}',
    write_ref TEXT NOT NULL DEFAULT '{{}}',
    posted_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (account, observation_id)
);
CREATE INDEX IF NOT EXISTS idx_{table}_status ON {table}(account, status, updated_at);
"""


_SCHEMA = (
    "".join(_table_sql(table) for table in _TABLES.values())
    + """
CREATE TABLE IF NOT EXISTS vision_answers (
    source TEXT NOT NULL,
    observation_id INTEGER NOT NULL,
    answer TEXT NOT NULL,
    asked_at REAL NOT NULL,
    PRIMARY KEY (source, observation_id)
);
CREATE TABLE IF NOT EXISTS genbank_sequences (
    accession TEXT PRIMARY KEY,
    bases TEXT NOT NULL,
    checked_at REAL NOT NULL
);
"""
)
# An accession can be public knowledge before NCBI releases the record.
_RECHECK_MISSING_AFTER = 30 * 24 * 60 * 60


@dataclass(frozen=True)
class ReviewedRow:
    source: str
    account: str
    observation_id: int
    status: str
    name: str
    taxon_id: int
    score: int | None
    evidence: dict[str, Any]
    # How to find the posted ID again: {"action_id": …} in the Identify journal, or
    # {"naming_id": …, "created": …} on Mushroom Observer.
    write_ref: dict[str, Any]
    posted_at: float | None
    updated_at: float


class DNAVisionStore:
    """Safe to use from the window and its workers; every call commits on its own."""

    def __init__(self, path: Path | None = None) -> None:
        if path is None:
            from PySide6.QtCore import QStandardPaths

            path = (
                Path(
                    QStandardPaths.writableLocation(
                        QStandardPaths.StandardLocation.AppDataLocation
                    )
                )
                / "dna_vision.db"
            )
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._transaction() as conn:
            conn.executescript(_SCHEMA)

    @contextmanager
    def _transaction(self):
        with self._lock:
            with self._conn:
                yield self._conn

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- reviewed lists -------------------------------------------------

    def known_ids(self, source: str, account: str, ids: Iterable[int]) -> set[int]:
        """Those already on the reviewed list or waiting for review."""
        wanted = [int(i) for i in ids]
        known: set[int] = set()
        with self._transaction() as conn:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                rows = conn.execute(
                    f"SELECT observation_id FROM {_TABLES[source]} WHERE account=? "
                    f"AND observation_id IN ({','.join('?' * len(chunk))})",
                    (_account(account), *chunk),
                )
                known.update(int(row[0]) for row in rows)
        return known

    def save(self, source: str, account: str, observation_id: int, **values: Any) -> None:
        """Insert a row, or change only the given columns of an existing one."""
        unknown = set(values) - set(_COLUMNS)
        if unknown:
            raise ValueError(f"Unknown reviewed-list columns: {sorted(unknown)}")
        if "status" in values and values["status"] not in STATUSES:
            raise ValueError(f"Unknown reviewed-list status: {values['status']}")
        for key in ("evidence", "write_ref"):
            if key in values:
                values[key] = json.dumps(values[key], ensure_ascii=False)
        now = time.time()
        columns = list(values)
        table = _TABLES[source]
        with self._transaction() as conn:
            changed = 0
            if columns:
                changed = conn.execute(
                    f"UPDATE {table} SET {', '.join(f'{c}=?' for c in columns)}, updated_at=? "
                    "WHERE account=? AND observation_id=?",
                    (*values.values(), now, _account(account), int(observation_id)),
                ).rowcount
            if not changed:
                if "status" not in values:
                    raise ValueError("A new reviewed-list row needs a status")
                conn.execute(
                    f"INSERT INTO {table} (account, observation_id, created_at, updated_at, "
                    f"{', '.join(columns)}) VALUES (?, ?, ?, ?, {', '.join('?' * len(columns))})",
                    (_account(account), int(observation_id), now, now, *values.values()),
                )

    def forget_linked(self, source: str, account: str, observation_id: int) -> None:
        """Let a run on that site look at the observation after all."""
        with self._transaction() as conn:
            conn.execute(
                f"DELETE FROM {_TABLES[source]} WHERE account=? AND observation_id=? AND status=?",
                (_account(account), int(observation_id), LINKED),
            )

    def get(self, source: str, account: str, observation_id: int) -> ReviewedRow | None:
        with self._transaction() as conn:
            row = conn.execute(
                f"SELECT * FROM {_TABLES[source]} WHERE account=? AND observation_id=?",
                (_account(account), int(observation_id)),
            ).fetchone()
        return _row(source, row) if row else None

    def rows(
        self, source: str, account: str, statuses: Iterable[str], limit: int = 200
    ) -> list[ReviewedRow]:
        """Most recently changed first."""
        wanted = tuple(statuses)
        with self._transaction() as conn:
            rows = conn.execute(
                f"SELECT * FROM {_TABLES[source]} WHERE account=? "
                f"AND status IN ({','.join('?' * len(wanted))}) "
                "ORDER BY updated_at DESC, observation_id DESC LIMIT ?",
                (_account(account), *wanted, int(limit)),
            ).fetchall()
        return [_row(source, row) for row in rows]

    def counts(self, source: str, account: str) -> dict[str, int]:
        with self._transaction() as conn:
            rows = conn.execute(
                f"SELECT status, COUNT(*) FROM {_TABLES[source]} WHERE account=? GROUP BY status",
                (_account(account),),
            ).fetchall()
        return {str(row[0]): int(row[1]) for row in rows}

    # -- Vision's answers -----------------------------------------------

    def vision_answer(self, source: str, observation_id: int) -> dict[str, Any] | None:
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT answer FROM vision_answers WHERE source=? AND observation_id=?",
                (source, int(observation_id)),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save_vision_answer(
        self, source: str, observation_id: int, answer: Mapping[str, Any]
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO vision_answers VALUES (?, ?, ?, ?)",
                (source, int(observation_id), json.dumps(answer, ensure_ascii=False), time.time()),
            )


    # -- GenBank ---------------------------------------------------------

    def genbank_sequences(self, accessions: Iterable[str]) -> dict[str, str]:
        """What is known: bases, or "" for one that NCBI recently didn't have."""
        wanted = list(accessions)
        known: dict[str, str] = {}
        with self._transaction() as conn:
            for start in range(0, len(wanted), 500):
                chunk = wanted[start : start + 500]
                rows = conn.execute(
                    "SELECT accession, bases FROM genbank_sequences WHERE accession IN "
                    f"({','.join('?' * len(chunk))}) AND (bases != '' OR checked_at > ?)",
                    (*chunk, time.time() - _RECHECK_MISSING_AFTER),
                )
                known.update((str(r[0]), str(r[1])) for r in rows)
        return known

    def save_genbank_sequences(self, sequences: Mapping[str, str]) -> None:
        now = time.time()
        with self._transaction() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO genbank_sequences VALUES (?, ?, ?)",
                [(accession, bases, now) for accession, bases in sequences.items()],
            )


def _account(login: str) -> str:
    return str(login).strip().casefold()


def _json(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _row(source: str, row: sqlite3.Row) -> ReviewedRow:
    return ReviewedRow(
        source=source,
        account=row["account"],
        observation_id=int(row["observation_id"]),
        status=row["status"],
        name=row["name"],
        taxon_id=int(row["taxon_id"] or 0),
        score=None if row["score"] is None else int(row["score"]),
        evidence=_json(row["evidence"]),
        write_ref=_json(row["write_ref"]),
        posted_at=row["posted_at"],
        updated_at=float(row["updated_at"]),
    )
