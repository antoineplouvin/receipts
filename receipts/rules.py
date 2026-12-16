"""Accounting rules: from what a document says (`Extraction`) to where it goes (`Decision`).

Deterministic on purpose: every outcome can be traced to a rule below, and the
rules are tested without calling the API. Settings that are an accounting choice
(not a fact) live in `Settings` so Antoine / Experial can confirm them.

Order of precedence (from the October 2026 manual check):
  non-receipt / fine  >  duplicate  >  other month  >  fuel  >  with / without VAT
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .models import Decision, DocType, Extraction, Flag, Folder, ItemKind, Status

EU = {
    "AT", "BE", "BG", "CY", "CZ", "DE", "DK", "EE", "ES", "FI", "FR", "GR", "EL", "HR", "HU", "IE",
    "IT", "LT", "LU", "LV", "MT", "NL", "PL", "PT", "RO", "SE", "SI", "SK",
}

# Bodies that collect traffic fines: a payment to them is a fine, whatever the document says.
FINE_COLLECTORS = re.compile(r"\b(nivi|antai|polizia\s+(municipale|locale)|police\s+municipale|bu(ß|ss)geld|multa|mandat\s+de\s+paiement)\b", re.I)

NON_RECEIPT_TYPES = {
    DocType.marketing_or_info_email,
    DocType.terms_email,
    DocType.account_statement,
    DocType.payment_failed_notice,
    DocType.credit_note_or_refund,
    DocType.quote,
}

# French VAT on these is not recoverable (SPEC §5: hotels, transport, tolls).
NON_RECOVERABLE_KINDS = {ItemKind.accommodation, ItemKind.passenger_transport, ItemKind.toll_vignette}
PERSONAL_KINDS = {ItemKind.alcohol, ItemKind.tobacco}


@dataclass
class Settings:
    home_country: str = "FR"
    # Share of French fuel VAT that is recoverable. Antoine (9 Dec 2026): the utility
    # vehicle recovers 100 %, the tourism car (rarely used) 80 %.
    fuel_vat_recoverable_share: float = 1.0  # default vehicle: the utility vehicle
    # Plate (letters/digits only, upper case) -> share, for vehicles other than the default.
    # Real plates live in the NAS settings, not in git.
    vehicle_fuel_shares: dict = field(default_factory=dict)
    vehicles: list = field(default_factory=list)
    # Known people (owner, staff, crew). Later the crew list comes from CPN Travels per mission.
    people: list = field(default_factory=list)

    def fuel_share(self, plate: Optional[str]) -> float:
        key = re.sub(r"[^0-9A-Z]", "", (plate or "").upper())
        return self.vehicle_fuel_shares.get(key, self.fuel_vat_recoverable_share)
    # Treat French tolls as non-recoverable (SPEC §5).
    tolls_non_recoverable: bool = True


@dataclass
class Person:
    name: str
    role: str  # "owner" | "staff" | "crew" | "associate"
    business_from: Optional[str] = None  # YYYY-MM-DD; None = always
    business_until: Optional[str] = None  # YYYY-MM-DD; None = no end
    usual_vehicle_plate: Optional[str] = None  # e.g. crew 2 usually takes the tourism car

    def is_business_on(self, date: Optional[str]) -> bool:
        if not date:
            return True
        return (self.business_from or "0000") <= date <= (self.business_until or "9999")


def _tokens(name: str) -> set[str]:
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return {t for t in re.split(r"[^a-z]+", s) if len(t) > 1}


def match_person(traveller: str, people: list) -> Optional["Person"]:
    """A traveller matches a person when all of the person's name words appear in it
    (tickets print "PLOUVIN Antoine", "M. Antoine Plouvin", "Antoine Plouvin (60+)")."""
    t = _tokens(traveller)
    best = None
    for p in people:
        pt = _tokens(p.name)
        if pt and pt <= t and (best is None or len(pt) > len(_tokens(best.name))):
            best = p
    return best


@dataclass
class Vehicle:
    name: str
    plate: str
    kind: str  # "utility" | "tourism"
    fuel_vat_share: float
    owner: str = "company"  # "company" | "personal" (Antoine's own car, used when the company cars are not enough)
    fiscal_hp: int | None = None  # carte grise P.6 (CV), for the mileage-allowance scale
    registered_to: str = ""  # carte grise C.1 holder, as Antoine gave it


# VAT rates in force in the countries we buy from most (2026). Only used to tell a French rate charged by a
# foreign seller (OSS) from the seller's own VAT. A country missing here is never second-guessed.
COUNTRY_VAT_RATES = {
    "DE": {19, 7}, "IT": {22, 10, 5, 4}, "ES": {21, 10, 4}, "BE": {21, 12, 6}, "NL": {21, 9},
    "IE": {23, 13.5, 9, 4.8}, "LU": {17, 14, 8, 3}, "PT": {23, 13, 6}, "DK": {25}, "SE": {25, 12, 6},
    "PL": {23, 8, 5}, "CZ": {21, 12}, "CH": {8.1, 3.8, 2.6}, "NO": {25, 15, 12},
}
FR_VAT_RATES = {20, 10, 5.5, 2.1}


def _fmt_rate(r) -> str:
    return f"{r:g}".replace(".", ",")


def _french_rate_only(ex, country: str) -> bool:
    own = COUNTRY_VAT_RATES.get(country)
    rates = [l.rate_percent for l in ex.vat_lines if l.rate_percent]
    return bool(own and rates) and all(r in FR_VAT_RATES and r not in own for r in rates)


def load_settings(path) -> "Settings":
    """Settings file outside git (cpn-ops: ~/receipts/data/settings.json; NAS: the app's config)."""
    import json
    from pathlib import Path

    p = Path(path)
    if not p.exists():
        return Settings()
    raw = json.loads(p.read_text())
    vehicles = [Vehicle(**v) for v in raw.get("vehicles", [])]
    st = Settings(vehicles=vehicles, people=[Person(**p) for p in raw.get("people", [])])
    default = next((v for v in vehicles if v.kind == "utility"), None)
    if default:
        st.fuel_vat_recoverable_share = default.fuel_vat_share
    st.vehicle_fuel_shares = {re.sub(r"[^0-9A-Z]", "", v.plate.upper()): v.fuel_vat_share for v in vehicles}
    return st


@dataclass
class DocContext:
    doc_id: str
    received_date: Optional[str]  # when the document reached us (email date, upload date)
    period: str  # month being booked, "YYYY-MM"
    duplicate_of: Optional[str] = None  # set by dedupe.find_duplicates
    same_label_twice: bool = False  # set by dedupe.find_same_label_twice
    vehicle_plate: Optional[str] = None  # answered at capture ("Which car?"); beats the plate read on the ticket
    captured_by: Optional[str] = None  # person who sent the document (magic link / email sender)
    notes: list[str] = field(default_factory=list)


def _fr_date(d: Optional[str]) -> str:
    return f"{d[8:10]}/{d[5:7]}/{d[:4]}" if d and re.match(r"^\d{4}-\d{2}-\d{2}", d) else (d or "")


def _month(date: Optional[str]) -> Optional[str]:
    return date[:7] if date and re.match(r"^\d{4}-\d{2}", date) else None


def _amount(items: Iterable, kinds: set) -> float:
    return sum((i.amount_incl_vat or 0.0) for i in items if i.kind in kinds)


def _round(x: float) -> float:
    return round(x + 1e-9, 2)


def vehicle_for_fuel(ex: Extraction, ctx: "DocContext", settings: "Settings") -> Optional[str]:
    """Which car a fuel ticket is for: the answer given at capture, else the plate printed on the
    ticket, else the usual car of the person who sent it, else None (= default utility vehicle)."""
    if ctx.vehicle_plate:
        return ctx.vehicle_plate
    if ex.vehicle_plate:
        return ex.vehicle_plate
    if ctx.captured_by and settings.people:
        person = match_person(ctx.captured_by, settings.people)
        if person and person.usual_vehicle_plate:
            return person.usual_vehicle_plate
    return None


def consistency_problems(ex: Extraction) -> list[str]:
    """Arithmetic checks on what was read: totals, VAT lines, rates."""
    out: list[str] = []
    if ex.total_incl_vat is None:
        out.append("montant TTC non lu")
    if not (ex.issue_date or ex.payment_date):
        out.append("date non lue")
    t, h, v = ex.total_incl_vat, ex.total_excl_vat, ex.vat_total
    if t is not None and h is not None and v is not None and abs(h + v - t) > 0.02:
        lodging = any(i.kind == ItemKind.accommodation for i in ex.items)
        # Hotels add the tourist tax outside VAT: TTC above HT + TVA is normal there.
        if not (lodging and h + v < t):
            out.append(f"HT {h:.2f} + TVA {v:.2f} ≠ TTC {t:.2f}")
    amounts = [line.vat_amount for line in ex.vat_lines if line.vat_amount is not None]
    if v is not None and amounts and abs(sum(amounts) - v) > 0.02:
        out.append(f"lignes de TVA {sum(amounts):.2f} ≠ TVA totale {v:.2f}")
    for line in ex.vat_lines:
        if line.rate_percent and line.base_excl_vat is not None and line.vat_amount is not None:
            expected = line.base_excl_vat * line.rate_percent / 100
            if abs(expected - line.vat_amount) > max(0.03, abs(expected) * 0.01):
                out.append(f"TVA {line.rate_percent:g} % sur {line.base_excl_vat:.2f} = {expected:.2f}, lu {line.vat_amount:.2f}")
    if v and t is not None and abs(v) > abs(t):
        out.append("TVA supérieure au TTC")
    return out


def decide(ex: Extraction, ctx: DocContext, settings: Settings = Settings()) -> Decision:
    flags: list[Flag] = []
    notes: list[str] = list(ctx.notes)
    home = settings.home_country

    real_date = ex.issue_date or ex.payment_date
    # Trains and hotels (Antoine, 10 Dec 2026): filed on the day they were paid (easy to find
    # back with the bank), with a note giving the travel / stay dates when they fall in another month.
    travel = any(i.kind in (ItemKind.passenger_transport, ItemKind.accommodation) for i in ex.items)
    if travel and ex.payment_date:
        real_date = ex.payment_date
    if travel and ex.service_start and _month(ex.service_start) != _month(real_date):
        end = f" au {_fr_date(ex.service_end)}" if ex.service_end and ex.service_end != ex.service_start else ""
        notes.append(f"Réservation pour le {_fr_date(ex.service_start)}{end}")
    currency = (ex.currency or "EUR").upper()
    total = ex.total_incl_vat
    if currency != "EUR":
        flags.append(Flag.foreign_currency)
        notes.append(f"Montant en {currency} : le montant en EUR vient de la ligne bancaire")
        total = ex.amount_in_eur_shown  # None until matched with the bank
    vat_charged = ex.vat_total or 0.0
    if currency != "EUR":
        vat_charged = 0.0 if not ex.vat_total else vat_charged  # in document currency; converted later
    vat_country = (ex.vat_country or (ex.supplier_country if vat_charged else None) or "").upper() or None
    supplier_country = (ex.supplier_country or "").upper() or None

    # The reader's own doubts are kept as notes; only numbers that do not add up send the
    # document to review (most doubts were trivia: "photographed upside down", ...).
    notes += [f"Lecture : {d}" for d in ex.reading_doubts]
    problems = consistency_problems(ex) if ex.is_expense_evidence else []
    if problems:
        flags.append(Flag.reading_doubt)
        notes += [f"Contrôle : {p}" for p in problems]

    def result(folder: Folder, status: Status, vat_recoverable: float = 0.0) -> Decision:
        return Decision(
            folder=folder,
            status=status,
            real_date=real_date,
            supplier=ex.supplier_name,
            reference=ex.document_number or ex.booking_reference,
            total_incl_vat=total,
            currency=currency,
            vat_charged=_round(vat_charged),
            vat_recoverable=_round(vat_recoverable),
            flags=list(dict.fromkeys(flags)),
            duplicate_of=ctx.duplicate_of,
            notes=notes,
        )

    # 1. Fines: never an expense to deduct (SPEC §5).
    if ex.doc_type == DocType.fine_or_penalty or FINE_COLLECTORS.search(f"{ex.supplier_name or ''} {ex.supplier_legal_name or ''}"):
        flags.append(Flag.fine)
        notes.append("Probablement une amende : non déductible, ne pas comptabiliser en charge")
        return result(Folder.duplicate_or_non_receipt, Status.to_check)

    # 2. Not a receipt at all.
    if ex.doc_type in NON_RECEIPT_TYPES or not ex.is_expense_evidence:
        flags.append(Flag.non_receipt)
        if ex.doc_type == DocType.credit_note_or_refund or (total or 0) < 0:
            flags.append(Flag.refund)
        return result(Folder.duplicate_or_non_receipt, Status.non_receipt)

    # 3. Duplicate of a document we keep.
    if ctx.duplicate_of:
        flags.append(Flag.duplicate)
        return result(Folder.duplicate_or_non_receipt, Status.duplicate)

    # --- VAT that can be recovered -------------------------------------------------
    items = ex.items
    item_total = sum((i.amount_incl_vat or 0.0) for i in items) or (ex.total_incl_vat or 0.0)
    fuel_amount = _amount(items, {ItemKind.fuel})
    is_fuel = fuel_amount > 0 and fuel_amount >= 0.5 * item_total or (ex.fuel_liters or 0) > 0 and not items
    personal_amount = _amount(items, PERSONAL_KINDS)
    shop_amount = _amount(items, {ItemKind.food_drink, ItemKind.shop_other}) if is_fuel else 0.0
    non_recoverable_kinds = set(NON_RECOVERABLE_KINDS)
    if not settings.tolls_non_recoverable:
        non_recoverable_kinds.discard(ItemKind.toll_vignette)
    nature_amount = _amount(items, non_recoverable_kinds)

    if personal_amount:
        flags.append(Flag.personal_items)
        notes.append(f"Dépense personnelle à exclure : {personal_amount:.2f} € ({', '.join(i.description for i in items if i.kind in PERSONAL_KINDS)})")
    if shop_amount:
        flags.append(Flag.shop_items_on_fuel)
        notes.append(f"Achats boutique sur le ticket carburant : {shop_amount:.2f} €")
    if ex.doc_type == DocType.card_slip:
        flags.append(Flag.card_slip_only)
        notes.append("Ticket de carte seul (pas de détail)")
    # Ask for the real invoice only where it would let us recover French VAT.
    invoice_would_help = (supplier_country in (None, home)) and nature_amount < 0.5 * (item_total or 1) and not (
        ex.supplier_name and re.search(r"booking\.com|airbnb", ex.supplier_name, re.I)
    )
    if ex.doc_type in (DocType.payment_receipt, DocType.order_confirmation) and not ex.refers_to_document_number and invoice_would_help:
        flags.append(Flag.not_an_invoice)
        notes.append("Ticket de paiement, pas une facture : demander la facture")

    if ex.reverse_charge_mention or (
        vat_charged == 0 and supplier_country and supplier_country != home and not ex.vat_exemption_mention
        and supplier_country in EU and ex.buyer_vat_number_on_document
    ):
        flags.append(Flag.reverse_charge)
    if ex.vat_exemption_mention and vat_charged == 0:
        flags.append(Flag.vat_exempt_supplier)
        notes.append(ex.vat_exemption_mention)

    # A foreign seller charging a French rate that its own country does not have (DeepL, DE, 20 %) is charging
    # French VAT (OSS), whatever country the reader named.
    if vat_country and vat_country != home and _french_rate_only(ex, vat_country):
        notes.append(f"Taux {', '.join(_fmt_rate(l.rate_percent) for l in ex.vat_lines)} % : taux français, pas un taux "
                     f"{vat_country} : TVA française")
        vat_country = home

    recoverable = 0.0
    if vat_charged and currency == "EUR":
        if vat_country and vat_country != home:
            flags.append(Flag.foreign_vat)
            notes.append(f"TVA {vat_country} {vat_charged:.2f} € non récupérable en France")
        else:
            if supplier_country and supplier_country != home:
                flags.append(Flag.oss_french_vat)
                notes.append("TVA FR facturée par un vendeur étranger (OSS) : déduite comme une TVA française")
            base = item_total or (ex.total_incl_vat or 0.0)
            excluded = personal_amount + nature_amount
            if is_fuel:
                excluded += shop_amount
            share = max(0.0, (base - excluded) / base) if base else 1.0
            if nature_amount and nature_amount >= 0.5 * base:
                flags.append(Flag.non_recoverable_by_nature)
            recoverable = vat_charged * share
            if is_fuel:
                fuel_share = fuel_amount / base if base and fuel_amount else 1.0
                plate = vehicle_for_fuel(ex, ctx, settings)
                recoverable = vat_charged * min(share, fuel_share) * settings.fuel_share(plate)
                key = re.sub(r"[^0-9A-Z]", "", (plate or "").upper())
                car = next((v for v in settings.vehicles if re.sub(r"[^0-9A-Z]", "", v.plate.upper()) == key), None)
                if car and car.owner == "personal":
                    flags.append(Flag.personal_vehicle)
                    notes.append(f"{car.name} : voiture personnelle. Pas une dépense de la société : remboursée en "
                                 "indemnités kilométriques (km × barème fiscal selon la puissance), sans TVA. "
                                 "Le ticket sert de trace du trajet.")
    elif vat_charged and currency != "EUR" and vat_country == home and supplier_country != home:
        # e.g. a US seller charging French VAT in USD (Runway): recoverable, amount from the bank.
        flags.append(Flag.oss_french_vat)
        notes.append("TVA FR facturée en devise par un prestataire étranger (OSS) : montant EUR à reprendre du relevé")
    if not vat_charged and nature_amount and nature_amount >= 0.5 * item_total:
        flags.append(Flag.non_recoverable_by_nature)

    # Who travelled: unknown people or known non-business people go to review.
    if settings.people:
        for name in ex.traveller_names:
            person = match_person(name, settings.people)
            if person is None:
                flags.append(Flag.unknown_traveller)
                notes.append(f"Voyageur non reconnu : {name} — équipe ou dépense personnelle ?")
            elif not person.is_business_on(real_date):
                flags.append(Flag.personal_traveller)
                notes.append(f"{person.name} : frais non pris en charge par la société à cette date — dépense personnelle ?")

    if ctx.same_label_twice:
        flags.append(Flag.same_label_twice)
        notes.append("Le même libellé numéroté est facturé deux fois ce mois-ci par ce fournisseur")

    # --- status ------------------------------------------------------------------
    status = Status.ok
    if {Flag.personal_items, Flag.shop_items_on_fuel, Flag.card_slip_only, Flag.not_an_invoice} & set(flags):
        status = Status.note
    # French VAT charged by a foreign seller (OSS): deducted like any French VAT. Many sellers (Bambu Lab)
    # offer no way to buy without VAT even with a VAT number (Antoine, 16 Dec 2026), so it is not held back.
    if {Flag.same_label_twice, Flag.unknown_traveller, Flag.personal_traveller} & set(flags):
        status = Status.to_check
    if Flag.oss_french_vat in flags and Flag.foreign_currency in flags:
        status = Status.to_check  # the EUR VAT comes from the bank line

    # Fuel for Antoine's own car (Antoine, 10 Dec 2026): paid with his personal card and refunded as a
    # mileage allowance, so the ticket is never booked as a company expense and no VAT is recovered.
    if Flag.personal_vehicle in flags:
        return result(Folder.duplicate_or_non_receipt, Status.note, 0.0)

    # 4. Other month: filed in its real month (SPEC §5 "wrong month").
    if _month(real_date) and _month(real_date) != ctx.period:
        flags.append(Flag.other_month)
        notes.insert(0, f"Pièce de {real_date[5:7]}/{real_date[:4]} reçue en {ctx.period[5:]}/{ctx.period[:4]}")
        return result(Folder.other_month, status if status != Status.ok else Status.other_month, recoverable)

    # 5. Fuel / with VAT / without VAT.
    if is_fuel:
        return result(Folder.fuel, status, recoverable)
    if Flag.oss_french_vat in flags or recoverable > 0:
        return result(Folder.with_vat, status, recoverable)
    return result(Folder.without_vat, status, 0.0)
