"""E-mail intake (SPEC §4.1): receipts@ (already paid) and invoices@ (to pay).

Each e-mail is archived as it came (.eml). Its documents are:
- every PDF / image attachment, also inside forwarded e-mails (message/rfc822), skipping
  logos and signature pictures;
- the e-mail body itself when there is no usable attachment (booking confirmations,
  online receipts).

For invoices@ the app still forwards the e-mail to Antoine and Linda, with the amount and
the due date added at the front of the subject.
"""

from __future__ import annotations

import imaplib
import re
import smtplib
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Iterator, Optional

from .models import Extraction

DOC_TYPES = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/heic": ".heic",
    "image/heif": ".heic",
    "image/webp": ".webp",
    "image/tiff": ".tif",
}
EXT_TYPES = {".pdf", ".jpg", ".jpeg", ".png", ".heic", ".webp", ".tif", ".tiff"}
MIN_IMAGE_BYTES = 20_000  # smaller pictures are logos, signatures, tracking pixels


@dataclass
class Part:
    filename: str
    suffix: str
    data: bytes


@dataclass
class IncomingEmail:
    message_id: str
    sender: str  # e-mail address of whoever sent it to the app (may be a forward)
    sender_name: str
    subject: str
    date: Optional[str]  # YYYY-MM-DD
    documents: list[Part] = field(default_factory=list)
    body_used_as_document: bool = False
    raw: bytes = b""


def _safe(name: str) -> str:
    name = re.sub(r"[^\w.\- ]+", "_", name, flags=re.UNICODE).strip() or "document"
    return name[:120]


def _attachments(msg: EmailMessage) -> Iterator[Part]:
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        filename = part.get_filename() or ""
        suffix = Path(filename).suffix.lower()
        if ctype == "application/octet-stream" and suffix in EXT_TYPES:
            ctype = "application/pdf" if suffix == ".pdf" else "image/jpeg"
        if ctype not in DOC_TYPES and suffix not in EXT_TYPES:
            continue
        data = part.get_payload(decode=True) or b""
        if not data:
            continue
        if ctype.startswith("image/") and len(data) < MIN_IMAGE_BYTES:
            continue
        if part.get_content_disposition() == "inline" and ctype.startswith("image/") and not filename:
            continue
        yield Part(_safe(filename or f"document{DOC_TYPES.get(ctype, suffix)}"), suffix if suffix in EXT_TYPES else DOC_TYPES[ctype], data)


def _body(msg: EmailMessage) -> Optional[Part]:
    """The richest body of the e-mail (HTML preferred), with the headers that give context."""
    body = msg.get_body(preferencelist=("html", "plain"))
    if body is None:
        return None
    text = body.get_content()
    if not text or not text.strip():
        return None
    head = f"From: {msg.get('From', '')}\nDate: {msg.get('Date', '')}\nSubject: {msg.get('Subject', '')}\n\n"
    if body.get_content_subtype() == "html":
        import html

        return Part("email.html", ".html", (f"<pre>{html.escape(head)}</pre>" + text).encode("utf-8"))
    return Part("email.txt", ".txt", (head + text).encode("utf-8"))


def parse_email(raw: bytes) -> IncomingEmail:
    msg: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)
    name, addr = parseaddr(str(msg.get("From", "")))
    try:
        date = parsedate_to_datetime(str(msg["Date"])).date().isoformat() if msg["Date"] else None
    except (TypeError, ValueError):
        date = None
    mail = IncomingEmail(message_id=str(msg.get("Message-ID", "")).strip(), sender=addr.lower(), sender_name=name,
                         subject=str(msg.get("Subject", "")), date=date, raw=raw)
    mail.documents = list(_attachments(msg))
    if not mail.documents:
        body = _body(msg)
        if body:
            mail.documents = [body]
            mail.body_used_as_document = True
    return mail


# ---------------------------------------------------------------------------------- invoices@ forward


def _fr_amount(x: float) -> str:
    return f"{x:,.2f}".replace(",", " ").replace(".", ",")


