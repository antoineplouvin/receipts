from receipts.models import DocType, Extraction
from receipts.wire import schema_stats, to_internal, wire_model


def test_wire_schema_within_api_limits():
    s = schema_stats(wire_model(Extraction))
    assert s["optional"] <= 24 and s["unions"] <= 16


def test_round_trip_empty_strings_become_none():
    W = wire_model(Extraction)
    data = {k: "" for k, f in W.model_fields.items() if f.annotation is str}
    data.update(doc_type="invoice", is_expense_evidence=True, summary_fr="x", reverse_charge_mention=False,
                payment_method="unknown", vat_lines=[], items=[], reading_doubts=[], traveller_names=[],
                total_incl_vat=10.0, total_excl_vat=None, vat_total=0.0, amount_in_eur_shown=None, fuel_liters=None)
    ex = to_internal(Extraction, W.model_validate(data))
    assert ex.doc_type == DocType.invoice and ex.supplier_name is None and ex.total_incl_vat == 10.0


def test_cache_lookup_matches_read(tmp_path):
    import json
    from receipts.reader import Reader
    f = tmp_path / "a.pdf"; f.write_bytes(b"%PDF fake")
    r = Reader(tmp_path / "cache")
    ex = Extraction(doc_type=DocType.invoice, is_expense_evidence=True, summary_fr="x")
    r._cache_path(r._digest([f])).write_text(json.dumps({"extraction": ex.model_dump(mode="json")}))
    assert r.cached(f) == ex and r.read(f) == ex  # read() hits the same cache entry, no API call


def test_reading_stops_at_the_spending_cap(tmp_path):
    import pytest

    from receipts.reader import BudgetReached, Reader, cost_usd

    assert round(cost_usd("claude-opus-5-5", 10_000, 1_000), 3) == 0.06
    r = Reader(tmp_path, client=object(), day_cap=0.05, month_cap=10)
    r._record(0.05)
    f = tmp_path / "x.txt"
    f.write_text("ticket")
    with pytest.raises(BudgetReached):
        r.read(f)  # no API call: the fake client would fail if it were used
