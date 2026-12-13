"""Pennylane output adapter (API v2). One replaceable output: the app's own store is the record.

Safety: before any write the client checks, with GET /me, that the token belongs to the
company it is configured for, and it refuses outright to write to the real company until
live use is switched on (2027). Tests go to the sandbox company only.

    python -m receipts.pennylane check                    # which company the token opens
    python -m receipts.pennylane preview --only 12,40     # October docs: payload, no call
    python -m receipts.pennylane send --only 12           # import into the SANDBOX

Open points for the accountant (see docs/pennylane.md): the vat_rate code for 20 % intra-EU
reverse charge (Pennylane has no `intracom_200`), and the expense accounts per kind.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx

from .dedupe import norm_name
from .models import Decision, Extraction, Flag, Folder, ItemKind

BASE_URL = "https://app.pennylane.com/api/external/v2"
SANDBOX_COMPANY_ID = 293333
REAL_COMPANY_ID = 22253291
# Folders whose documents go to Pennylane. Folder 7 (duplicates, non-receipts) never does.
SENDABLE = {Folder.with_vat, Folder.without_vat, Folder.fuel, Folder.other_month}

# French rates on purchase documents -> Pennylane vat_rate codes.
FR_RATES = {20.0: "FR_200", 10.0: "FR_100", 5.5: "FR_55", 2.1: "FR_21", 8.5: "FR_85", 13.0: "FR_130"}

# Default expense account (PCG number) per kind of item. Override in settings.json
# ("ledger_accounts": {"fuel": "60622", ...}) once the accountant has confirmed them.
DEFAULT_ACCOUNTS = {
    ItemKind.fuel: "6062",
    ItemKind.accommodation: "6251",
    ItemKind.passenger_transport: "6251",
    ItemKind.toll_vignette: "6251",
    ItemKind.parking: "6251",
    ItemKind.food_drink: "6257",
    ItemKind.alcohol: "6257",
    ItemKind.subscription_software: "6135",
    ItemKind.service: "6226",
    ItemKind.goods: "6064",
    ItemKind.shop_other: "6064",
    ItemKind.fee: "627",
}


class PennylaneError(Exception):
    def __init__(self, status: int, body: Any, what: str = ""):
        self.status, self.body = status, body
        super().__init__(f"{what}: HTTP {status}: {body}")


class WrongCompany(Exception):
    pass


def money(x: float) -> str:
    return f"{x:.2f}"


# ---------------------------------------------------------------------------------- payload


@dataclass
class Plan:
    """What would be sent for one document (pure data, built without any API call)."""

    doc_id: str
    supplier_name: str
    supplier_vat: Optional[str]
    supplier_country: Optional[str]
    payload: dict  # import body without file_attachment_id / supplier_id / ledger ids
    line_kinds: list  # ItemKind per invoice line (to resolve the ledger account)
    incomplete_reasons: list = field(default_factory=list)


def main_kind(ex: Extraction) -> Optional[ItemKind]:
    """The kind carrying the largest amount on the document."""
    totals: dict = {}
    for it in ex.items:
        totals[it.kind] = totals.get(it.kind, 0.0) + abs(it.amount_incl_vat or 0.0)
    return max(totals, key=totals.get) if totals else None


def plan_import(doc_id: str, ex: Extraction, dec: Decision) -> Optional[Plan]:
    """Build the supplier-invoice import for a decided document, or None if it must not go."""
    if dec.folder not in SENDABLE or dec.total_incl_vat is None or dec.total_incl_vat <= 0:
        return None
    total = round(dec.total_incl_vat, 2)
    recoverable = round(dec.vat_recoverable or 0.0, 2)
    kind = main_kind(ex)
    reasons: list[str] = []
    lines: list[dict] = []
    kinds: list = []

    fr_lines = [v for v in ex.vat_lines if v.vat_amount and v.rate_percent in FR_RATES]
    if recoverable > 0 and fr_lines:
        # One line per French rate. The line keeps its full amount incl. VAT; its tax is only
        # the recoverable share (the rest of the VAT is an expense, e.g. 80 % fuel).
        charged = sum(v.vat_amount for v in fr_lines)
        used_tax = 0.0
        for i, v in enumerate(fr_lines):
            tax = round(recoverable * v.vat_amount / charged, 2) if i < len(fr_lines) - 1 else round(recoverable - used_tax, 2)
            used_tax += tax
            base = v.base_excl_vat if v.base_excl_vat is not None else v.vat_amount * 100 / v.rate_percent
            lines.append({"currency_amount": round(base + v.vat_amount, 2), "currency_tax": tax,
                          "vat_rate": FR_RATES[v.rate_percent]})
            kinds.append(ItemKind.fuel if kind == ItemKind.fuel else kind)
        rest = round(total - sum(line["currency_amount"] for line in lines), 2)
        if abs(rest) >= 0.01:
            # Parts without VAT (tips, tourist tax, rounding) or a reading gap: keep the totals right.
            if lines and abs(rest) <= 0.05:
                lines[-1]["currency_amount"] = round(lines[-1]["currency_amount"] + rest, 2)
            else:
                lines.append({"currency_amount": rest, "currency_tax": 0.0, "vat_rate": "exempt"})
                kinds.append(kind)
    else:
        lines.append({"currency_amount": total, "currency_tax": 0.0, "vat_rate": "exempt"})
        kinds.append(kind)
        if recoverable > 0:
            reasons.append("VAT recoverable but no French VAT line read")

    if Flag.reverse_charge in dec.flags:
        reasons.append("reverse charge: vat_rate code to confirm with the accountant")
    if dec.needs_review:
        reasons.append("needs review in the app")

    label = " - ".join(x for x in (dec.supplier or ex.supplier_name, ex.summary_fr) if x)[:255]
    tax_total = round(sum(line["currency_tax"] for line in lines), 2)
    date = dec.real_date or ex.issue_date
    payload = {
        "date": date,
        "deadline": date,
        "invoice_number": (ex.document_number or ex.booking_reference or "")[:255] or None,
        "currency": (dec.currency or ex.currency or "EUR").upper(),
        "currency_amount": money(total),
        "currency_tax": money(tax_total),
        "currency_amount_before_tax": money(total - tax_total),
        "label": label or None,
        "external_reference": f"receipts-{doc_id}",
        "import_as_incomplete": bool(reasons),
        "invoice_lines": [
            {"currency_amount": money(line["currency_amount"]), "currency_tax": money(line["currency_tax"]),
             "vat_rate": line["vat_rate"], "ledger_entry_line": {"label": label or "Achat"}}
            for line in lines
        ],
    }
    payload = {k: v for k, v in payload.items() if v is not None}
    return Plan(doc_id, dec.supplier or ex.supplier_name or "Fournisseur inconnu", ex.supplier_vat_number,
                ex.supplier_country, payload, kinds, reasons)


# ---------------------------------------------------------------------------------- files


def to_pdf(path: Path, workdir: Path) -> Path:
    """Pennylane imports PDFs; photos and e-mails are converted first."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return path
    out = workdir / (path.stem + ".pdf")
    if suffix in {".jpg", ".jpeg", ".png", ".heic", ".webp", ".tif", ".tiff", ".gif", ".bmp"}:
        subprocess.run(["convert", str(path), "-auto-orient", "-quality", "85", str(out)], check=True, capture_output=True)
    elif suffix in {".html", ".htm", ".txt", ".eml"}:
        src = path
        if suffix == ".eml":
            from email import policy
            from email.parser import BytesParser

            msg = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
            body = msg.get_body(preferencelist=("html", "plain"))
            src = workdir / (path.stem + (".html" if body and body.get_content_subtype() == "html" else ".txt"))
            src.write_text(body.get_content() if body else "", encoding="utf-8")
        subprocess.run(["soffice", "--headless", "--convert-to", "pdf", "--outdir", str(workdir), str(src)],
                       check=True, capture_output=True, timeout=120)
        out = workdir / (src.stem + ".pdf")
    else:
        raise ValueError(f"cannot convert {suffix} to PDF")
    return out


