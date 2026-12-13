"""E-mail intake, store and work loop on made-up e-mails (no real documents or amounts)."""

import os
from email.message import EmailMessage

from receipts.intake import build_forward, forward_subject, mailbox_of, parse_email
from receipts.models import DocType, Extraction, Folder, Item, ItemKind, VatLine
from receipts.rules import Person, Settings
from receipts.service import App
from receipts.store import State, Store


def ex(**kw) -> Extraction:
    base = dict(doc_type=DocType.invoice, is_expense_evidence=True, supplier_name="Supplier", supplier_country="FR",
                issue_date="2026-10-10", currency="EUR", total_incl_vat=120.0, total_excl_vat=100.0, vat_total=20.0,
                vat_country="FR", summary_fr="test", document_number="F-100",
                vat_lines=[VatLine(rate_percent=20, base_excl_vat=100.0, vat_amount=20.0)],
                items=[Item(description="x", amount_incl_vat=120.0, kind=ItemKind.service)])
    base.update(kw)
    return Extraction(**base)


def email(subject="Facture", attachments=(), html=None, to="receipts@example.test", frm="Antoine Plouvin <a@example.test>",
          msg_id="<1@example.test>"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = frm, to, subject, msg_id
    m["Date"] = "Mon, 12 Oct 2026 10:00:00 +0200"
    m.set_content("Bonjour")
    if html:
        m.add_alternative(html, subtype="html")
    for name, ctype, data in attachments:
        maintype, subtype = ctype.split("/")
        m.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return m


PDF = b"%PDF-1.4 made-up"
PHOTO = os.urandom(30_000)
LOGO = os.urandom(2_000)


def test_attachments_kept_logos_skipped():
    mail = parse_email(email(attachments=[("f.pdf", "application/pdf", PDF), ("ticket.jpg", "image/jpeg", PHOTO),
                                          ("logo.png", "image/png", LOGO)]).as_bytes())
    assert [d.suffix for d in mail.documents] == [".pdf", ".jpg"] and not mail.body_used_as_document
    assert mail.sender == "a@example.test" and mail.date == "2026-10-12"


def test_body_is_the_document_when_no_attachment():
    mail = parse_email(email(html="<p>Booking 123, total 10,00 EUR</p>").as_bytes())
    assert mail.body_used_as_document and mail.documents[0].suffix == ".html"
    assert b"Booking 123" in mail.documents[0].data and b"Subject: Facture" in mail.documents[0].data


def test_attachment_inside_forwarded_email():
    inner = email(attachments=[("f.pdf", "application/pdf", PDF)], msg_id="<inner@x>")
    outer = EmailMessage()
    outer["From"], outer["To"], outer["Subject"] = "a@example.test", "receipts@example.test", "Fwd: Facture"
    outer.set_content("voir ci-joint")
    outer.add_attachment(inner)
    mail = parse_email(outer.as_bytes())
    assert [d.suffix for d in mail.documents] == [".pdf"]


def test_mailbox_and_forward_subject():
    raw = email(to="invoices@example.test").as_bytes()
    assert mailbox_of(raw) == "invoices"
    e = ex(total_incl_vat=1234.5, due_date="2026-12-15")
    assert forward_subject("Facture 42", e) == "[À payer 1 234,50 EUR – échéance 15/12/2026] Facture 42"
    assert "non indiquée" in forward_subject("x", ex())
    fwd = build_forward(parse_email(raw), e, "app@example.test", ["b@example.test"])
    assert fwd["Subject"].startswith("[À payer") and any(p.get_content_type() == "message/rfc822" for p in fwd.iter_attachments())


class FakeReader:
    def __init__(self, by_suffix):
        self.by_suffix = by_suffix

    def read(self, path, extra_pages=None):
        return self.by_suffix[path.suffix]


def test_loop_from_email_to_ready_and_duplicates(tmp_path):
    store = Store(tmp_path)
    settings = Settings(people=[Person("Antoine Plouvin", "owner")])
    app = App(store, FakeReader({".pdf": ex(), ".jpg": ex(doc_type=DocType.card_slip, document_number=None)}), settings)
    raw = email(attachments=[("f.pdf", "application/pdf", PDF), ("slip.jpg", "image/jpeg", PHOTO)]).as_bytes()
    mail, docs = app.ingest_email(raw, "receipts")
    assert len(docs) == 2 and docs[0].captured_by == "Antoine Plouvin"
    assert app.ingest_email(raw, "receipts")[1] == []  # same e-mail again: nothing added
    assert app.read_pending() == 2
    app.decide_recent(days=100000)
    states = {store.get(d.id).file_path.endswith(".pdf"): store.get(d.id).state for d in docs}
    assert states == {True: State.ready, False: State.set_aside}  # the card slip duplicates the invoice
    assert [h["kind"] for h in store.history(docs[0].id)] == ["received", "read", "decided"]


def test_validated_documents_are_not_redecided(tmp_path):
    store = Store(tmp_path)
    app = App(store, FakeReader({".pdf": ex()}), Settings())
    _, (doc,) = app.ingest_email(email(attachments=[("f.pdf", "application/pdf", PDF)]).as_bytes())
    app.read_pending()
    app.decide_recent(days=100000)
    doc = store.get(doc.id)
    app.validate(doc, "Antoine", {"folder": Folder.without_vat, "vat_recoverable": 0.0})
    app.decide_recent(days=100000)
    doc = store.get(doc.id)
    assert doc.state == State.validated and doc.decision.folder == Folder.without_vat


def test_imap_start_date_and_two_mailboxes(monkeypatch):
    from receipts import worker
    from receipts.intake import _imap_since

    assert _imap_since("2026-12-01") == "01-Dec-2026"
    for k, v in {"IMAP_HOST": "h", "IMAP_RECEIPTS_USER": "r", "IMAP_RECEIPTS_PASSWORD": "x",
                 "IMAP_INVOICES_USER": "i", "IMAP_INVOICES_PASSWORD": "y"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("IMAP_USER", raising=False)
    assert worker.mailboxes() == [("receipts", "r", "x"), ("invoices", "i", "y")]
