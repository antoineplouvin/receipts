"""Pennylane payloads and the company guard, against a fake server (no network, made-up amounts)."""

import json

import httpx
import pytest

from receipts.models import Decision, DocType, Extraction, Flag, Folder, Item, ItemKind, Status, VatLine
from receipts.pennylane import REAL_COMPANY_ID, SANDBOX_COMPANY_ID, Client, WrongCompany, plan_import


def ex(**kw) -> Extraction:
    base = dict(doc_type=DocType.invoice, is_expense_evidence=True, supplier_name="Supplier", supplier_country="FR",
                issue_date="2026-10-10", currency="EUR", total_incl_vat=120.0, vat_total=20.0, summary_fr="test",
                document_number="F-1", vat_lines=[VatLine(rate_percent=20, base_excl_vat=100.0, vat_amount=20.0)],
                items=[Item(description="x", amount_incl_vat=120.0, kind=ItemKind.service)])
    base.update(kw)
    return Extraction(**base)


def dec(**kw) -> Decision:
    base = dict(folder=Folder.with_vat, status=Status.ok, real_date="2026-10-10", supplier="Supplier", reference="F-1",
                total_incl_vat=120.0, currency="EUR", vat_charged=20.0, vat_recoverable=20.0)
    base.update(kw)
    return Decision(**base)


def lines(plan):
    return [(l["currency_amount"], l["currency_tax"], l["vat_rate"]) for l in plan.payload["invoice_lines"]]


def test_french_invoice():
    p = plan_import("d1", ex(), dec())
    assert lines(p) == [("120.00", "20.00", "FR_200")]
    assert p.payload["currency_amount_before_tax"] == "100.00" and p.payload["external_reference"] == "receipts-d1"
    assert not p.payload["import_as_incomplete"]


def test_fuel_tourism_car_keeps_full_amount_but_only_recoverable_tax():
    p = plan_import("d1", ex(items=[Item(description="Gazole", amount_incl_vat=120.0, kind=ItemKind.fuel)]),
                    dec(folder=Folder.fuel, vat_recoverable=16.0))
    assert lines(p) == [("120.00", "16.00", "FR_200")] and p.line_kinds == [ItemKind.fuel]
    assert p.payload["currency_tax"] == "16.00" and p.payload["currency_amount_before_tax"] == "104.00"


def test_two_rates_plus_part_without_vat():
    e = ex(total_incl_vat=40.0, vat_total=3.0, vat_lines=[VatLine(rate_percent=10, base_excl_vat=10.0, vat_amount=1.0),
                                                         VatLine(rate_percent=20, base_excl_vat=10.0, vat_amount=2.0)])
    p = plan_import("d1", e, dec(total_incl_vat=40.0, vat_recoverable=3.0))
    assert lines(p) == [("11.00", "1.00", "FR_100"), ("12.00", "2.00", "FR_200"), ("17.00", "0.00", "exempt")]
    assert sum(float(l[0]) for l in lines(p)) == 40.0


def test_foreign_vat_goes_without_tax():
    p = plan_import("d1", ex(supplier_country="IT", vat_country="IT",
                             vat_lines=[VatLine(rate_percent=10, base_excl_vat=100.0, vat_amount=10.0)],
                             total_incl_vat=110.0, vat_total=10.0),
                    dec(folder=Folder.without_vat, total_incl_vat=110.0, vat_recoverable=0.0, flags=[Flag.foreign_vat]))
    assert lines(p) == [("110.00", "0.00", "exempt")]


def test_never_sent():
    assert plan_import("d1", ex(), dec(folder=Folder.duplicate_or_non_receipt, status=Status.duplicate)) is None
    assert plan_import("d1", ex(), dec(total_incl_vat=None)) is None  # USD until the bank gives the EUR amount


def test_reverse_charge_and_review_import_as_incomplete():
    p = plan_import("d1", ex(), dec(status=Status.to_check, vat_recoverable=0.0, flags=[Flag.reverse_charge]))
    assert p.payload["import_as_incomplete"] and len(p.incomplete_reasons) == 2


# ------------------------------------------------------------------ client against a fake server


def fake(company_id, calls):
    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.url.path.endswith("/me"):
            return httpx.Response(200, json={"company": {"id": company_id, "name": "X"}, "scopes": []})
        if req.url.path.endswith("/suppliers") and req.method == "GET":
            return httpx.Response(200, json={"items": [], "has_more": False, "next_cursor": None})
        if req.url.path.endswith("/suppliers"):
            return httpx.Response(201, json={"id": 7, "name": json.loads(req.content)["name"]})
        return httpx.Response(404, json={"status": 404, "error": "nope"})

    return httpx.MockTransport(handler)


def test_real_company_refused_before_any_call():
    with pytest.raises(WrongCompany):
        Client("t", REAL_COMPANY_ID)


def test_token_of_another_company_blocks_writes():
    calls = []
    c = Client("t", SANDBOX_COMPANY_ID, transport=fake(REAL_COMPANY_ID, calls))
    with pytest.raises(WrongCompany):
        c.supplier_id("New supplier", None)
    assert ("POST", "/api/external/v2/suppliers") not in calls


def test_supplier_created_in_sandbox():
    calls = []
    c = Client("t", SANDBOX_COMPANY_ID, transport=fake(SANDBOX_COMPANY_ID, calls))
    assert c.supplier_id("New supplier", None) == 7
    assert c.supplier_id("NEW SUPPLIER SARL", None) == 7  # found in the cache, not created twice
    assert calls.count(("POST", "/api/external/v2/suppliers")) == 1


def test_real_company_read_only_never_writes():
    calls = []
    c = Client("t", REAL_COMPANY_ID, transport=fake(REAL_COMPANY_ID, calls), read_only=True)
    with pytest.raises(WrongCompany):
        c.supplier_id("New supplier", None)
    assert not [x for x in calls if x[0] != "GET"]


# ------------------------------------------------------------------ go-live (Antoine, 13 Dec 2026)


def test_real_sending_opens_on_new_year_paris_time():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from receipts.pennylane import real_sending_open

    paris = ZoneInfo("Europe/Paris")
    assert not real_sending_open(datetime(2026, 12, 31, 23, 59, tzinfo=paris))
    assert real_sending_open(datetime(2027, 1, 1, 0, 0, tzinfo=paris))
    with pytest.raises(WrongCompany):
        Client.real_from_env(now=datetime(2026, 12, 31, 23, 59, tzinfo=paris))


def test_documents_received_before_go_live_are_never_sent(tmp_path):
    from receipts.rules import Settings
    from receipts.service import App
    from receipts.store import State, Store

    store = Store(tmp_path)
    sent = []

    class FakeClient:
        company_id = REAL_COMPANY_ID

        def import_invoice(self, plan, path, accounts):
            sent.append(plan.payload["external_reference"])
            return {"invoice": {"id": 1}}

    for day in ("2026-12-31", "2027-01-01"):
        f = tmp_path / f"{day}.pdf"
        f.write_bytes(day.encode())
        doc = store.add(f, "email", day)
        doc.extraction, doc.decision, doc.state = ex(), dec(), State.ready
        store.update(doc, event="test")
    assert App(store, None, Settings()).send_ready(FakeClient(), received_from="2027-01-01") == 1
    assert len(sent) == 1 and store.list(State.ready)[0].received_date == "2026-12-31"