# ---------------------------------------------------------------------------------- client


# Antoine (13 Dec 2026): the direct mailbox forwards to Pennylane stop on 1 Jan 2027 00:00 (Paris).
# Before that Pennylane already gets every e-mail from the forwards, so the app must never send it a
# document received earlier: that would be a duplicate in the books.
GO_LIVE_DAY = "2027-01-01"


def _paris_now():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Europe/Paris"))


def _go_live():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.fromisoformat(GO_LIVE_DAY).replace(tzinfo=ZoneInfo("Europe/Paris"))


GO_LIVE = _go_live()


def real_sending_open(now=None) -> bool:
    return (now or _paris_now()) >= GO_LIVE


class Client:
    def __init__(self, token: str, company_id: int, allow_real_company: bool = False, base_url: str = BASE_URL,
                 transport: Optional[httpx.BaseTransport] = None, read_only: bool = False):
        if company_id == REAL_COMPANY_ID and not (allow_real_company or read_only):
            raise WrongCompany("writing to the real company is not switched on (tests use the sandbox)")
        self.read_only = read_only
        self.company_id = company_id
        self.http = httpx.Client(base_url=base_url, headers={"Authorization": f"Bearer {token}"}, timeout=60,
                                 transport=transport)
        self._checked = False
        self._suppliers: Optional[list] = None
        self._accounts: dict = {}

    @classmethod
    def sandbox_from_env(cls) -> "Client":
        token = os.environ.get("PENNYLANE_SANDBOX_TOKEN")
        if not token:
            raise SystemExit("PENNYLANE_SANDBOX_TOKEN is not set")
        return cls(token, SANDBOX_COMPANY_ID)

    def _call(self, method: str, path: str, what: str = "", **kw) -> Any:
        for attempt in range(5):
            r = self.http.request(method, path, **kw)
            if r.status_code in (429, 500, 503) and attempt < 4:
                time.sleep(float(r.headers.get("retry-after") or 2 ** attempt))
                continue
            if r.status_code >= 400:
                try:
                    body = r.json()
                except ValueError:
                    body = r.text[:500]
                raise PennylaneError(r.status_code, body, what or f"{method} {path}")
            # Stay under 25 requests / 5 s.
            if r.headers.get("ratelimit-remaining") == "0":
                time.sleep(max(0.0, float(r.headers.get("ratelimit-reset", time.time() + 1)) - time.time()) + 0.2)
            return r.json() if r.content else None
        raise AssertionError("unreachable")

    def me(self) -> dict:
        return self._call("GET", "/me")

    def check_company(self) -> dict:
        info = self.me()["company"]
        if int(info["id"]) != self.company_id:
            raise WrongCompany(f"token opens company {info['id']}, expected {self.company_id}")
        self._checked = True
        return info

    def _write(self, method: str, path: str, what: str, **kw) -> Any:
        if self.read_only:
            raise WrongCompany(f"read-only client: {what} refused")
        if not self._checked:
            self.check_company()
        return self._call(method, path, what, **kw)

    def _all(self, path: str, params: Optional[dict] = None, limit: int = 100) -> list:
        items, cursor = [], None
        while True:
            p = dict(params or {}, limit=limit)
            if cursor:
                p["cursor"] = cursor
            page = self._call("GET", path, params=p)
            items += page["items"]
            if not page.get("has_more"):
                return items
            cursor = page["next_cursor"]

    @staticmethod
    def _filter(*conds: tuple) -> dict:
        import json

        return {"filter": json.dumps([{"field": f, "operator": o, "value": v} for f, o, v in conds])}

    @classmethod
    def real_from_env(cls, now=None) -> "Client":
        """The real company, with writes: only on the NAS, only from GO_LIVE (Antoine, 13 Dec 2026)."""
        if not real_sending_open(now):
            raise WrongCompany(f"sending to the real company opens on {GO_LIVE.isoformat()} (Paris time)")
        token = os.environ.get("PENNYLANE_TOKEN")
        if not token:
            raise SystemExit("PENNYLANE_TOKEN is not set")
        return cls(token, REAL_COMPANY_ID, allow_real_company=True)

    @classmethod
    def real_read_only_from_env(cls) -> "Client":
        """The real company, read only (bank lines and customer invoices for the VAT report)."""
        token = os.environ.get("PENNYLANE_READ_TOKEN")
        if not token:
            raise SystemExit("PENNYLANE_READ_TOKEN is not set")
        return cls(token, REAL_COMPANY_ID, read_only=True)

    # ---- VAT report inputs (reads)

    def transactions(self, start: str, end: str) -> list:
        return self._all("/transactions", self._filter(("date", "gteq", start), ("date", "lteq", end)))

    def customer_invoices(self, start: str, end: str) -> list:
        """Shaped like the VAT report expects: label, invoice_number, date, amount, amount_before_tax, tax, status."""
        out = []
        for d in self._all("/customer_invoices", self._filter(("date", "gteq", start), ("date", "lteq", end))):
            amount = float(d.get("amount") or d.get("currency_amount") or 0)
            tax = float(d.get("tax") or d.get("currency_tax") or 0)
            before = d.get("amount_before_tax") or d.get("currency_amount_before_tax")
            out.append({"label": d.get("label") or "", "invoice_number": d.get("invoice_number") or "",
                        "date": d.get("date"), "amount": amount, "tax": tax,
                        "amount_before_tax": float(before) if before is not None else amount - tax,
                        "accountants_status": d.get("accounting_status") or d.get("status")})
        return out

    # ---- suppliers

    def suppliers(self) -> list:
        if self._suppliers is None:
            self._suppliers = self._all("/suppliers")
        return self._suppliers

    def find_supplier(self, name: str, vat: Optional[str]) -> Optional[dict]:
        vat_key = re.sub(r"[^0-9A-Z]", "", (vat or "").upper())
        if vat_key:
            for s in self.suppliers():
                if re.sub(r"[^0-9A-Z]", "", (s.get("vat_number") or "").upper()) == vat_key:
                    return s
        key = norm_name(name)
        for s in self.suppliers():
            if key and norm_name(s["name"]) == key:
                return s
        return None

    def supplier_id(self, name: str, vat: Optional[str]) -> int:
        found = self.find_supplier(name, vat)
        if found:
            return int(found["id"])
        body: dict = {"name": name[:255]}
        if vat:
            body["vat_number"] = vat
        created = self._write("POST", "/suppliers", "create supplier", json=body)
        self.suppliers().append(created)
        return int(created["id"])

    # ---- ledger accounts

    def ledger_account_id(self, number: str, vat_rate: str) -> Optional[int]:
        if number not in self._accounts:
            self._accounts[number] = self._call("GET", "/ledger_accounts",
                                                params={**self._filter(("number", "eq", number)), "limit": 100})["items"]
        accounts = [a for a in self._accounts[number] if a.get("enabled", True)]
        for want in (vat_rate, "any"):
            for a in accounts:
                if a.get("vat_rate") == want:
                    return int(a["id"])
        return int(accounts[0]["id"]) if accounts else None

    # ---- supplier invoices

    def find_invoice(self, external_reference: str) -> Optional[dict]:
        items = self._call("GET", "/supplier_invoices",
                           params=self._filter(("external_reference", "eq", external_reference)))["items"]
        return items[0] if items else None

    def upload(self, pdf: Path) -> int:
        with pdf.open("rb") as fh:
            r = self._write("POST", "/file_attachments", "upload file",
                            files={"file": (pdf.name, fh, "application/pdf")}, data={"filename": pdf.name})
        return int(r["id"])

    def import_invoice(self, plan: Plan, file_path: Path, accounts: Optional[dict] = None) -> dict:
        """Send one document. Idempotent through external_reference: an invoice already
        imported for this document is returned as it is."""
        existing = self.find_invoice(plan.payload["external_reference"])
        if existing:
            return {"invoice": existing, "already_there": True}
        accounts = {**{k.value: v for k, v in DEFAULT_ACCOUNTS.items()}, **(accounts or {})}
        body = dict(plan.payload)
        body["supplier_id"] = self.supplier_id(plan.supplier_name, plan.supplier_vat)
        body["invoice_lines"] = [dict(line) for line in body["invoice_lines"]]
        for line, kind in zip(body["invoice_lines"], plan.line_kinds):
            number = accounts.get(kind.value) if kind else None
            acc = self.ledger_account_id(number, line["vat_rate"]) if number else None
            if acc:
                line["ledger_account_id"] = acc
        with tempfile.TemporaryDirectory() as tmp:
            body["file_attachment_id"] = self.upload(to_pdf(file_path, Path(tmp)))
        for attempt in range(6):
            try:
                inv = self._write("POST", "/supplier_invoices/import", "import supplier invoice", json=body)
                return {"invoice": inv, "already_there": False}
            except PennylaneError as e:
                # 409 while the uploaded file is still being processed: wait and retry.
                if e.status == 409 and "already exists" not in str(e.body) and attempt < 5:
                    time.sleep(2 + attempt * 2)
                    continue
                raise
        raise AssertionError("unreachable")


