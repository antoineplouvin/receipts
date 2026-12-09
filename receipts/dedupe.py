"""Find duplicates across documents (SPEC §5).

Seen in October 2026: the same booking sent twice, a booking plus its payment
receipt, an invoice plus its receipt, an order confirmation plus the ticket.
For each group we keep the most complete document and mark the others.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional

from .models import DocType, Extraction
from .rules import NON_RECEIPT_TYPES

# Lower = better document to keep.
KEEP_RANK = {
    DocType.invoice: 0,
    DocType.receipt: 1,
    DocType.booking_confirmation: 2,
    DocType.card_slip: 3,
    DocType.order_confirmation: 4,
    DocType.payment_receipt: 5,
}
WEAK_TYPES = {DocType.order_confirmation, DocType.payment_receipt, DocType.card_slip}


@dataclass
class Doc:
    doc_id: str
    order: int  # arrival order: on a tie the first one received is kept
    ex: Extraction
    file_hash: Optional[str] = None


def norm_ref(ref: Optional[str]) -> Optional[str]:
    if not ref:
        return None
    r = re.sub(r"[^0-9A-Za-z]", "", ref).upper()
    # Drop pure-letter or very short tokens ("TICKET", "123"): too weak to prove identity.
    if len(r) < 5 or not re.search(r"\d", r):
        return None
    return r


def norm_name(name: Optional[str]) -> str:
    if not name:
        return ""
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\b(sarl|sas|sa|ltd|limited|gmbh|spa|s\.p\.a|srl|inc|llc|bv|nv|ag|uc|eu)\b", " ", s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s.split(" ")[0] if s else ""


def _same_amount(a: Extraction, b: Extraction) -> bool:
    if a.total_incl_vat is None or b.total_incl_vat is None:
        return True
    return abs(a.total_incl_vat - b.total_incl_vat) <= 0.01


def _ids(ex: Extraction) -> set[str]:
    """The document's own identifiers (its number, its booking/order number)."""
    return {r for r in (norm_ref(ex.document_number), norm_ref(ex.booking_reference)) if r}


def _linked(a: Extraction, b: Extraction) -> bool:
    """Same identifier, or one document refers to the other's identifier. Two documents that
    merely refer to the same thing (e.g. the same customer/subscription id on monthly
    receipts) are NOT linked."""
    ra, rb = norm_ref(a.refers_to_document_number), norm_ref(b.refers_to_document_number)
    return bool(_ids(a) & _ids(b)) or (ra in _ids(b) if ra else False) or (rb in _ids(a) if rb else False)


def find_duplicates(docs: list[Doc]) -> dict[str, str]:
    """Return {duplicate doc_id: kept doc_id}."""
    candidates = [d for d in docs if d.ex.is_expense_evidence and d.ex.doc_type not in NON_RECEIPT_TYPES and d.ex.doc_type != DocType.fine_or_penalty]
    parent = {d.doc_id: d.doc_id for d in candidates}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    for i, a in enumerate(candidates):
        for b in candidates[i + 1 :]:
            same = False
            if a.file_hash and a.file_hash == b.file_hash:
                same = True
            elif _linked(a.ex, b.ex) and (_same_amount(a.ex, b.ex) or {a.ex.doc_type, b.ex.doc_type} & WEAK_TYPES):
                same = True
            elif (
                norm_name(a.ex.supplier_name) and norm_name(a.ex.supplier_name) == norm_name(b.ex.supplier_name)
                and a.ex.issue_date and a.ex.issue_date == b.ex.issue_date
                and a.ex.total_incl_vat is not None and _same_amount(a.ex, b.ex)
                and (
                    # a confirmation/slip next to the real document: their numbers naturally differ
                    (len({a.ex.doc_type, b.ex.doc_type} & WEAK_TYPES) == 1 and a.ex.doc_type != b.ex.doc_type)
                    # two documents of the same kind: only without conflicting numbers
                    or (a.ex.doc_type == b.ex.doc_type and not (_ids(a.ex) and _ids(b.ex) and not (_ids(a.ex) & _ids(b.ex))))
                )
            ):
                # No shared reference, but same supplier, day and amount, and one of them is only a
                # confirmation / slip (e.g. vignette ticket + its order confirmation).
                same = True
            if same:
                union(a.doc_id, b.doc_id)

    groups: dict[str, list[Doc]] = {}
    for d in candidates:
        groups.setdefault(find(d.doc_id), []).append(d)

    result: dict[str, str] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        keep = min(members, key=lambda d: (KEEP_RANK.get(d.ex.doc_type, 9), -len(d.ex.items), d.order))
        for d in members:
            if d is not keep:
                result[d.doc_id] = keep.doc_id
    return result


_NUMBERED = re.compile(r"(n\s*[°o]|no\.|nr\.?|#)\s*\d+", re.I)


def find_same_label_twice(docs: list[Doc], period: str, exclude: set[str] = frozenset()) -> set[str]:
    """Different documents of one supplier in the period billing the same numbered label
    (e.g. two "Acompte n°1 sur honoraires" invoices). Returns the doc ids to flag."""
    seen: dict[tuple[str, str], list[str]] = {}
    for d in docs:
        if d.doc_id in exclude or not (d.ex.issue_date or "").startswith(period):
            continue
        for item in d.ex.items:
            if _NUMBERED.search(item.description or ""):
                key = (norm_name(d.ex.supplier_name), re.sub(r"\s+", " ", item.description.lower()).strip())
                seen.setdefault(key, []).append(d.doc_id)
    flagged: set[str] = set()
    for ids in seen.values():
        if len(set(ids)) > 1:
            flagged |= set(ids)
    return flagged
