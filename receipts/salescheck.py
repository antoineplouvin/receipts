"""Checks on our own sales invoices (Antoine, 16 Dec 2026): the VAT treatment must follow the customer.

- EU business customer (not France): no French VAT, the customer's VAT number known, mention "Autoliquidation"
  (art. 283-2 / 259 CGI). French VAT shown on such an invoice is still due by us and the customer cannot
  deduct it.
- Customer outside the EU: no French VAT, mention "TVA non applicable – art. 259-1 du CGI".
- Private customer, or customer in France: French VAT expected.
- Exceptions (event admission, catering, transport, vehicle hire, buildings in France) keep French VAT
  even for a foreign business: an invoice with French VAT to a foreign business is flagged "to check",
  not "wrong".

Reads Pennylane data only (customer invoices + customers); credit notes and drafts are skipped for the
mention checks.

    python -m receipts.salescheck --pennylane DIR [--period 2026-11]
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Optional

from .rules import EU

HOME = "FR"


def _country(c: dict) -> str:
    return ((c.get("billing_address") or {}).get("country_alpha2") or "").upper()


def _text(d: dict) -> str:
    return " ".join(str(d.get(k) or "") for k in ("special_mention", "pdf_invoice_free_text", "pdf_description")).lower()


def check_invoice(d: dict, customer: Optional[dict]) -> list[str]:
    """Problems with one sales invoice, in French, for the pack's « Points d'attention »."""
    if d.get("draft") or d.get("status") == "archived":
        return []
    num = d.get("invoice_number") or f"id {d.get('id')}"
    who = (customer or {}).get("name") or (d.get("label") or "?")
    head = f"Facture client {num} ({who})"
    if not customer:
        return [f"{head} : client introuvable dans Pennylane, traitement TVA non vérifié"]
    country = _country(customer)
    tax = float(d.get("tax") or d.get("currency_tax") or 0)
    business = customer.get("customer_type") == "company"
    credit_note = bool(d.get("credited_invoice")) or float(d.get("amount") or 0) < 0
    text = _text(d)
    out = []
    if not country:
        if tax == 0:
            out.append(f"{head} : sans TVA mais pays du client non renseigné dans Pennylane, à compléter")
        return out
    if country == HOME:
        if tax == 0 and not credit_note:
            out.append(f"{head} : client français facturé sans TVA, à vérifier")
        return out
    in_eu = country in EU
    if not business:
        if tax == 0 and in_eu and not credit_note:
            out.append(f"{head} : particulier {country} facturé sans TVA, la TVA française s'applique")
        return out
    if tax > 0:
        out.append(f"{head} : TVA française facturée à une entreprise {country} ; normalement sans TVA "
                   f"(sauf billetterie/événement, restauration, transport ou location en France)")
        return out
    if credit_note:
        return out
    if in_eu:
        if not (customer.get("vat_number") or "").strip():
            out.append(f"{head} : autoliquidation sans n° de TVA du client ({country}) : l'ajouter dans Pennylane")
        if "autoliquidation" not in text:
            out.append(f"{head} : mention « Autoliquidation » absente de la facture")
    elif not re.search(r"259|non applicable", text):
        out.append(f"{head} : mention « TVA non applicable – art. 259-1 du CGI » absente de la facture")
    return out


def check_sales(invoices: list[dict], customers: list[dict], period: Optional[str] = None) -> list[str]:
    by_id = {c["id"]: c for c in customers}
    alerts = []
    for d in sorted(invoices, key=lambda x: (x.get("date") or "", x.get("invoice_number") or "")):
        if period and not (d.get("date") or "").startswith(period):
            continue
        alerts += check_invoice(d, by_id.get((d.get("customer") or {}).get("id")))
    return alerts


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pennylane", type=Path, required=True, help="dir with customer_invoices_raw.json, customers.json")
    ap.add_argument("--period", default=None, help="YYYY-MM (default: every invoice in the file)")
    a = ap.parse_args(argv)
    inv = json.loads((a.pennylane / "customer_invoices_raw.json").read_text())
    cus = json.loads((a.pennylane / "customers.json").read_text())
    for line in check_sales(inv, cus, a.period):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
