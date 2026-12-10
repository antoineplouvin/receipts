"""The app's own records (SQLite + file archive).

Every document keeps its original file, what was read, what the rules decided, what a
person changed on the review screen, and what was sent to Pennylane, with a history of
events. Pennylane is only an output: this store is the full record (Antoine, 9 Dec 2026).
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterator, Optional

from .models import Decision, Extraction
from .reader import file_hash


class State(str, Enum):
    received = "received"  # stored, not read yet
    read = "read"  # extraction done, not decided
    needs_review = "needs_review"  # doubtful: waits on the review screen
    ready = "ready"  # decided, nothing doubtful: can go to Pennylane
    validated = "validated"  # a person approved it on the review screen
    sent = "sent"  # in Pennylane
    set_aside = "set_aside"  # duplicate / non-receipt: kept, never sent
    failed = "failed"  # could not be read (error kept)


class PaymentChoice(str, Enum):
    company_card = "company_card"
    own_money = "own_money"
    not_paid = "not_paid"


SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  source TEXT NOT NULL,            -- email | capture | upload | reply
  mailbox TEXT,                    -- receipts | invoices
  sender TEXT,                     -- email address or person name
  captured_by TEXT,                -- known person who sent it
  subject TEXT,
  received_date TEXT,              -- YYYY-MM-DD
  payment_choice TEXT,
  vehicle_plate TEXT,
  card_transaction_id TEXT,        -- payment preselected from a reminder link
  file_path TEXT NOT NULL,         -- relative to the archive root
  file_hash TEXT NOT NULL,
  extra_pages TEXT NOT NULL DEFAULT '[]',
  parent_id TEXT,                  -- the email a document was extracted from
  state TEXT NOT NULL,
  extraction TEXT,
  decision TEXT,
  review TEXT,                     -- changes made by a person on the review screen
  pennylane TEXT,                  -- ids returned by Pennylane
  error TEXT
);
CREATE INDEX IF NOT EXISTS documents_state ON documents(state);
CREATE INDEX IF NOT EXISTS documents_hash ON documents(file_hash);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  doc_id TEXT NOT NULL,
  at TEXT NOT NULL,
  who TEXT,
  kind TEXT NOT NULL,
  detail TEXT
);
CREATE INDEX IF NOT EXISTS events_doc ON events(doc_id);
CREATE TABLE IF NOT EXISTS emails (
  key TEXT PRIMARY KEY,            -- Message-ID (or hash of the raw e-mail)
  at TEXT NOT NULL,
  eml_path TEXT NOT NULL,
  mailbox TEXT,
  documents INTEGER NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class Document:
    id: str
    source: str
    file_path: str
    file_hash: str
    state: State
    created_at: str = ""
    updated_at: str = ""
    mailbox: Optional[str] = None
    sender: Optional[str] = None
    captured_by: Optional[str] = None
    subject: Optional[str] = None
    received_date: Optional[str] = None
    payment_choice: Optional[str] = None
    vehicle_plate: Optional[str] = None
    card_transaction_id: Optional[str] = None
    extra_pages: list = field(default_factory=list)
    parent_id: Optional[str] = None
    extraction: Optional[Extraction] = None
    decision: Optional[Decision] = None
    review: dict = field(default_factory=dict)
    pennylane: dict = field(default_factory=dict)
    error: Optional[str] = None


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        (self.root / "archive").mkdir(parents=True, exist_ok=True)
        self.db_path = self.root / "receipts.sqlite"
        with self._conn() as c:
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.db_path, timeout=30)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        try:
            yield c
            c.commit()
        finally:
            c.close()

    # ------------------------------------------------------------------ files

    def archive_file(self, src: Path, received_date: Optional[str] = None) -> tuple[str, str]:
        """Copy a file into the archive (by content hash). Returns (relative path, hash)."""
        digest = file_hash(src)
        month = (received_date or now())[:7].replace("-", "/")
        rel = Path("archive") / month / f"{digest[:16]}{src.suffix.lower()}"
        dest = self.root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            shutil.copy2(src, dest)
            dest.chmod(0o600)
        return str(rel), digest

    def path(self, doc: Document) -> Path:
        return self.root / doc.file_path

    # ------------------------------------------------------------------ documents

    def add(self, src: Path, source: str, received_date: Optional[str] = None, **fields: Any) -> Document:
        rel, digest = self.archive_file(src, received_date)
        extra = [self.archive_file(Path(p), received_date)[0] for p in fields.pop("extra_pages", [])]
        doc = Document(id=uuid.uuid4().hex, source=source, file_path=rel, file_hash=digest, state=State.received,
                       received_date=received_date or now()[:10], extra_pages=extra, **fields)
        doc.created_at = doc.updated_at = now()
        with self._conn() as c:
            c.execute(
                """INSERT INTO documents (id, created_at, updated_at, source, mailbox, sender, captured_by, subject,
                   received_date, payment_choice, vehicle_plate, card_transaction_id, file_path, file_hash, extra_pages,
                   parent_id, state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (doc.id, doc.created_at, doc.updated_at, doc.source, doc.mailbox, doc.sender, doc.captured_by, doc.subject,
                 doc.received_date, doc.payment_choice, doc.vehicle_plate, doc.card_transaction_id, doc.file_path,
                 doc.file_hash, json.dumps(doc.extra_pages), doc.parent_id, doc.state.value),
            )
        self.log(doc.id, "received", {"source": source, "sender": fields.get("sender")})
        return doc

    def _row(self, r: sqlite3.Row) -> Document:
        def j(v, default):
            return json.loads(v) if v else default

        return Document(
            id=r["id"], source=r["source"], file_path=r["file_path"], file_hash=r["file_hash"], state=State(r["state"]),
            created_at=r["created_at"], updated_at=r["updated_at"], mailbox=r["mailbox"], sender=r["sender"],
            captured_by=r["captured_by"], subject=r["subject"], received_date=r["received_date"],
            payment_choice=r["payment_choice"], vehicle_plate=r["vehicle_plate"],
            card_transaction_id=r["card_transaction_id"], extra_pages=j(r["extra_pages"], []), parent_id=r["parent_id"],
            extraction=Extraction.model_validate(j(r["extraction"], None)) if r["extraction"] else None,
            decision=Decision.model_validate(j(r["decision"], None)) if r["decision"] else None,
            review=j(r["review"], {}), pennylane=j(r["pennylane"], {}), error=r["error"],
        )

    def get(self, doc_id: str) -> Optional[Document]:
        with self._conn() as c:
            r = c.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
        return self._row(r) if r else None

    def list(self, state: Optional[State | list[State]] = None, since: Optional[str] = None) -> list[Document]:
        q, args = "SELECT * FROM documents WHERE 1=1", []
        if state is not None:
            states = state if isinstance(state, list) else [state]
            q += f" AND state IN ({','.join('?' * len(states))})"
            args += [s.value for s in states]
        if since:
            q += " AND received_date >= ?"
            args.append(since)
        q += " ORDER BY received_date, created_at"
        with self._conn() as c:
            return [self._row(r) for r in c.execute(q, args).fetchall()]

    def find_by_hash(self, digest: str) -> list[Document]:
        with self._conn() as c:
            return [self._row(r) for r in c.execute("SELECT * FROM documents WHERE file_hash=?", (digest,)).fetchall()]

    def update(self, doc: Document, who: Optional[str] = None, event: Optional[str] = None, detail: Any = None) -> None:
        doc.updated_at = now()
        with self._conn() as c:
            c.execute(
                """UPDATE documents SET updated_at=?, state=?, captured_by=?, payment_choice=?, vehicle_plate=?,
                   extraction=?, decision=?, review=?, pennylane=?, error=? WHERE id=?""",
                (doc.updated_at, doc.state.value, doc.captured_by, doc.payment_choice, doc.vehicle_plate,
                 doc.extraction.model_dump_json() if doc.extraction else None,
                 doc.decision.model_dump_json() if doc.decision else None,
                 json.dumps(doc.review, ensure_ascii=False), json.dumps(doc.pennylane, ensure_ascii=False), doc.error, doc.id),
            )
        if event:
            self.log(doc.id, event, detail, who)

    def log(self, doc_id: str, kind: str, detail: Any = None, who: Optional[str] = None) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO events (doc_id, at, who, kind, detail) VALUES (?,?,?,?,?)",
                      (doc_id, now(), who, kind, json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None))

    def history(self, doc_id: str) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute("SELECT at, who, kind, detail FROM events WHERE doc_id=? ORDER BY id", (doc_id,))]

    # ------------------------------------------------------------------ e-mails

    def seen_email(self, key: str) -> bool:
        with self._conn() as c:
            return c.execute("SELECT 1 FROM emails WHERE key=?", (key,)).fetchone() is not None

    def remember_email(self, key: str, eml_path: str, mailbox: Optional[str], documents: int) -> None:
        with self._conn() as c:
            c.execute("INSERT OR IGNORE INTO emails (key, at, eml_path, mailbox, documents) VALUES (?,?,?,?,?)",
                      (key, now(), eml_path, mailbox, documents))
