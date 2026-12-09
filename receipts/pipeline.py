"""Batch pipeline: read every document, find duplicates, then decide each one."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .dedupe import Doc, find_duplicates, find_same_label_twice
from .models import Decision, Extraction
from .reader import ReadError, Reader, file_hash
from .rules import DocContext, Settings, decide


@dataclass
class Incoming:
    doc_id: str
    path: Path
    received_date: Optional[str] = None
    extra_pages: list[Path] = field(default_factory=list)


@dataclass
class Outcome:
    doc_id: str
    extraction: Optional[Extraction]
    decision: Optional[Decision]
    error: Optional[str] = None


def read_all(reader: Reader, incoming: list[Incoming], workers: int = 4) -> dict[str, Extraction | ReadError]:
    def one(inc: Incoming):
        try:
            return inc.doc_id, reader.read(inc.path, inc.extra_pages)
        except ReadError as e:
            return inc.doc_id, e

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return dict(pool.map(one, incoming))


def decide_all(
    incoming: list[Incoming], extractions: dict[str, Extraction | ReadError], period: str, settings: Settings = Settings()
) -> list[Outcome]:
    docs = [
        Doc(doc_id=inc.doc_id, order=i, ex=extractions[inc.doc_id], file_hash=file_hash(inc.path))
        for i, inc in enumerate(incoming)
        if isinstance(extractions.get(inc.doc_id), Extraction)
    ]
    dups = find_duplicates(docs)
    same_label = find_same_label_twice(docs, period, exclude=set(dups))

    out: list[Outcome] = []
    for inc in incoming:
        ex = extractions.get(inc.doc_id)
        if not isinstance(ex, Extraction):
            out.append(Outcome(inc.doc_id, None, None, error=str(ex) if ex else "not read"))
            continue
        ctx = DocContext(
            doc_id=inc.doc_id,
            received_date=inc.received_date,
            period=period,
            duplicate_of=dups.get(inc.doc_id),
            same_label_twice=inc.doc_id in same_label,
        )
        out.append(Outcome(inc.doc_id, ex, decide(ex, ctx, settings)))
    return out
