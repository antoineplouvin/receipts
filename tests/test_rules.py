"""Rules on made-up documents (no real amounts: CLAUDE.md). Each case mirrors a
situation from the October 2026 manual check."""

from receipts.dedupe import Doc, find_duplicates, find_same_label_twice
from receipts.models import DocType, Extraction, Flag, Folder, Item, ItemKind, Status, VatLine
from receipts.rules import DocContext, Settings, decide

PERIOD = "2026-10"


def ex(**kw) -> Extraction:
    base = dict(
        doc_type=DocType.invoice, is_expense_evidence=True, supplier_name="Supplier", supplier_country="FR",
        issue_date="2026-10-10", currency="EUR", total_incl_vat=120.0, vat_total=20.0, vat_country="FR",
        summary_fr="test",
    )
    base.update(kw)
    return Extraction(**base)


def ctx(**kw) -> DocContext:
    return DocContext(doc_id=kw.pop("doc_id", "d1"), received_date="2026-10-12", period=PERIOD, **kw)


def test_french_invoice_with_vat():
    d = decide(ex(), ctx())
    assert (d.folder, d.status, d.vat_recoverable) == (Folder.with_vat, Status.ok, 20.0)


def test_foreign_vat_not_recoverable():  # Austrian vignette, Pennylane had booked the VAT
    d = decide(ex(supplier_country="AT", vat_country="AT", total_incl_vat=12.0, vat_total=2.0,
                  items=[Item(description="Vignette", amount_incl_vat=12.0, kind=ItemKind.toll_vignette)]), ctx())
    assert d.folder == Folder.without_vat and d.vat_recoverable == 0 and Flag.foreign_vat in d.flags


def test_oss_french_vat_from_foreign_seller_is_deducted():  # DeepL / Infomaniak, Bambu Lab
    d = decide(ex(supplier_country="DE", vat_country="FR", total_incl_vat=6.0, vat_total=1.0), ctx())
    assert d.folder == Folder.with_vat and d.status == Status.ok and d.vat_recoverable == 1.0
    assert Flag.oss_french_vat in d.flags


def test_foreign_currency_oss():  # Runway: USD with French VAT
    d = decide(ex(supplier_country="US", vat_country="FR", currency="USD", total_incl_vat=50.0, vat_total=8.0), ctx())
    assert d.folder == Folder.with_vat and Flag.foreign_currency in d.flags and d.total_incl_vat is None


def test_reverse_charge():  # Anthropic Ireland, Venn, Amazon art. 194
    d = decide(ex(supplier_country="IE", vat_total=0, vat_country=None, reverse_charge_mention=True), ctx())
    assert d.folder == Folder.without_vat and Flag.reverse_charge in d.flags and d.status == Status.ok


def test_vat_exempt_supplier():  # art. 293 B
    d = decide(ex(vat_total=0, vat_country=None, vat_exemption_mention="TVA non applicable, art. 293 B du CGI"), ctx())
    assert d.folder == Folder.without_vat and Flag.vat_exempt_supplier in d.flags


def test_invented_vat_is_not_trusted():  # Mont-Blanc tunnel: no VAT printed
    d = decide(ex(supplier_country="IT", vat_total=0, vat_country=None,
                  items=[Item(description="Pedaggio", amount_incl_vat=50.0, kind=ItemKind.toll_vignette)]), ctx())
    assert d.folder == Folder.without_vat and d.vat_charged == 0


def test_french_hotel_vat_not_recoverable():
    d = decide(ex(total_incl_vat=110.0, vat_total=10.0,
                  items=[Item(description="Nuit", amount_incl_vat=110.0, kind=ItemKind.accommodation)]), ctx())
    assert d.folder == Folder.without_vat and d.vat_recoverable == 0 and Flag.non_recoverable_by_nature in d.flags


def test_french_fuel_full_vat():
    d = decide(ex(total_incl_vat=60.0, vat_total=10.0, fuel_liters=30,
                  items=[Item(description="Gazole", amount_incl_vat=60.0, kind=ItemKind.fuel)]), ctx())
    assert (d.folder, d.status, d.vat_recoverable) == (Folder.fuel, Status.ok, 10.0)


def test_fuel_share_setting():
    d = decide(ex(total_incl_vat=60.0, vat_total=10.0,
                  items=[Item(description="Gazole", amount_incl_vat=60.0, kind=ItemKind.fuel)]), ctx(),
               Settings(fuel_vat_recoverable_share=0.8))
    assert d.vat_recoverable == 8.0


