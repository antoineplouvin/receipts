"""Monthly VAT report on made-up data (no real amounts)."""

from receipts.models import Decision, DocType, Extraction, Flag, Folder, Item, ItemKind, PaymentMethod, Status
from receipts.vat import BankLine, CustomerInvoice, Expense, build_report

M = "2027-03"


def exp(doc_id, total, vat_rec=0.0, folder=Folder.with_vat, flags=(), country="FR", method=PaymentMethod.card,
        date="2027-03-05", pay=None, kind=ItemKind.service, number=None, supplier="Supplier", currency="EUR", vat_total=None):
    ex = Extraction(doc_type=DocType.invoice, is_expense_evidence=True, supplier_name=supplier, supplier_country=country,
                    issue_date=date, payment_date=pay, currency=currency, total_incl_vat=total,
                    vat_total=vat_rec if vat_total is None else vat_total, payment_method=method,
                    document_number=number, summary_fr="x", items=[Item(description="x", amount_incl_vat=total, kind=kind)])
    dec = Decision(folder=folder, status=Status.ok, real_date=date, supplier=supplier, reference=number,
                   total_incl_vat=total if currency == "EUR" else None, currency=currency,
                   vat_charged=vat_rec, vat_recoverable=vat_rec, flags=list(flags))
    return Expense(doc_id, ex, dec)


def bank(i, date, label, amount, account="COMPTE COURANT"):
    return BankLine(str(i), date, label, amount, account)


def test_collected_split_and_forecast():
    inv = [CustomerInvoice("F-2027-01-1", "Client A", "2027-01-10", 120.0, 100.0, 20.0),
           CustomerInvoice("F-2027-01-2", "Client A", "2027-01-10", 60.0, 50.0, 10.0),
           CustomerInvoice("F-2027-02-3", "Client B", "2027-02-10", 240.0, 200.0, 40.0),
           CustomerInvoice("F-2027-02-4", "Client C", "2027-02-10", 36.0, 30.0, 6.0),
           CustomerInvoice("F-2027-03-5", "Client C", "2027-03-02", -36.0, -30.0, -6.0)]  # credit note
    b = [bank(1, "2027-03-03", "VIREMENT EN VOTRE FAVEUR CLIENT A /F-2027-01-1/F-2027-01-2", 180.0),
         bank(2, "2027-03-09", "VIREMENT EN VOTRE FAVEUR FOREIGN PLATFORM", 50.0),
         bank(3, "2027-03-10", "VIREMENT EN VOTRE FAVEUR DE E.U.R.L. ANTOINE PLOUVIN", 500.0)]
    rep = build_report(M, [], b, inv, previous_credit=0.0)
    assert [(x.ref, x.vat) for x in rep.collected] == [("F-2027-01-1", 20.0), ("F-2027-01-2", 10.0)]
    assert rep.collected_no_vat[0].status == "À vérifier"  # money without an invoice
    assert [x.ref for x in rep.forecast] == ["F-2027-02-3"]  # F-2027-02-4 is cancelled by its credit note
    assert rep.totals["collected"] == 30.0


def test_deductible_on_payment_and_fuel_apart():
    e1 = exp("a", 12.0, 2.0)                                                  # card, paid on its date
    e2 = exp("b", 60.0, 10.0, method=PaymentMethod.direct_debit, date="2027-03-20", pay="2027-04-20", number="INV12345")
    e3 = exp("c", 60.0, 10.0, folder=Folder.fuel, kind=ItemKind.fuel)
    e4 = exp("d", 30.0, 5.0, method=PaymentMethod.bank_transfer, date="2027-02-25", number="INV55555")
    b = [bank(1, "2027-03-31", "SUPPLIER CARD", -12.0, "Carte 1234"),
         bank(2, "2027-03-02", "VIREMENT EMIS vers SUPPLIER FACT INV55555", -30.0),
         bank(3, "2027-03-15", "PRELEVEMENT OTHER SUPPLIER", -99.0)]
    rep = build_report(M, [e1, e2, e3, e4], b, [], previous_credit=1.0)
    assert sorted((x.vat, x.date) for x in rep.deductible) == [(2.0, "2027-03-05"), (5.0, "2027-03-02")]
    assert rep.totals["fuel_month"] == 10.0 and rep.totals["deductible"] == 7.0  # fuel left out
    assert [x.ttc for x in rep.unmatched_debits] == [99.0]  # direct debit without a document
    assert rep.totals["net"] == -8.0 and rep.totals["credit_carried"] == 8.0


