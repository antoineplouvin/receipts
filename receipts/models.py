"""Data shapes.

`Extraction` is what Claude reads from one document: facts only, no accounting
judgement. `Decision` is what our own rules (rules.py) conclude from it. Keeping
the two apart makes every classification explainable and testable without the API.
"""

from __future__ import annotations

from enum import Enum
from typing import List, Optional

from pydantic import BaseModel, Field


# --------------------------------------------------------------------------- reading


class DocType(str, Enum):
    invoice = "invoice"  # facture
    receipt = "receipt"  # ticket de caisse / reçu with detail
    card_slip = "card_slip"  # card terminal slip only (no item detail)
    booking_confirmation = "booking_confirmation"  # hotel / Airbnb / travel booking
    order_confirmation = "order_confirmation"  # "your order", not the invoice
    payment_receipt = "payment_receipt"  # "payment received / receipt for invoice X"
    credit_note_or_refund = "credit_note_or_refund"
    payment_failed_notice = "payment_failed_notice"
    marketing_or_info_email = "marketing_or_info_email"
    terms_email = "terms_email"  # terms & conditions, policy updates
    account_statement = "account_statement"  # PayPal / bank / account summary
    fine_or_penalty = "fine_or_penalty"  # traffic fine, penalty, or payment of one
    quote = "quote"
    other = "other"


class ItemKind(str, Enum):
    fuel = "fuel"
    alcohol = "alcohol"
    tobacco = "tobacco"
    food_drink = "food_drink"
    shop_other = "shop_other"
    accommodation = "accommodation"
    passenger_transport = "passenger_transport"  # train, flight, ferry, taxi
    toll_vignette = "toll_vignette"
    parking = "parking"
    subscription_software = "subscription_software"
    service = "service"
    goods = "goods"
    fee = "fee"
    other = "other"


class PaymentMethod(str, Enum):
    card = "card"
    bank_transfer = "bank_transfer"
    direct_debit = "direct_debit"
    paypal = "paypal"
    cash = "cash"
    not_paid_yet = "not_paid_yet"
    unknown = "unknown"


class VatLine(BaseModel):
    rate_percent: Optional[float] = Field(None, description="VAT rate, e.g. 20 or 5.5")
    base_excl_vat: Optional[float] = None
    vat_amount: Optional[float] = None


class Item(BaseModel):
    description: str
    amount_incl_vat: Optional[float] = None
    kind: ItemKind


class Extraction(BaseModel):
    doc_type: DocType
    is_expense_evidence: bool = Field(
        description="True only if this document proves a purchase (invoice, receipt, card slip, "
        "booking confirmation with price). False for marketing, notices, statements, T&C."
    )
    language: Optional[str] = Field(None, description="ISO 639-1 code of the document language")

    supplier_name: Optional[str] = None
    supplier_legal_name: Optional[str] = None
    supplier_country: Optional[str] = Field(None, description="ISO 3166-1 alpha-2 of the supplier's establishment")
    supplier_vat_number: Optional[str] = None
    platform_name: Optional[str] = Field(
        None, description="Marketplace/booking platform when different from the real seller (Amazon, Booking.com, Airbnb)"
    )
    buyer_name: Optional[str] = None
    buyer_vat_number_on_document: Optional[str] = None

    document_number: Optional[str] = Field(None, description="Invoice / receipt / ticket number")
    booking_reference: Optional[str] = Field(None, description="Booking, order or confirmation number")
    refers_to_document_number: Optional[str] = Field(
        None, description="For receipts/payment confirmations: the invoice number they refer to"
    )

    issue_date: Optional[str] = Field(None, description="YYYY-MM-DD, the date printed as document/invoice/ticket date")
    payment_date: Optional[str] = Field(None, description="YYYY-MM-DD if a payment date is shown")
    due_date: Optional[str] = Field(None, description="YYYY-MM-DD payment due date (date d'échéance) if the document shows one")
    service_start: Optional[str] = Field(None, description="YYYY-MM-DD start of stay/subscription period, if any")
    service_end: Optional[str] = Field(None, description="YYYY-MM-DD end of stay/subscription period, if any")

    currency: Optional[str] = Field(None, description="ISO 4217 of the document totals")
    total_incl_vat: Optional[float] = Field(None, description="Total to pay incl. VAT, in document currency; negative for refunds")
    total_excl_vat: Optional[float] = None
    vat_lines: List[VatLine] = Field(default_factory=list)
    vat_total: Optional[float] = Field(None, description="Total VAT actually charged on the document (0 if none)")
    vat_country: Optional[str] = Field(
        None, description="ISO alpha-2 of the country whose VAT is charged (e.g. FR when a foreign seller charges French VAT)"
    )
    amount_in_eur_shown: Optional[float] = Field(None, description="EUR equivalent if the document itself shows one")

    reverse_charge_mention: bool = Field(False, description="Mentions autoliquidation / reverse charge / art. 194 / art. 196")
    vat_exemption_mention: Optional[str] = Field(None, description="Exact exemption wording, e.g. 'TVA non applicable, art. 293 B du CGI'")

    payment_method: PaymentMethod = PaymentMethod.unknown
    card_last4: Optional[str] = None

    items: List[Item] = Field(default_factory=list)
    fuel_liters: Optional[float] = None
    fuel_type: Optional[str] = None
    vehicle_plate: Optional[str] = Field(None, description="Vehicle registration plate if printed (fleet/fuel cards often print it)")

    traveller_names: List[str] = Field(
        default_factory=list, description="Passenger / guest / traveller names printed (train, flight, ferry, hotel, rental)"
    )
    city: Optional[str] = None
    summary_fr: str = Field(description="One short line in French: what was bought (e.g. 'Nuit d'hôtel à Mirano')")
    reading_doubts: List[str] = Field(
        default_factory=list, description="Anything unreadable, ambiguous or suspicious, in short English"
    )


