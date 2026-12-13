"""The app's work loop: take documents in, read them, decide, and send what is clear.

    ingest_email  -> documents in the store (state "received")
    read_pending  -> extraction (Claude)                       ("read" / "failed")
    decide_recent -> rules over a window, with duplicates      ("needs_review" / "ready" / "set_aside")
    send_ready    -> Pennylane (sandbox until 2027)             ("sent")

Documents that a person validated or that were already sent are never re-decided.
"""

from __future__ import annotations

import hashlib
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from .dedupe import Doc, find_duplicates, find_same_label_twice
from .intake import IncomingEmail, parse_email
from .models import Extraction, Folder
from .reader import BudgetReached, ReadError, Reader
from .rules import DocContext, Settings, decide, match_person
from .store import Document, State, Store

FINAL = {State.validated, State.sent}


class App:
    def __init__(self, store: Store, reader: Optional[Reader], settings: Settings):
        self.store, self.reader, self.settings = store, reader, settings

    # ------------------------------------------------------------------ intake

    def ingest_email(self, raw: bytes, mailbox: Optional[str] = None) -> tuple[IncomingEmail, list[Document]]:
        """Archive the e-mail and add its documents. The same e-mail twice adds nothing."""
        mail = parse_email(raw)
        key = mail.message_id or hashlib.sha256(raw).hexdigest()
        if self.store.seen_email(key):
            return mail, []
        received = mail.date or date.today().isoformat()
        person = match_person(mail.sender_name, self.settings.people) if mail.sender_name else None
        docs: list[Document] = []
        with tempfile.TemporaryDirectory() as tmp:
            eml = Path(tmp) / "message.eml"
            eml.write_bytes(raw)
            eml_rel, _ = self.store.archive_file(eml, received)
            for i, part in enumerate(mail.documents):
                f = Path(tmp) / f"{i}{part.suffix}"
                f.write_bytes(part.data)
                docs.append(self.store.add(f, "email", received, mailbox=mailbox, sender=mail.sender,
                                           captured_by=person.name if person else None, subject=mail.subject[:500],
                                           parent_id=eml_rel))
        self.store.remember_email(key, eml_rel, mailbox, len(docs))
        return mail, docs

    # ------------------------------------------------------------------ reading

    def read_pending(self) -> int:
        n = 0
        for doc in self.store.list(State.received):
            try:
                doc.extraction = self.reader.read(self.store.path(doc), [self.store.root / p for p in doc.extra_pages])
                doc.state, doc.error = State.read, None
                self.store.update(doc, event="read")
            except BudgetReached as e:  # stop for now; the documents stay "received" and are read later
                import logging

                logging.getLogger("receipts").warning("reading paused: %s", e)
                break
            except (ReadError, OSError, ValueError) as e:
                doc.state, doc.error = State.failed, str(e)[:1000]
                self.store.update(doc, event="read_failed", detail=doc.error)
            n += 1
        return n

    # ------------------------------------------------------------------ rules

    def decide_recent(self, days: int = 100) -> int:
        """Decide every open document received in the last `days`, looking for duplicates
        among all documents of that window (sent ones included: a late copy of a sent
        invoice is a duplicate)."""
        since = (date.today() - timedelta(days=days)).isoformat()
        docs = [d for d in self.store.list(since=since) if d.extraction]
        # Final documents first, so that a new copy is the one set aside.
        docs.sort(key=lambda d: (d.state not in FINAL, d.received_date or "", d.created_at))
        dedupe_docs = [Doc(d.id, i, d.extraction, d.file_hash) for i, d in enumerate(docs)]
        dups = find_duplicates(dedupe_docs)
        n = 0
        for d in docs:
            if d.state in FINAL:
                continue
            period = (d.received_date or date.today().isoformat())[:7]
            same_label = find_same_label_twice([x for x in dedupe_docs if (x.ex.issue_date or "").startswith(period)],
                                               period, exclude=set(dups))
            ctx = DocContext(doc_id=d.id, received_date=d.received_date, period=period, duplicate_of=dups.get(d.id),
                             same_label_twice=d.id in same_label, vehicle_plate=d.vehicle_plate, captured_by=d.captured_by)
            dec = decide(d.extraction, ctx, self.settings)
            new_state = (State.needs_review if dec.needs_review
                         else State.set_aside if dec.folder == Folder.duplicate_or_non_receipt else State.ready)
            if d.decision != dec or d.state != new_state:
                d.decision, d.state = dec, new_state
                self.store.update(d, event="decided", detail={"folder": dec.folder.value, "status": dec.status.value,
                                                              "flags": [f.value for f in dec.flags]})
                n += 1
        return n

    # ------------------------------------------------------------------ review screen

    def validate(self, doc: Document, who: str, changes: Optional[dict] = None) -> None:
        """A person approves a document, possibly after correcting it (folder, amounts...)."""
        if changes:
            doc.review = {**doc.review, **changes}
            if doc.decision:
                doc.decision = doc.decision.model_copy(update={k: v for k, v in changes.items()
                                                               if k in type(doc.decision).model_fields})
        doc.state = State.set_aside if doc.decision and doc.decision.folder == Folder.duplicate_or_non_receipt else State.validated
        self.store.update(doc, who=who, event="validated", detail=changes or {})

    # ------------------------------------------------------------------ output

    def send_ready(self, client, accounts: Optional[dict] = None, limit: Optional[int] = None,
                   received_from: Optional[str] = None) -> int:
        """Send ready and validated documents. `received_from` (YYYY-MM-DD): skip documents received earlier
        (for the real company: those already reached Pennylane through the old mailbox forwards)."""
        from .pennylane import plan_import

        n = 0
        for doc in self.store.list([State.ready, State.validated]):
            if limit is not None and n >= limit:
                break
            if received_from and (doc.received_date or "") < received_from:
                continue
            plan = plan_import(doc.id, doc.extraction, doc.decision)
            if plan is None:
                continue
            res = client.import_invoice(plan, self.store.path(doc), accounts)
            inv = res["invoice"]
            doc.pennylane = {"company_id": client.company_id, "supplier_invoice_id": inv["id"],
                             "accounting_status": inv.get("accounting_status"), "incomplete": plan.incomplete_reasons}
            doc.state = State.sent
            self.store.update(doc, event="sent", detail=doc.pennylane)
            n += 1
        return n
