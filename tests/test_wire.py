from receipts.models import DocType, Extraction
from receipts.wire import schema_stats, to_internal, wire_model


def test_wire_schema_within_api_limits():
    s = schema_stats(wire_model(Extraction))
    assert s["optional"] <= 24 and s["unions"] <= 16


def test_round_trip_empty_strings_become_none():
    W = wire_model(Extraction)
    data = {k: "" for k, f in W.model_fields.items() if f.annotation is str}
    data.update(doc_type="invoice", is_expense_evidence=True, summary_fr="x", reverse_charge_mention=False,
                payment_method="unknown", vat_lines=[], items=[], reading_doubts=[],
                total_incl_vat=10.0, total_excl_vat=None, vat_total=0.0, amount_in_eur_shown=None, fuel_liters=None)
    ex = to_internal(Extraction, W.model_validate(data))
    assert ex.doc_type == DocType.invoice and ex.supplier_name is None and ex.total_incl_vat == 10.0