# --------------------------------------------------------------------------- decision


class Folder(str, Enum):
    """The monthly-pack folders (SPEC §9), in the order of Antoine's October pack."""

    with_vat = "1 - Facture avec TVA"
    without_vat = "2 - Facture sans TVA"
    fuel = "3 - Carburant"
    other_month = "6 - Autres mois"
    duplicate_or_non_receipt = "7 - Doublons et non-justificatifs"


class Status(str, Enum):
    ok = "OK"
    note = "À noter"
    to_check = "À vérifier"
    other_month = "Autre mois"
    duplicate = "Doublon"
    non_receipt = "Non-justificatif"


class Flag(str, Enum):
    foreign_vat = "FOREIGN_VAT"  # VAT of another country: not recoverable in France
    oss_french_vat = "OSS_FRENCH_VAT"  # foreign seller charging French VAT
    reverse_charge = "REVERSE_CHARGE"
    vat_exempt_supplier = "VAT_EXEMPT_SUPPLIER"  # e.g. art. 293 B
    non_recoverable_by_nature = "NON_RECOVERABLE_BY_NATURE"  # hotels, passenger transport, tolls
    personal_items = "PERSONAL_ITEMS"
    shop_items_on_fuel = "SHOP_ITEMS_ON_FUEL"
    fine = "FINE"
    card_slip_only = "CARD_SLIP_ONLY"
    not_an_invoice = "NOT_AN_INVOICE"  # payment ticket only: ask the supplier for the invoice
    foreign_currency = "FOREIGN_CURRENCY"  # EUR amount must come from the bank line
    other_month = "OTHER_MONTH"
    duplicate = "DUPLICATE"
    non_receipt = "NON_RECEIPT"
    refund = "REFUND"
    unreadable = "UNREADABLE"
    reading_doubt = "READING_DOUBT"
    same_label_twice = "SAME_LABEL_TWICE"  # same supplier bills the same label twice in the month
    unknown_traveller = "UNKNOWN_TRAVELLER"  # a traveller who is not known staff/crew
    personal_traveller = "PERSONAL_TRAVELLER"  # a known person whose costs are not (or no longer) business
    personal_vehicle = "PERSONAL_VEHICLE"  # fuel for a privately owned car used for the business


class Decision(BaseModel):
    folder: Folder
    status: Status
    real_date: Optional[str]
    supplier: Optional[str]
    reference: Optional[str]
    total_incl_vat: Optional[float]
    currency: Optional[str]
    vat_charged: float = 0.0
    vat_recoverable: float = 0.0
    flags: List[Flag] = Field(default_factory=list)
    duplicate_of: Optional[str] = None  # doc id of the kept document
    notes: List[str] = Field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        """Only doubtful documents go to the review screen (SPEC §5)."""
        return self.status in (Status.to_check,) or Flag.unreadable in self.flags or Flag.reading_doubt in self.flags