def forward_subject(subject: str, ex: Optional[Extraction]) -> str:
    """'[À payer 1 234,56 EUR – échéance 15/12/2026] <original subject>'."""
    bits = []
    if ex and ex.total_incl_vat is not None:
        bits.append(f"{_fr_amount(ex.total_incl_vat)} {(ex.currency or 'EUR').upper()}")
    if ex and ex.due_date:
        y, m, d = ex.due_date.split("-")
        bits.append(f"échéance {d}/{m}/{y}")
    elif ex:
        bits.append("échéance non indiquée")
    tag = "À payer" + (" " + " – ".join(bits) if bits else "")
    return f"[{tag}] {subject}".strip()


def build_forward(mail: IncomingEmail, ex: Optional[Extraction], from_addr: str, to: list[str]) -> EmailMessage:
    """Forward the original e-mail as an attachment (nothing lost), with the new subject."""
    out = EmailMessage()
    out["From"] = from_addr
    out["To"] = ", ".join(to)
    out["Subject"] = forward_subject(mail.subject, ex)
    lines = [f"Reçu sur invoices@ de {mail.sender_name} <{mail.sender}>".replace("de  <", "de <")]
    if ex:
        lines.append(f"Fournisseur : {ex.supplier_name or '?'}")
        if ex.document_number:
            lines.append(f"Facture n° : {ex.document_number}")
    lines.append("Le message d'origine est joint.")
    out.set_content("\n".join(lines))
    out.add_attachment(mail.raw, maintype="message", subtype="rfc822", filename="original.eml")
    return out


def send_mail(msg: EmailMessage, host: str, port: int, user: str, password: str) -> None:
    with smtplib.SMTP_SSL(host, port, timeout=60) as s:
        s.login(user, password)
        s.send_message(msg)


# ---------------------------------------------------------------------------------- IMAP


DONE_KEYWORD = "ReceiptsApp"  # IMAP keyword the app puts on what it has stored; \Seen is left to people


def _imap_since(day: str) -> str:
    from datetime import date

    d = date.fromisoformat(day)
    return f"{d.day:02d}-{['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][d.month - 1]}-{d.year}"


def _keywords_ok(m: imaplib.IMAP4) -> bool:
    """True when the selected folder accepts custom keywords (PERMANENTFLAGS has \\*). Otherwise the app
    falls back to \\Seen, so mail is still never fetched twice."""
    _, data = m.response("PERMANENTFLAGS")
    return any(b"\\*" in (d or b"") for d in data or [])


def fetch_unseen(host: str, user: str, password: str, folder: str = "INBOX", port: int = 993,
                 since: Optional[str] = None) -> Iterator[tuple[bytes, bytes]]:
    """Yield (uid, raw message) for messages the app has not stored yet (no DONE_KEYWORD), received on or
    after `since` (YYYY-MM-DD), so years of old mail are never read. Messages are fetched with PEEK: their
    read/unread state is untouched. The caller marks each one with `mark_done` only after it is safely
    stored, so nothing is lost on a crash."""
    with imaplib.IMAP4_SSL(host, port) as m:
        m.login(user, password)
        m.select(folder)
        crit = (["UNKEYWORD", DONE_KEYWORD] if _keywords_ok(m) else ["UNSEEN"]) + (["SINCE", _imap_since(since)] if since else [])
        typ, data = m.uid("SEARCH", None, *crit)
        for uid in (data[0] or b"").split():
            typ, msg = m.uid("FETCH", uid, "(BODY.PEEK[])")
            if typ == "OK" and msg and isinstance(msg[0], tuple):
                yield uid, msg[0][1]


def mark_done(host: str, user: str, password: str, uids: list[bytes], folder: str = "INBOX", port: int = 993) -> None:
    if not uids:
        return
    with imaplib.IMAP4_SSL(host, port) as m:
        m.login(user, password)
        m.select(folder)
        flag = DONE_KEYWORD if _keywords_ok(m) else "\\Seen"
        m.uid("STORE", b",".join(uids), "+FLAGS", f"({flag})")


def mailbox_of(raw: bytes) -> Optional[str]:
    """receipts | invoices, from the address the e-mail was sent to (redirects keep it in To/Delivered-To)."""
    msg = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
    addrs = " ".join(a for _, a in getaddresses(msg.get_all("Delivered-To", []) + msg.get_all("To", []) + msg.get_all("Cc", [])
                                                 + msg.get_all("X-Original-To", []))).lower()
    if "invoices@" in addrs:
        return "invoices"
    if "receipts@" in addrs:
        return "receipts"
    return None