def test_tourism_car_by_plate():
    s = Settings(vehicle_fuel_shares={"AB123CD": 0.8})
    fuel = dict(total_incl_vat=60.0, vat_total=10.0,
                items=[Item(description="Gazole", amount_incl_vat=60.0, kind=ItemKind.fuel)])
    assert decide(ex(vehicle_plate="ab-123-cd", **fuel), ctx(), s).vat_recoverable == 8.0
    assert decide(ex(**fuel), ctx(), s).vat_recoverable == 10.0  # no plate: utility vehicle


def test_foreign_fuel_with_beer():  # Petrol Sežana: beer to exclude, Slovenian VAT
    d = decide(ex(supplier_country="SI", vat_country="SI", total_incl_vat=53.0, vat_total=9.5,
                  items=[Item(description="Diesel", amount_incl_vat=50.0, kind=ItemKind.fuel),
                         Item(description="Pivo", amount_incl_vat=3.0, kind=ItemKind.alcohol)]), ctx())
    assert d.folder == Folder.fuel and d.status == Status.note and d.vat_recoverable == 0
    assert {Flag.personal_items, Flag.foreign_vat} <= set(d.flags)


def test_french_fuel_with_beer_excludes_its_vat():
    d = decide(ex(total_incl_vat=60.0, vat_total=10.0,
                  items=[Item(description="Gazole", amount_incl_vat=54.0, kind=ItemKind.fuel),
                         Item(description="Bière", amount_incl_vat=6.0, kind=ItemKind.alcohol)]), ctx())
    assert d.vat_recoverable == 9.0 and d.status == Status.note


def test_card_slip_only():  # Tamoil: slip without litres
    d = decide(ex(doc_type=DocType.card_slip, supplier_country="IT", vat_total=0, vat_country=None,
                  items=[Item(description="Carburante", amount_incl_vat=120.0, kind=ItemKind.fuel)]), ctx())
    assert d.folder == Folder.fuel and d.status == Status.note and Flag.card_slip_only in d.flags


def test_other_month():
    d = decide(ex(issue_date="2026-03-05"), ctx())
    assert d.folder == Folder.other_month and d.status == Status.other_month and Flag.other_month in d.flags


def test_other_month_payment_ticket_is_a_note():  # Passion Radio
    d = decide(ex(doc_type=DocType.payment_receipt, issue_date="2026-03-05"), ctx())
    assert d.folder == Folder.other_month and d.status == Status.note and Flag.not_an_invoice in d.flags


def test_non_receipts():
    for t in (DocType.marketing_or_info_email, DocType.terms_email, DocType.account_statement, DocType.payment_failed_notice):
        d = decide(ex(doc_type=t, is_expense_evidence=False, issue_date="2025-07-03"), ctx())
        assert d.folder == Folder.duplicate_or_non_receipt and d.status == Status.non_receipt


def test_refund_is_set_aside():  # Airbnb refund
    d = decide(ex(doc_type=DocType.credit_note_or_refund, total_incl_vat=-100.0, vat_total=0), ctx())
    assert d.status == Status.non_receipt and Flag.refund in d.flags


def test_fine():  # NIVI SpA
    d = decide(ex(doc_type=DocType.fine_or_penalty, supplier_country="IT", vat_total=0), ctx())
    assert d.folder == Folder.duplicate_or_non_receipt and d.status == Status.to_check and Flag.fine in d.flags


def test_duplicate_goes_to_folder_7():
    d = decide(ex(), ctx(duplicate_of="d0"))
    assert d.folder == Folder.duplicate_or_non_receipt and d.status == Status.duplicate and d.duplicate_of == "d0"


# ------------------------------------------------------------------ duplicates


def doc(i, **kw):
    return Doc(doc_id=f"d{i}", order=i, ex=ex(**kw))


def test_same_booking_twice_keeps_first():
    docs = [doc(0, doc_type=DocType.booking_confirmation, booking_reference="5000000001"),
            doc(1, doc_type=DocType.booking_confirmation, booking_reference="5000000001")]
    assert find_duplicates(docs) == {"d1": "d0"}


def test_booking_plus_payment_receipt_keeps_booking():
    docs = [doc(0, doc_type=DocType.payment_receipt, refers_to_document_number="HMABCDE123"),
            doc(1, doc_type=DocType.booking_confirmation, booking_reference="HMABCDE123")]
    assert find_duplicates(docs) == {"d0": "d1"}


