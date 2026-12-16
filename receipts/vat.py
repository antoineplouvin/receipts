"""Monthly VAT report (CA3), following Antoine's rules ("Pour l'automatisation", October 2026):

1. VAT collected = VAT of customer invoices PAID in the month (cash basis), from the transfers received.
2. A grouped transfer is split invoice by invoice.
3. Deductible VAT = VAT of expenses PAID in the month: card purchase date (not the card statement
   date), transfer or direct-debit date.
4. Fuel is left out of the monthly figure: added up apart for the yearly adjustment (per car).
5. Hotels, passenger transport, tolls, foreign VAT, insurance, exempt bank fees, 293 B suppliers: nothing.
6. Reverse charge (EU / non-EU suppliers without VAT): 20 % due AND deductible (no net effect).
7. Every supplier direct debit must match one or more documents, else it is flagged.
8. No invoice = no deductible VAT: every expense without a document is listed.
9. Credit notes on invoices never paid have no VAT effect.
10. The VAT credit of the previous month is carried forward.
11. Forecast: customer invoices not paid yet, with their VAT.

Inputs are plain data (bank lines and customer invoices as Pennylane returns them, plus the
app's own documents), so the same code runs on the NAS and in the October acceptance test.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from .dedupe import norm_name, norm_ref
from .models import Decision, Extraction, Flag, Folder, ItemKind, PaymentMethod

INVOICE_NO = re.compile(r"\bF-\d{4}-\d{2}-\d+\b")
REVERSE_CHARGE_RATE = 0.20
NO_REVERSE_CHARGE_KINDS = {ItemKind.accommodation, ItemKind.passenger_transport, ItemKind.toll_vignette,
                           ItemKind.food_drink, ItemKind.alcohol, ItemKind.fuel, ItemKind.parking}


def r2(x: float) -> float:
    return round(x + 0.0, 2)


# ---------------------------------------------------------------------------------- inputs


@dataclass
class BankLine:
    id: str
    date: str
    label: str
    amount: float  # signed, EUR
    account: str
    category: str = ""

    @property
    def kind(self) -> str:
        a = self.account.lower()
        return "card" if a.startswith("carte") else "emoney" if "emoney" in a or "wise" in a else "current"

    @classmethod
    def from_pennylane(cls, t: dict) -> "BankLine":
        cats = t.get("categories") or []
        return cls(str(t["id"]), t["date"], t.get("description") or t.get("label") or "", float(t["amount"]),
                   str(t.get("account") or (t.get("bank_account") or {}).get("name") or ""),
                   cats[0]["label"] if cats else "")


@dataclass
class CustomerInvoice:
    number: str
    customer: str
    date: str
    ttc: float
    ht: float
    vat: float
    archived: bool = False

    @classmethod
    def from_pennylane(cls, d: dict) -> Optional["CustomerInvoice"]:
        label = d.get("label") or ""
        m = INVOICE_NO.search(label) or INVOICE_NO.search(d.get("invoice_number") or "")
        if not m:
            return None  # drafts without a number
        customer = re.sub(r"^(Facture|Avoir)\s+", "", label.split(" - ")[0]).strip()
        return cls(m.group(0), customer, d["date"], float(d["amount"]), float(d["amount_before_tax"]), float(d["tax"]),
                   d.get("accountants_status") == "archived")


@dataclass
class Expense:
    doc_id: str
    ex: Extraction
    dec: Decision
    vehicle_plate: Optional[str] = None
    bank: Optional[BankLine] = None
    eur_total: Optional[float] = None
    eur_vat_recoverable: float = 0.0
    eur_vat_charged: float = 0.0
    paid_on: Optional[str] = None
    paid_confirmed: bool = False
    note: str = ""
    to_pay: bool = False  # came in on invoices@: not paid until the bank shows it


# ---------------------------------------------------------------------------------- bank matching

OWN_TRANSFER = re.compile(r"E\.U\.R\.L\.\s+ANTOINE PLOUVIN|^Moved .* to|PRELEVEMENT CARTE|Cashback|^Topped up account|vers Wise Europe", re.I)
TAX_PAYMENT = re.compile(r"DIRECTION GENERALE DES FIN|DGFIP|TRESOR PUBLIC|IMPOTS", re.I)
NO_VAT_EXPECTED = re.compile(r"ALLIANZ|ABEILLE|ASSURANCE|Wise Charges|service fee|AGIOS|COTIS", re.I)


def norm_name_full(s: Optional[str]) -> str:
    import unicodedata

    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def _name_hit(ex: Extraction, label: str) -> bool:
    lab = norm_name_full(label)
    names = [ex.supplier_name, ex.supplier_legal_name, ex.platform_name]
    return any(norm_name(n) and len(norm_name(n)) >= 3 and norm_name(n) in lab for n in names)


def _ref_hit(ex: Extraction, label: str) -> bool:
    lab = re.sub(r"[^0-9A-Z]", "", label.upper())
    return any(r and r in lab for r in (norm_ref(ex.document_number), norm_ref(ex.booking_reference)))


def match_expenses(expenses: list[Expense], bank: list[BankLine]) -> list[BankLine]:
    """Link documents to bank debits. Returns the debits left without a document."""
    out = [b for b in bank if b.amount < 0 and not OWN_TRANSFER.search(b.label)]
    used: set[str] = set()

    def doc_day(e: Expense) -> Optional[date]:
        d = e.ex.payment_date or e.ex.issue_date
        try:
            return date.fromisoformat(d) if d else None
        except ValueError:
            return None

    def plausible(e: Expense, b: BankLine) -> bool:
        d = doc_day(e)
        if d is None:
            return True
        bd = date.fromisoformat(b.date)
        # Card lines carry the statement date (end of month); other debits their own date.
        return d - timedelta(days=7) <= bd <= d + timedelta(days=60)

    def take(e: Expense, b: BankLine, note: str = "") -> None:
        used.add(b.id)
        e.bank, e.paid_confirmed, e.note = b, True, note
        if e.eur_total is None:  # foreign currency: the bank gives the EUR amount
            e.eur_total = -b.amount
            ratio = e.eur_total / e.ex.total_incl_vat if e.ex.total_incl_vat else 0
            e.eur_vat_charged = r2((e.ex.vat_total or 0) * ratio)
            if e.dec.vat_recoverable == 0 and Flag.oss_french_vat in e.dec.flags:
                e.eur_vat_recoverable = e.eur_vat_charged
        if b.kind == "card" or e.ex.payment_method == PaymentMethod.card:
            e.paid_on = e.ex.payment_date or e.ex.issue_date  # purchase date (rule 3)
        else:
            e.paid_on = b.date

    open_ = [e for e in expenses if e.bank is None]
    # 1. same amount, name or reference in the label
    for e in open_:
        if e.eur_total is None:
            continue
        for b in out:
            if b.id not in used and abs(-b.amount - e.eur_total) <= 0.01 and plausible(e, b) and (
                    _name_hit(e.ex, b.label) or _ref_hit(e.ex, b.label)):
                take(e, b)
                break
    # 2. reference in the label, amount a little different (bank fees on a transfer)
    for e in open_:
        if e.bank or e.eur_total is None:
            continue
        for b in out:
            if b.id not in used and _ref_hit(e.ex, b.label) and abs(-b.amount - e.eur_total) <= max(5.0, 0.03 * e.eur_total):
                take(e, b, f"payé {-b.amount:.2f} pour {e.eur_total:.2f} (frais ?)")
                break
    # 3. foreign currency: supplier name in the label
    for e in open_:
        if e.bank or e.eur_total is not None:
            continue
        for b in out:
            if b.id not in used and _name_hit(e.ex, b.label) and plausible(e, b):
                take(e, b, f"montant EUR de la banque ({e.ex.total_incl_vat} {e.ex.currency})")
                break
    # 4. same amount only, if unique
    for e in open_:
        if e.bank or e.eur_total is None:
            continue
        card_doc = e.ex.payment_method in (PaymentMethod.card, PaymentMethod.unknown, PaymentMethod.paypal)
        cands = [b for b in out if b.id not in used and abs(-b.amount - e.eur_total) <= 0.01 and plausible(e, b)
                 and (b.kind != "current") == card_doc]
        if len(cands) == 1:
            take(e, cands[0])
    return [b for b in out if b.id not in used]


def unconfirmed_payment_date(e: Expense, bank_until: Optional[str] = None) -> Optional[str]:
    """Without a bank line: card / online purchases are paid on their date; invoices to pay
    by transfer or direct debit wait for the bank (their 'payment date' is often a due date).
    Invoices received on invoices@ (to pay) always wait for the bank."""
    if e.to_pay:
        return None
    if e.ex.payment_method in (PaymentMethod.card, PaymentMethod.paypal, PaymentMethod.cash, PaymentMethod.unknown):
        return e.ex.payment_date or e.ex.issue_date
    if e.ex.payment_method == PaymentMethod.direct_debit and e.ex.payment_date:
        if bank_until and e.ex.payment_date <= bank_until:
            return None  # the bank covers that day and shows no debit: not paid (yet)
        return e.ex.payment_date  # scheduled debit date (to confirm with the bank)
    return None


# ---------------------------------------------------------------------------------- report


@dataclass
class Line:
    date: str
    who: str
    ref: str
    ttc: float
    base: float
    vat: float
    status: str = "OK"
    note: str = ""


@dataclass
class VatReport:
    month: str
    collected: list[Line] = field(default_factory=list)
    collected_no_vat: list[Line] = field(default_factory=list)
    deductible: list[Line] = field(default_factory=list)
    reverse_charge: list[Line] = field(default_factory=list)
    fuel: list[Line] = field(default_factory=list)
    fuel_by_vehicle: dict = field(default_factory=dict)
    foreign_vat: dict = field(default_factory=dict)  # country -> [Line]
    missing_documents: list[Line] = field(default_factory=list)
    unmatched_debits: list[Line] = field(default_factory=list)
    waiting_payment: list[Line] = field(default_factory=list)
    forecast: list[Line] = field(default_factory=list)
    alerts: list[str] = field(default_factory=list)
    previous_credit: Optional[float] = None

    @staticmethod
    def _sum(lines: list[Line]) -> float:
        return r2(sum(x.vat for x in lines))

    @property
    def totals(self) -> dict:
        collected = self._sum(self.collected)
        rc = self._sum(self.reverse_charge)
        deductible = self._sum(self.deductible)
        due = r2(collected + rc)
        ded_total = r2(deductible + rc)
        net = r2(due - ded_total - (self.previous_credit or 0.0))
        return {"collected": collected, "reverse_charge": rc, "gross_due": due, "deductible": deductible,
                "deductible_total": ded_total, "previous_credit": self.previous_credit, "net": net,
                "to_pay": max(net, 0.0), "credit_carried": max(-net, 0.0),
                "fuel_month": self._sum(self.fuel), "forecast": self._sum(self.forecast),
                "missing_documents_amount": r2(sum(x.ttc for x in self.missing_documents))}


_CARD_NO = re.compile(r"(\d{4})\s+MR\b|(\d{4})\s*$")


def _is_month_end(d: str) -> bool:
    x = date.fromisoformat(d)
    return (x + timedelta(days=1)).day == 1


def dedupe_card_lines(bank: list[BankLine]) -> list[BankLine]:
    """Pennylane feeds the same card twice (two accounts with the same last 4 digits), and each feed holds a
    purchase once on its purchase date and once on the card statement date (month end). Keep one line per
    real purchase: as many as the biggest count seen in any one copy, purchase-dated lines first."""
    from collections import defaultdict

    def card(l: BankLine) -> Optional[str]:
        if l.kind != "card":
            return None
        m = _CARD_NO.search(l.account)
        return (m.group(1) or m.group(2)) if m else l.account

    out = [l for l in bank if card(l) is None]
    groups: dict = defaultdict(lambda: defaultdict(lambda: {"p": [], "s": []}))
    for l in bank:
        c = card(l)
        if c is None:
            continue
        key = (c, l.date[:7], round(l.amount, 2), norm_name(l.label)[:40])
        groups[key][l.account]["s" if _is_month_end(l.date) else "p"].append(l)
    for per_account in groups.values():
        n = max(max(len(v["p"]), len(v["s"])) for v in per_account.values())
        purchase = max((v["p"] for v in per_account.values()), key=len)
        statement = max((v["s"] for v in per_account.values()), key=len)
        keep = sorted(purchase, key=lambda l: l.date)[:n]
        keep += statement[: n - len(keep)]
        out += keep
    return out


def build_report(month: str, expenses: list[Expense], bank: list[BankLine], invoices: list[CustomerInvoice],
                 previous_credit: Optional[float] = None, vehicle_names: Optional[dict] = None,
                 default_plate: Optional[str] = None) -> VatReport:
    rep = VatReport(month, previous_credit=previous_credit)
    bank = dedupe_card_lines(bank)
    if previous_credit is None:
        rep.alerts.append("Crédit de TVA du mois précédent inconnu : à reprendre de la CA3 précédente (ligne 27).")
    in_month = lambda d: bool(d) and d.startswith(month)  # noqa: E731
    month_end = (date.fromisoformat(month + "-01") + timedelta(days=32)).replace(day=1) - timedelta(days=1)

    # ---- expenses
    for e in expenses:
        e.eur_total = e.dec.total_incl_vat if e.dec.currency in (None, "EUR") else None
        e.eur_vat_recoverable = e.dec.vat_recoverable or 0.0
        e.eur_vat_charged = e.dec.vat_charged or 0.0
    leftover = match_expenses(expenses, bank)
    bank_until = max((b.date for b in bank), default=None)
    for e in expenses:
        if not e.paid_on:
            e.paid_on = unconfirmed_payment_date(e, bank_until)

    for e in expenses:
        ex, dec = e.ex, e.dec
        if dec.folder == Folder.duplicate_or_non_receipt or Flag.fine in dec.flags:
            continue
        who = dec.supplier or ex.supplier_name or "?"
        ref = ex.document_number or ex.booking_reference or ""
        ttc = e.eur_total if e.eur_total is not None else 0.0
        paid_here = in_month(e.paid_on)
        if e.paid_on is None and in_month(ex.issue_date) and (e.eur_vat_recoverable or Flag.reverse_charge in dec.flags):
            rep.waiting_payment.append(Line(ex.issue_date, who, ref, ttc, r2(ttc - e.eur_vat_recoverable),
                                            e.eur_vat_recoverable, "En attente", "TVA déductible le mois du paiement"))
        # Reverse charge: due when the service / delivery takes place (invoice date), not on payment.
        if dec.folder != Folder.fuel and not e.eur_vat_recoverable and _is_reverse_charge(e) and e.eur_total \
                and in_month(ex.issue_date or e.paid_on):
            base = e.eur_total
            rep.reverse_charge.append(Line(ex.issue_date or e.paid_on, who, ref, base, base,
                                           r2(base * REVERSE_CHARGE_RATE), "OK" if e.paid_confirmed else "Non payée",
                                           ("Service" if _is_service(ex) else "Bien") + (" UE" if _eu(ex) else " hors UE")))
        if not paid_here:
            continue
        status = "OK" if e.paid_confirmed else "Paiement non vu en banque"
        if Flag.oss_french_vat in dec.flags:
            status = "À valider"
        note = "; ".join(x for x in [e.note, "TVA FR facturée par un prestataire étranger (OSS)"
                                     if Flag.oss_french_vat in dec.flags else ""] if x)
        if dec.folder == Folder.fuel:
            line = Line(e.paid_on, who, ref, ttc, r2(ttc - e.eur_vat_recoverable), e.eur_vat_recoverable, status,
                        note)
            rep.fuel.append(line)
            plate = e.vehicle_plate or ex.vehicle_plate or default_plate or "?"
            key = (vehicle_names or {}).get(plate, plate)
            rep.fuel_by_vehicle[key] = r2(rep.fuel_by_vehicle.get(key, 0.0) + e.eur_vat_recoverable)
            continue
        if e.eur_vat_recoverable > 0:
            if e.eur_total is None:
                rep.alerts.append(f"{who} {ref} : montant en {ex.currency} sans ligne bancaire, TVA non comptée.")
                continue
            rep.deductible.append(Line(e.paid_on, who, ref, ttc, r2(ttc - e.eur_vat_recoverable),
                                       r2(e.eur_vat_recoverable), status, note))
        if Flag.foreign_vat in dec.flags and e.eur_vat_charged:
            c = (ex.vat_country or ex.supplier_country or "?").upper()
            rep.foreign_vat.setdefault(c, []).append(Line(e.paid_on, who, ref, ttc, r2(ttc - e.eur_vat_charged),
                                                          r2(e.eur_vat_charged), "", ex.summary_fr or ""))

    # ---- bank debits without a document (rules 7 and 8)
    for b in leftover:
        if not b.date.startswith(month) and b.kind != "card":
            continue
        line = Line(b.date, b.label[:80], "", -b.amount, -b.amount, 0.0, "", b.category)
        if NO_VAT_EXPECTED.search(b.label) or b.category in ("Assurance", "Frais bancaires"):
            continue
        if TAX_PAYMENT.search(b.label):
            rep.alerts.append(f"Paiement aux impôts le {b.date} : {-b.amount:,.2f} € (TVA ou impôt déclaré, pas une "
                              "dépense ; à rapprocher de la déclaration)".replace(",", " "))
            continue
        if b.label.upper().startswith("PRELEVEMENT"):
            line.status = "Prélèvement non rapproché"
            rep.unmatched_debits.append(line)
        else:
            line.status = "Facture manquante"
            rep.missing_documents.append(line)

    # ---- collected VAT (rules 1, 2, 9, 11)
    by_no = {i.number: i for i in invoices}
    paid: set[str] = set()
    for b in sorted(bank, key=lambda x: x.date):
        if b.amount <= 0 or b.kind == "card" or OWN_TRANSFER.search(b.label):
            continue
        numbers = list(dict.fromkeys(n for n in INVOICE_NO.findall(b.label) if n in by_no))
        if not numbers:
            same = [i for i in invoices if i.number not in paid and i.ttc > 0 and not i.archived
                    and abs(i.ttc - b.amount) <= 0.01 and i.date <= b.date]
            numbers = [same[0].number] if len(same) == 1 else []
        if numbers:
            total = sum(by_no[n].ttc for n in numbers)
            for n in numbers:
                paid.add(n)
                inv = by_no[n]
                if in_month(b.date):
                    note = f"Virement groupé de {b.amount:,.2f} €".replace(",", " ") if len(numbers) > 1 else ""
                    if abs(total - b.amount) > 0.01:
                        note += f" ; reçu {b.amount:.2f} pour {total:.2f} facturés"
                    target = rep.collected if inv.vat else rep.collected_no_vat
                    target.append(Line(b.date, inv.customer, n, inv.ttc, inv.ht, inv.vat,
                                       "OK" if abs(total - b.amount) <= 0.01 else "À vérifier", note.strip(" ;")))
        elif in_month(b.date):
            payer = re.sub(r"^VIREMENT EN VOTRE FAVEUR\s+(DE\s+)?", "", b.label).split("  ")[0][:40]
            rep.collected_no_vat.append(Line(b.date, payer, "", b.amount, b.amount, 0.0, "À vérifier",
                                             "Encaissement sans facture client : base hors TVA (client étranger ?)"))

    # credit notes: an "Avoir" cancelling an unpaid invoice of the same customer and amount (rule 9)
    cancelled: set[str] = set()
    for cn in [i for i in invoices if i.ttc < 0]:
        for inv in invoices:
            if inv.ttc > 0 and inv.number not in paid and inv.number not in cancelled and inv.customer == cn.customer \
                    and abs(inv.ttc + cn.ttc) <= 0.01:
                cancelled |= {inv.number, cn.number}
                break
    for inv in sorted(invoices, key=lambda i: i.number):
        if inv.ttc > 0 and inv.vat and not inv.archived and inv.number not in paid and inv.number not in cancelled \
                and inv.date <= month_end.isoformat():
            rep.forecast.append(Line(inv.date, inv.customer, inv.number, inv.ttc, inv.ht, inv.vat, "Non encaissée",
                                     "TVA due le mois du paiement"))
    return rep


def _eu(ex: Extraction) -> bool:
    from .rules import EU

    return (ex.supplier_country or "").upper() in EU


def _is_service(ex: Extraction) -> bool:
    return not any(i.kind in (ItemKind.goods, ItemKind.shop_other) for i in ex.items)


def _is_reverse_charge(e: Expense) -> bool:
    ex, dec = e.ex, e.dec
    if Flag.reverse_charge in dec.flags:
        return True
    country = (ex.supplier_country or "").upper()
    if not country or country == "FR" or (dec.vat_charged or 0) > 0 or Flag.foreign_vat in dec.flags:
        return False
    if Flag.vat_exempt_supplier in dec.flags and ex.vat_exemption_mention and "293" in ex.vat_exemption_mention:
        return False
    return not any(i.kind in NO_REVERSE_CHARGE_KINDS for i in ex.items)


# ---------------------------------------------------------------------------------- output

MONTHS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
             "novembre", "décembre"]


def write_xlsx(rep: VatReport, path: Path, company: str = "Antoine Plouvin SARL") -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    y, m = rep.month.split("-")
    label = f"{MONTHS_FR[int(m) - 1]} {y}"
    t = rep.totals
    wb = Workbook()
    bold = Font(bold=True)
    head = PatternFill("solid", fgColor="DDEFEC")

    ws = wb.active
    ws.title = "Synthèse"
    rows = [
        [f"TVA de {label} — {company}"],
        ["Déclaration CA3 mensuelle. Estimation calculée par l'app justificatifs, à valider."],
        [],
        ["Poste", "Montant", "Comment c'est calculé"],
        ["TVA collectée sur encaissements", t["collected"], "Factures clients payées dans le mois"],
        ["TVA autoliquidée (à payer)", t["reverse_charge"], "Fournisseurs étrangers sans TVA, 20 %"],
        ["→ TVA brute due", t["gross_due"], ""],
        ["TVA déductible sur dépenses payées (hors carburant)", t["deductible"], "Dépenses payées dans le mois"],
        ["TVA autoliquidée (à déduire)", t["reverse_charge"], "Même montant : s'annule"],
        ["→ TVA déductible totale", t["deductible_total"], ""],
        ["Crédit de TVA reporté du mois précédent", t["previous_credit"] if t["previous_credit"] is not None else "?",
         "CA3 précédente, ligne 27"],
        ["TVA NETTE À PAYER (estimation)" if t["net"] >= 0 else "CRÉDIT DE TVA À REPORTER", abs(t["net"]), ""],
        [],
        ["Carburant (régularisation annuelle, hors calcul mensuel)", t["fuel_month"], "TVA récupérable du mois"],
        *[[f"   dont {k}", v, ""] for k, v in sorted(rep.fuel_by_vehicle.items())],
        ["TVA étrangère payée (remboursement UE possible)", r2(sum(x.vat for v in rep.foreign_vat.values() for x in v)),
         "Par pays : feuille « TVA étrangère »"],
        ["Dépenses sans justificatif", t["missing_documents_amount"], "Pas de facture = pas de TVA déductible"],
        ["Prévision : TVA des factures clients non encaissées", t["forecast"], "Due le mois où elles seront payées"],
        [],
        ["Points d'attention"],
        *[[a] for a in rep.alerts],
    ]
    for r in rows:
        ws.append(r)
    for c in ws[4]:
        c.font, c.fill = bold, head
    ws["A1"].font = Font(bold=True, size=14)
    ws.column_dimensions["A"].width = 58
    ws.column_dimensions["B"].width = 14
    ws.column_dimensions["C"].width = 50

    def sheet(title: str, lines: list[Line], cols=("Date", "Tiers", "Pièce", "TTC", "Base HT", "TVA", "Statut", "Remarque")):
        s = wb.create_sheet(title[:31])
        s.append(list(cols))
        for c in s[1]:
            c.font, c.fill = bold, head
        for x in lines:
            s.append([x.date, x.who, x.ref, x.ttc, x.base, x.vat, x.status, x.note])
        s.append(["TOTAL", "", "", r2(sum(x.ttc for x in lines)), r2(sum(x.base for x in lines)),
                  r2(sum(x.vat for x in lines))])
        for c in s[s.max_row]:
            c.font = bold
        for col, w in zip("ABCDEFGH", (12, 34, 22, 12, 12, 10, 22, 60)):
            s.column_dimensions[col].width = w

    sheet("TVA collectée", rep.collected + rep.collected_no_vat)
    sheet("TVA déductible", rep.deductible)
    sheet("Autoliquidation", rep.reverse_charge)
    sheet("Carburant", rep.fuel)
    sheet("TVA étrangère", [x for c in sorted(rep.foreign_vat) for x in
                            [Line(y.date, f"{c} · {y.who}", y.ref, y.ttc, y.base, y.vat, y.status, y.note)
                             for y in rep.foreign_vat[c]]])
    sheet("Sans justificatif", rep.missing_documents + rep.unmatched_debits)
    sheet("En attente de paiement", rep.waiting_payment)
    sheet("Prévision", rep.forecast)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


# ---------------------------------------------------------------------------------- October test


def october_test() -> int:
    """Compare with Antoine's TVA_Octobre_2026.xlsx (private data, read-only Pennylane extracts)."""
    import json

    from .pennylane import _october
    from .rules import load_settings

    data = Path.home() / "receipts/data/acceptance-2026-10"
    pl = data / "pennylane"
    bank = [BankLine.from_pennylane(t) for f in ("tx_in.json", "tx_out.json") for t in json.loads((pl / f).read_text())]
    invoices = [i for i in (CustomerInvoice.from_pennylane(d) for d in json.loads((pl / "customer_invoices.json").read_text())) if i]
    st = load_settings(Path.home() / "receipts/data/settings.json")
    expenses = [Expense(o.doc_id, o.extraction, o.decision) for o, _ in _october(None)]
    rep = build_report("2026-10", expenses, bank, invoices, vehicle_names={v.plate: v.name for v in st.vehicles},
                       default_plate=next((v.plate for v in st.vehicles if v.kind == "utility"), None))
    t = rep.totals
    expected = {"collected": 2576.0, "reverse_charge": 52.51, "deductible": 158.58, "forecast": 8291.0}
    print("poste                 app        fichier d'Antoine")
    for k, v in expected.items():
        print(f"{k:20} {t[k]:10.2f} {v:10.2f}")
    print("net (app)", t["net"], "| carburant du mois", t["fuel_month"], rep.fuel_by_vehicle)
    print("\ndéductible:"); [print("  ", x) for x in rep.deductible]
    print("autoliquidation:"); [print("  ", x) for x in rep.reverse_charge]
    print("collectée:"); [print("  ", x) for x in rep.collected + rep.collected_no_vat]
    print("prélèvements non rapprochés:"); [print("  ", x) for x in rep.unmatched_debits]
    print("sans justificatif:", len(rep.missing_documents)); [print("  ", x.date, x.who[:45], x.ttc, x.note) for x in rep.missing_documents]
    print("en attente:"); [print("  ", x) for x in rep.waiting_payment]
    print("étrangère:", {c: r2(sum(x.vat for x in v)) for c, v in rep.foreign_vat.items()})
    print(write_xlsx(rep, data / "vat" / "TVA_Octobre_2026_app.xlsx"))
    return 0


if __name__ == "__main__":
    raise SystemExit(october_test())