# ---------------------------------------------------------------------------------- CLI


def _october(only: Optional[str]):
    """Decide the October acceptance documents from cached readings (no Claude call)."""
    from .acceptance import find_file, load_truth
    from .pipeline import Incoming, decide_all
    from .reader import Reader
    from .rules import load_settings

    data = Path.home() / "receipts/data/acceptance-2026-10"
    truth = load_truth(data / "Octobre_2026_recap.xlsx")
    if only:
        wanted = {int(x) for x in only.split(",")}
        truth = [t for t in truth if t.n in wanted]
    incoming = []
    for t in truth:
        p = find_file(data / "docs", t.file)
        if p:
            incoming.append(Incoming(doc_id=t.doc_id, path=p, received_date=t.pl_date))
    reader = Reader(data / "cache")
    extractions = {i.doc_id: reader.cached(i.path) for i in incoming}
    outcomes = decide_all(incoming, extractions, "2026-10", load_settings(Path.home() / "receipts/data/settings.json"))
    paths = {i.doc_id: i.path for i in incoming}
    return [(o, paths[o.doc_id]) for o in outcomes if o.decision and o.extraction]


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    import json

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "preview", "send"])
    ap.add_argument("--only", help="October recap numbers, e.g. 12,40")
    args = ap.parse_args(argv)

    if args.command == "check":
        info = Client.sandbox_from_env().check_company()
        print(f"OK: token opens company {info['id']} ({info['name']})")
        return 0
    if args.command == "send" and not args.only:
        raise SystemExit("send needs --only (a few test documents at a time)")
    client = Client.sandbox_from_env() if args.command == "send" else None
    if client:
        print(f"sandbox: {client.check_company()['name']}")
    for o, path in _october(args.only):
        plan = plan_import(o.doc_id, o.extraction, o.decision)
        if plan is None:
            print(f"{o.doc_id}: not sent ({o.decision.folder.value})")
            continue
        if not client:
            print(f"{o.doc_id}: {plan.supplier_name} {json.dumps(plan.payload, ensure_ascii=False)} kinds={plan.line_kinds} "
                  f"incomplete={plan.incomplete_reasons}")
            continue
        res = client.import_invoice(plan, path)
        inv = res["invoice"]
        print(f"{o.doc_id}: {'already there' if res['already_there'] else 'imported'} id={inv['id']} "
              f"{inv.get('currency_amount')} {inv.get('currency')} status={inv.get('accounting_status')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
