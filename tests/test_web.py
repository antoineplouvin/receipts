"""Web app: capture links, upload, staff access, review actions (made-up data only)."""

import json
import os
from datetime import date

import pytest
from fastapi.testclient import TestClient

from receipts.models import DocType, Extraction, Folder, Item, ItemKind, VatLine
from receipts.store import State
from receipts.web.app import Ctx, create_app
from receipts.web.links import check_token, make_token

SECRET = "test-secret"


def test_links():
    t = make_token(SECRET, "Jane Crew", "2027-03-10")
    assert check_token(SECRET, t, date(2027, 3, 10)).name == "Jane Crew"
    assert check_token(SECRET, t, date(2027, 3, 11)) is None  # expired
    assert check_token("other", t, date(2027, 3, 1)) is None  # other secret
    payload, sig = t.split(".")
    assert check_token(SECRET, payload + "." + sig[:-1] + ("A" if sig[-1] != "A" else "B"), date(2027, 3, 1)) is None
    assert check_token(SECRET, "garbage", date(2027, 3, 1)) is None


class FakeReader:
    def read(self, path, extra_pages=None):
        return Extraction(doc_type=DocType.receipt, is_expense_evidence=True, supplier_name="Station", supplier_country="FR",
                          issue_date=date.today().isoformat(), currency="EUR", total_incl_vat=60.0, total_excl_vat=50.0,
                          vat_total=10.0, vat_country="FR", summary_fr="Plein",
                          vat_lines=[VatLine(rate_percent=20, base_excl_vat=50.0, vat_amount=10.0)],
                          items=[Item(description="Gazole", amount_incl_vat=60.0, kind=ItemKind.fuel)])


@pytest.fixture
def client(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "vehicles": [{"name": "Utility", "plate": "AA111AA", "kind": "utility", "fuel_vat_share": 1.0},
                     {"name": "Tourism", "plate": "BB222BB", "kind": "tourism", "fuel_vat_share": 0.8}],
        "people": [{"name": "Jane Crew", "role": "crew", "usual_vehicle_plate": "BB222BB"}]}))
    monkeypatch.setenv("STAFF_EMAILS", "boss@example.test")
    monkeypatch.delenv("RECEIPTS_DEV", raising=False)
    monkeypatch.setenv("TRAVELS_TOKEN", "travels-token")
    ctx = Ctx(tmp_path / "data", settings, SECRET, reader=None)
    c = TestClient(create_app(ctx))
    c.ctx = ctx
    return c


STAFF = {"cf-access-authenticated-user-email": "boss@example.test"}


def test_capture_page_and_upload(client):
    t = make_token(SECRET, "Jane Crew", "2099-01-01")
    page = client.get(f"/c/{t}")
    assert page.status_code == 200 and "Jane" in page.text
    assert 'class="choice car on" data-v="BB222BB"' in page.text  # her usual car is preselected
    assert client.get("/c/bad.token").status_code == 404

    files = [("files", ("p1.jpg", os.urandom(1000), "image/jpeg")), ("files", ("p2.jpg", os.urandom(1000), "image/jpeg"))]
    form = {"payment": "own_money", "fuel": "1", "vehicle": "BB222BB", "client_id": "abc"}
    r = client.post(f"/api/capture/{t}", files=files, data=form)
    assert r.json()["ok"]
    again = client.post(f"/api/capture/{t}", files=files, data=form)
    assert again.json().get("duplicate_upload")  # the offline queue retried: stored once
    (doc,) = client.ctx.store.list()
    assert (doc.captured_by, doc.payment_choice, doc.vehicle_plate, len(doc.extra_pages)) == ("Jane Crew", "own_money", "BB222BB", 1)
    assert client.post(f"/api/capture/{t}", files=files, data={**form, "payment": "x", "client_id": "z"}).status_code == 400


def test_staff_pages_need_access_identity(client):
    assert client.get("/").status_code == 403
    assert client.get("/", headers={"cf-access-authenticated-user-email": "someone@else.test"}).status_code == 403
    assert client.get("/", headers=STAFF).status_code == 200


def test_review_with_car_change_and_validate(client):
    ctx = client.ctx
    t = make_token(SECRET, "Jane Crew", "2099-01-01")
    client.post(f"/api/capture/{t}", files=[("files", ("p.jpg", os.urandom(100), "image/jpeg"))],
                data={"payment": "company_card", "client_id": "q1"})
    ctx.reader = FakeReader()
    app = ctx.app()
    app.read_pending()
    app.decide_recent()
    (doc,) = ctx.store.list()
    # Jane usually takes the tourism car: 80 % of the fuel VAT.
    assert doc.decision.folder == Folder.fuel and doc.decision.vat_recoverable == 8.0
    assert client.get(f"/doc/{doc.id}", headers=STAFF).status_code == 200
    assert client.get(f"/file/{doc.id}/0", headers=STAFF).status_code == 200
    r = client.post(f"/doc/{doc.id}", headers=STAFF, data={"action": "validate", "folder": Folder.fuel.value,
                                                            "vehicle": "AA111AA", "vat_recoverable": "8.0"},
                    follow_redirects=False)
    assert r.status_code == 303
    doc = ctx.store.get(doc.id)
    assert doc.state == State.validated and doc.vehicle_plate == "AA111AA" and doc.decision.vat_recoverable == 10.0


def test_travels_creates_links(client):
    assert client.post("/api/links", json={"name": "A B", "until": "2027-03-10"}).status_code == 401
    r = client.post("/api/links", json={"name": "A B", "until": "2099-03-10"}, headers={"authorization": "Bearer travels-token"})
    token = r.json()["url"].rsplit("/c/", 1)[1]
    assert check_token(SECRET, token).name == "A B"