def test_invoice_plus_receipt_keeps_invoice():  # Anthropic / Runway
    docs = [doc(0, doc_type=DocType.invoice, document_number="ABCD-0001"),
            doc(1, doc_type=DocType.payment_receipt, document_number="2222-3333", refers_to_document_number="ABCD-0001")]
    assert find_duplicates(docs) == {"d1": "d0"}


def test_order_confirmation_without_reference():  # ASFINAG vignette + order confirmation
    docs = [doc(0, doc_type=DocType.receipt, supplier_name="ASFINAG", total_incl_vat=12.0),
            doc(1, doc_type=DocType.order_confirmation, supplier_name="ASFINAG Maut Service GmbH", total_incl_vat=12.0)]
    assert find_duplicates(docs) == {"d1": "d0"}


def test_different_invoices_same_supplier_not_duplicates():  # OVH monthly invoices
    docs = [doc(0, supplier_name="OVH", document_number="FR11111111", total_incl_vat=10.0),
            doc(1, supplier_name="OVH", document_number="FR22222222", total_incl_vat=10.0)]
    assert find_duplicates(docs) == {}


def test_same_numbered_label_twice():  # Experial: two "Acompte n°1"
    lab = "Acompte n°1 sur honoraires comptables"
    docs = [doc(0, supplier_name="Experial Conseil", document_number="0000001", items=[Item(description=lab, amount_incl_vat=1.0, kind=ItemKind.service)]),
            doc(1, supplier_name="EXPERIAL-CONSEIL", document_number="0000002", items=[Item(description=lab, amount_incl_vat=2.0, kind=ItemKind.service)])]
    assert find_same_label_twice(docs, PERIOD) == {"d0", "d1"}
    d = decide(docs[0].ex, ctx(same_label_twice=True))
    assert d.status == Status.to_check


def test_settings_file_and_capture_answer(tmp_path):
    import json
    from receipts.rules import load_settings
    f = tmp_path / "settings.json"
    f.write_text(json.dumps({"vehicles": [
        {"name": "Van", "plate": "AA-111-AA", "kind": "utility", "fuel_vat_share": 1.0},
        {"name": "Car", "plate": "BB-222-BB", "kind": "tourism", "fuel_vat_share": 0.8}]}))
    s = load_settings(f)
    fuel = dict(total_incl_vat=60.0, vat_total=10.0,
                items=[Item(description="Gazole", amount_incl_vat=60.0, kind=ItemKind.fuel)])
    assert decide(ex(**fuel), ctx(), s).vat_recoverable == 10.0
    assert decide(ex(**fuel), ctx(vehicle_plate="BB222BB"), s).vat_recoverable == 8.0
    # the answer given at capture wins over a plate read on the ticket
    assert decide(ex(vehicle_plate="AA111AA", **fuel), ctx(vehicle_plate="BB-222-BB"), s).vat_recoverable == 8.0


def test_payment_to_fine_collector_is_a_fine():  # NIVI SpA, unreadable email
    d = decide(ex(doc_type=DocType.payment_receipt, is_expense_evidence=False, supplier_name="NIVI SPA", total_incl_vat=None), ctx())
    assert d.status == Status.to_check and Flag.fine in d.flags


def test_monthly_receipts_sharing_a_customer_id_are_not_duplicates():  # Castr
    docs = [doc(i, doc_type=DocType.payment_receipt, supplier_name="Castr", document_number=f"10{i}0-2000",
                refers_to_document_number="CUST01", issue_date=f"2026-0{i + 1}-26", total_incl_vat=20.0) for i in range(3)]
    assert find_duplicates(docs) == {}


def test_order_confirmation_with_its_own_number():  # ASFINAG: invoice no. vs order no.
    docs = [doc(0, doc_type=DocType.invoice, supplier_name="ASFINAG", document_number="400000000001", total_incl_vat=12.0),
            doc(1, doc_type=DocType.order_confirmation, supplier_name="ASFINAG", document_number="B26X0000001", total_incl_vat=12.0)]
    assert find_duplicates(docs) == {"d1": "d0"}


