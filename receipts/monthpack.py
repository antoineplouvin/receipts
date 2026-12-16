"""Monthly pack for the accountant (Antoine, 16 Dec 2026), from the app's store + Pennylane (read only).

    python -m receipts.monthpack 2026-11 --store DIR --pennylane DIR --out DIR [--spend USD]

Folders:
    1 - Facture avec TVA / 2 - Facture sans TVA / 3 - Carburant      supplier documents received in the month
    4 - Factures clients                                              our invoices of the month (Pennylane)
    5 - Factures annulées et avoirs                                   cancelled invoices with their credit notes
    6 - Autres mois / 7 - Doublons et non-justificatifs              as in Antoine's October pack
    8 - TVA                                                           monthly VAT report (collected, deductible,
                                                                      fuel apart, reverse charge, foreign VAT, net)
plus the recap workbook (with paid / to pay) and the viewer, then one zip.

`--pennylane DIR` holds supplier_invoices.json, customer_invoices_raw.json and transactions_raw.json (read-only
extracts of the real company). Supplier documents found only in Pennylane (uploaded by hand, forwarded before the
app read the mailboxes) are added to the store as source "pennylane"; copies of mailbox documents fall out as
duplicates. Nothing is ever written to Pennylane.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Optional

import httpx

from .pack import MONTHS_FR, PackItem, build_pack, safe_name
from .reader import Reader
from .rules import load_settings
from .service import App
from .store import State, Store
from .vat import BankLine, CustomerInvoice, Expense, build_report, match_expenses, write_xlsx

CUSTOMER_DIR = "4 - Factures clients"
CANCELLED_DIR = "5 - Factures annulées et avoirs"
VAT_DIR = "8 - TVA"


_FILES: Optional[Path] = None  # local copies of downloaded files (set by build), so reruns download nothing


def _download(url: str, dest: Path, key: Optional[str] = None) -> Path:
    import time

    cached = _FILES / key if (_FILES and key) else None
    if cached and cached.exists():
        shutil.copy2(cached, dest)
        return dest
    with httpx.Client(follow_redirects=True, timeout=60) as h:
        for attempt in range(8):
            r = h.get(url)
            if r.status_code != 429:
                break
            time.sleep(float(r.headers.get("retry-after") or 0) or 2 * (attempt + 1))
        r.raise_for_status()
    dest.write_bytes(r.content)
    if cached:
        cached.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(dest, cached)
        os.chmod(cached, 0o600)
    return dest


def _suffix(name: str, default: str = ".pdf") -> str:
    s = Path(name or "").suffix.lower()
    return s if s in (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".heic", ".html", ".txt", ".eml") else default


def add_pennylane_documents(store: Store, invoices: list[dict]) -> int:
    """Add Pennylane supplier documents to the store (same file twice adds nothing)."""
    known = {d.file_hash for d in store.list()}
    n = 0
    with tempfile.TemporaryDirectory() as tmp:
        for inv in invoices:
            url = inv.get("public_file_url") or inv.get("source_file_url")
            if not url:
                continue
            f = _download(url, Path(tmp) / f"{inv['id']}{_suffix(inv.get('filename'))}", key=f"supplier-{inv['id']}")
            from .reader import file_hash

            if file_hash(f) in known:
                continue
            paid = inv.get("paid") or inv.get("payment_status") in ("paid", "fully_paid")
            store.add(f, "pennylane", inv.get("date"), mailbox="receipts" if paid else "invoices",
                      subject=(inv.get("label") or "")[:500], sender="Pennylane")
            known.add(file_hash(f))
            n += 1
    return n


def shape_customer_invoice(d: dict) -> dict:
    """API v2 customer invoice → the shape vat.CustomerInvoice reads (as Client.customer_invoices does)."""
    amount = float(d.get("amount") or d.get("currency_amount") or 0)
    tax = float(d.get("tax") or d.get("currency_tax") or 0)
    before = d.get("amount_before_tax") or d.get("currency_amount_before_tax")
    return {**d, "amount": amount, "tax": tax, "amount_before_tax": float(before) if before is not None else amount - tax,
            "label": d.get("label") or "", "invoice_number": d.get("invoice_number") or ""}


def customer_folders(period: str, raw: list[dict], root: Path) -> list[str]:
    """Folders 4 and 5. Returns attention notes."""
    notes = []
    by_id = {d["id"]: d for d in raw}
    credit_of = {d["credited_invoice"]["id"]: d for d in raw if d.get("credited_invoice")}

    def name(d: dict) -> str:
        who = safe_name((d.get("customer") or {}).get("name") or (d.get("label") or "").split(" - ")[0])
        amt = f"{float(d.get('amount') or 0):.2f}".replace(".", ",")
        return f"{d.get('date')}_{d.get('invoice_number') or 'sans-numero'}_{who}_{amt}EUR.pdf"

    def put(d: dict, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        if d.get("public_file_url"):
            _download(d["public_file_url"], folder / name(d), key=f"customer-{d['id']}.pdf")
        else:
            notes.append(f"• {d.get('invoice_number')} : pas de PDF dans Pennylane")

    for d in raw:
        if not (d.get("date") or "").startswith(period) or d.get("draft") or d.get("status") == "archived":
            continue
        is_credit = float(d.get("amount") or 0) < 0
        if is_credit:
            orig = by_id.get((d.get("credited_invoice") or {}).get("id"))
            put(d, root / CANCELLED_DIR)
            if orig and not (orig.get("date") or "").startswith(period):
                put(orig, root / CANCELLED_DIR)
                notes.append(f"• Avoir {d.get('invoice_number')} : annule {orig.get('invoice_number')} du {orig.get('date')}")
            elif not orig:
                notes.append(f"• Avoir {d.get('invoice_number')} : facture annulée introuvable dans Pennylane")
        elif d.get("status") == "cancelled" or d["id"] in credit_of:
            put(d, root / CANCELLED_DIR)
            cn = credit_of.get(d["id"])
            if cn and not (cn.get("date") or "").startswith(period):
                put(cn, root / CANCELLED_DIR)
                notes.append(f"• {d.get('invoice_number')} annulée par l'avoir {cn.get('invoice_number')} du {cn.get('date')}")
        else:
            put(d, root / CUSTOMER_DIR)
    return notes


def build(period: str, store_dir: Path, pl_dir: Path, out: Path, settings_path: Path, spend: float,
          previous_credit: Optional[float], extra_expenses: list[Expense] = ()) -> Path:
    global _FILES
    _FILES = pl_dir / "files"
    settings = load_settings(settings_path)
    store = Store(store_dir)
    reader = Reader(store_dir / "cache", day_cap=spend, month_cap=spend + Reader(store_dir / "cache", day_cap=0, month_cap=0).spent()[1])
    app = App(store, reader, settings)

    sup = json.loads((pl_dir / "supplier_invoices.json").read_text())
    print("added from Pennylane:", add_pennylane_documents(store, sup))
    print("read:", app.read_pending())
    print("decided:", app.decide_recent(days=400))

    docs = [d for d in store.list() if d.decision and (d.received_date or "").startswith(period)]
    # Late arrivals (Antoine, 16 Dec 2026: November invoices found and sent in December): a document received
    # after the month but dated in it goes into this month's pack, decided as if it had come in time.
    from .models import Folder
    from .rules import DocContext, decide

    late = []
    for d in store.list():
        if (d.decision and (d.received_date or "") > period + "-31" and (d.decision.real_date or "").startswith(period)
                and d.decision.folder != Folder.duplicate_or_non_receipt):
            d.decision = decide(d.extraction, DocContext(doc_id=d.id, received_date=f"{period}-28", period=period,
                                                         vehicle_plate=d.vehicle_plate, captured_by=d.captured_by),
                                settings)
            d.decision.notes.append(f"Reçue le {d.received_date} (envoyée après la clôture du mois)")
            late.append(d)
    docs += late
    print("late arrivals added:", len(late))
    unread = [d for d in store.list() if (d.received_date or "").startswith(period) and not d.decision]

    # VAT report: every document read (payment in the month can be for an older document).
    accounts = {b["id"]: b.get("name") or "" for b in json.loads((pl_dir / "bank_accounts.json").read_text())}
    # Pennylane's own reconciliation (transaction → customer invoices) is added to the label, so a grouped
    # payment without invoice numbers (ASO, 2 Nov 2026: three September invoices) is still matched.
    mfile = pl_dir / "matched_invoices.json"
    matched = json.loads(mfile.read_text()) if mfile.exists() else {}
    tx = [BankLine.from_pennylane({**t, "account": accounts.get((t.get("bank_account") or {}).get("id"), ""),
                                   "label": " ".join([t.get("label") or ""] + ["/" + n for n in matched.get(str(t["id"]), [])])})
          for t in json.loads((pl_dir / "transactions_raw.json").read_text())]
    raw_ci = json.loads((pl_dir / "customer_invoices_raw.json").read_text())
    invoices = [i for i in (CustomerInvoice.from_pennylane(shape_customer_invoice(d)) for d in raw_ci
                            if d.get("status") != "archived" and not d.get("draft")) if i]
    expenses = [Expense(d.id, d.extraction, d.decision, d.vehicle_plate, to_pay=d.mailbox == "invoices")
                for d in store.list() if d.decision]
    expenses += list(extra_expenses)
    rep = build_report(period, expenses, tx, invoices, previous_credit=previous_credit,
                       vehicle_names={v.plate: v.name for v in settings.vehicles},
                       default_plate=next((v.plate for v in settings.vehicles if v.kind == "utility"), None))
    # Our own sales invoices: VAT treatment against the customer's country and VAT number (16 Dec 2026).
    cfile = pl_dir / "customers.json"
    if cfile.exists():
        from .salescheck import check_sales

        rep.alerts += check_sales(raw_ci, json.loads(cfile.read_text()), period)
    else:
        rep.alerts.append("Contrôle TVA des factures clients non fait : liste des clients Pennylane absente")
    paid_by_bank = {e.doc_id for e in expenses if e.bank is not None}

    def payment(d) -> str:
        from .models import Folder

        if d.decision.folder == Folder.duplicate_or_non_receipt:
            return ""
        if d.id in paid_by_bank:
            return "Payée (vue en banque)"
        if d.source == "pennylane":
            return "Payée (Pennylane)" if d.mailbox == "receipts" else "À payer (Pennylane)"
        return "Payée (reçue sur receipts@)" if d.mailbox == "receipts" else "À payer (reçue sur invoices@)"

    items = [PackItem(d.id, store.path(d), d.decision, d.extraction, d.received_date, payment=payment(d)) for d in docs]
    root = build_pack(items, period, out, overwrite=True)

    notes = customer_folders(period, raw_ci, root)
    (root / VAT_DIR).mkdir(exist_ok=True)
    label = f"{MONTHS_FR[int(period[5:]) - 1]}_{period[:4]}"
    write_xlsx(rep, root / VAT_DIR / f"TVA_{label}.xlsx")
    if notes or unread:
        lines = ["Points d'attention (factures clients, pièces non lues)", ""] + notes
        lines += [f"• Pièce non lue : {d.subject or d.id} (reçue le {d.received_date})" for d in unread]
        (root / "A_lire_d_abord.txt").write_text("\n".join(lines) + "\n")

    t = rep.totals
    print(f"VAT {period}: collected {t['collected']:.2f}, deductible {t['deductible_total']:.2f}, net {t['net']:.2f}, "
          f"fuel {t['fuel_month']:.2f}, credit carried {t.get('credit_carried', 0):.2f}")
    zip_path = shutil.make_archive(str(out / f"Pack_comptable_{label}"), "zip", root_dir=root.parent, base_dir=root.name)
    os.chmod(zip_path, 0o600)
    return Path(zip_path)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("period")
    ap.add_argument("--store", type=Path, required=True)
    ap.add_argument("--pennylane", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--settings", type=Path, default=Path.home() / "receipts/data/settings.json")
    ap.add_argument("--spend", type=float, default=0.0, help="USD this run may spend on new readings")
    ap.add_argument("--previous-credit", type=float, default=None)
    ap.add_argument("--with-october", action="store_true",
                    help="also count the October 2026 test documents (paid in the month → deductible then)")
    args = ap.parse_args(argv)
    extra = []
    if args.with_october:
        from .pennylane import _october

        extra = [Expense("oct-" + o.doc_id, o.extraction, o.decision) for o, _ in _october(None)]
    print(build(args.period, args.store, args.pennylane, args.out, args.settings, args.spend, args.previous_credit, extra))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