def test_reverse_charge_on_invoice_date_and_foreign_currency_from_bank():
    rc = exp("r", 100.0, country="IE", method=PaymentMethod.bank_transfer, flags=[Flag.vat_exempt_supplier])
    hotel = exp("h", 100.0, country="IT", kind=ItemKind.accommodation, flags=[Flag.foreign_vat], vat_total=10.0)
    hotel.dec.vat_charged, hotel.dec.vat_recoverable = 10.0, 0.0
    usd = exp("u", 24.0, 4.0, country="US", currency="USD", flags=[Flag.oss_french_vat], supplier="Videotool")
    usd.dec.vat_recoverable = 0.0
    b = [bank(1, "2027-03-31", "VIDEOTOOL NEW YORK", -20.0, "Carte 1234"), bank(2, "2027-03-31", "HOTEL", -100.0, "Carte 1234")]
    rep = build_report(M, [rc, hotel, usd], b, [], previous_credit=0.0)
    assert [(x.who, x.vat, x.status) for x in rep.reverse_charge] == [("Supplier", 20.0, "Non payée")]
    assert rep.totals["deductible_total"] == rep.totals["deductible"] + 20.0  # both sides
    (line,) = rep.deductible
    assert (line.ttc, line.vat, line.status) == (20.0, 3.33, "À valider")  # EUR from the bank, VAT scaled
    assert rep.foreign_vat == {"IT": rep.foreign_vat["IT"]} and rep.foreign_vat["IT"][0].vat == 10.0


def test_card_fed_twice_and_on_statement_date_counts_once():
    from receipts.vat import dedupe_card_lines

    a, b = "Carte 1111XXXXXX0338 MR X", "Carte 1111******0338 MR X"
    lines = [bank(1, "2027-03-16", "CLAUDE SUB", -90.0, a), bank(2, "2027-03-16", "CLAUDE SUB", -90.0, b),
             bank(3, "2027-03-31", "CLAUDE SUB", -90.0, a), bank(4, "2027-03-31", "CLAUDE SUB", -90.0, b),
             bank(5, "2027-03-31", "HOSTING", -20.0, a), bank(6, "2027-03-31", "HOSTING", -20.0, b),
             bank(7, "2027-03-31", "HOSTING", -20.0, b),  # two real purchases of 20
             bank(8, "2027-03-10", "SUPPLIER", -50.0)]
    kept = dedupe_card_lines(lines)
    assert sorted((l.label, l.date) for l in kept) == [("CLAUDE SUB", "2027-03-16"), ("HOSTING", "2027-03-31"),
                                                       ("HOSTING", "2027-03-31"), ("SUPPLIER", "2027-03-10")]


def test_invoice_to_pay_waits_for_the_bank():
    from receipts.vat import Expense, unconfirmed_payment_date
    e = exp("a", 120.0, 20.0, method=PaymentMethod.unknown, date="2026-11-20")
    assert unconfirmed_payment_date(e) == "2026-11-20"
    e.to_pay = True  # came in on invoices@
    assert unconfirmed_payment_date(e) is None


def test_direct_debit_not_in_bank_is_not_paid():
    from receipts.vat import unconfirmed_payment_date
    e = exp("a", 120.0, 20.0, method=PaymentMethod.direct_debit, date="2026-10-31", pay="2026-11-20")
    assert unconfirmed_payment_date(e) == "2026-11-20"
    assert unconfirmed_payment_date(e, bank_until="2026-11-10") == "2026-11-20"
    assert unconfirmed_payment_date(e, bank_until="2026-12-16") is None