def test_foreign_or_hotel_payment_ticket_needs_no_invoice_request():
    hotel = decide(ex(doc_type=DocType.payment_receipt, issue_date="2026-03-05", vat_total=0, supplier_country="IT",
                      items=[Item(description="Room", amount_incl_vat=120.0, kind=ItemKind.accommodation)]), ctx())
    assert hotel.status == Status.other_month and Flag.not_an_invoice not in hotel.flags


def test_travellers():
    from receipts.rules import Person
    s = Settings(people=[Person(name="Alice Martin", role="owner"), Person(name="Bob Crew", role="crew"),
                         Person(name="Carl Martin", role="associate", business_until="2026-12-31")])
    train = dict(items=[Item(description="Train", amount_incl_vat=50.0, kind=ItemKind.passenger_transport)], vat_total=0)
    assert decide(ex(traveller_names=["MARTIN Alice", "Bob Crew"], **train), ctx(), s).status == Status.ok
    # Carl matches himself, not "Alice Martin" (needs all name words)
    assert decide(ex(traveller_names=["Carl Martin (60+)"], **train), ctx(), s).status == Status.ok
    late = decide(ex(issue_date="2027-01-15", traveller_names=["Carl Martin"], **train),
                  DocContext(doc_id="d", received_date=None, period="2027-01"), s)
    assert late.status == Status.to_check and Flag.personal_traveller in late.flags
    stranger = decide(ex(traveller_names=["Zoe Unknown"], **train), ctx(), s)
    assert stranger.status == Status.to_check and Flag.unknown_traveller in stranger.flags


def test_usual_vehicle_of_the_sender():  # crew 2 usually takes the tourism car
    from receipts.rules import Person
    s = Settings(vehicle_fuel_shares={"BB222BB": 0.8},
                 people=[Person(name="Bob Crew", role="crew", usual_vehicle_plate="BB-222-BB")])
    fuel = dict(total_incl_vat=60.0, vat_total=10.0, items=[Item(description="Gazole", amount_incl_vat=60.0, kind=ItemKind.fuel)])
    assert decide(ex(**fuel), ctx(captured_by="Bob Crew"), s).vat_recoverable == 8.0
    assert decide(ex(**fuel), ctx(captured_by="Bob Crew", vehicle_plate="AA111AA"), s).vat_recoverable == 10.0  # answer wins
    assert decide(ex(**fuel), ctx(), s).vat_recoverable == 10.0


def test_reader_doubts_alone_do_not_send_to_review():
    d = decide(ex(reading_doubts=["photographed upside down"]), ctx())
    assert Flag.reading_doubt not in d.flags and any("upside down" in n for n in d.notes)


def test_totals_that_do_not_add_up_go_to_review():
    from receipts.rules import consistency_problems

    bad = ex(total_incl_vat=120.0, total_excl_vat=100.0, vat_total=10.0)
    assert consistency_problems(bad)
    assert decide(bad, ctx()).needs_review
    hotel = ex(total_incl_vat=112.0, total_excl_vat=100.0, vat_total=10.0, vat_country="IT", supplier_country="IT",
               items=[Item(description="Nuit", amount_incl_vat=110.0, kind=ItemKind.accommodation)])
    assert not consistency_problems(hotel)  # tourist tax outside VAT


def test_fuel_for_personal_car_is_a_mileage_allowance():
    from receipts.rules import Vehicle

    st = Settings(vehicles=[Vehicle("Perso", "ZZ999ZZ", "tourism", 0.8, owner="personal")],
                  vehicle_fuel_shares={"ZZ999ZZ": 0.8})
    d = decide(ex(items=[Item(description="Gazole", amount_incl_vat=120.0, kind=ItemKind.fuel)]),
               ctx(vehicle_plate="ZZ999ZZ"), st)
    # Antoine's own car: refunded as mileage allowance, never a company expense, no VAT.
    assert d.folder == Folder.duplicate_or_non_receipt and d.vat_recoverable == 0.0
    assert Flag.personal_vehicle in d.flags and not d.needs_review


def test_german_seller_charging_french_rate_is_french_vat():
    from receipts.models import VatLine

    e = ex(supplier_name="DeepL SE", supplier_country="DE", vat_country="DE", total_incl_vat=12.0, vat_total=2.0,
           vat_lines=[VatLine(rate_percent=20, base_excl_vat=10.0, vat_amount=2.0)],
           items=[Item(description="Pro", amount_incl_vat=12.0, kind=ItemKind.service)])
    d = decide(e, ctx())
    assert Flag.oss_french_vat in d.flags and Flag.foreign_vat not in d.flags
