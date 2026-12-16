from receipts.salescheck import check_invoice, check_sales


def cust(country, vat="", kind="company"):
    return {"id": 1, "name": "Client", "customer_type": kind, "vat_number": vat,
            "billing_address": {"country_alpha2": country}}


def inv(tax=0.0, mention="", **kw):
    return {"id": 9, "invoice_number": "F-1", "date": "2027-01-10", "tax": str(tax), "amount": "100",
            "special_mention": mention, "customer": {"id": 1}, **kw}


def test_eu_business_correct_invoice_is_quiet():
    assert check_invoice(inv(mention="TVA non applicable, Autoliquidation"), cust("BE", "BE0123")) == []


def test_eu_business_missing_vat_number_and_mention():
    out = check_invoice(inv(), cust("ES"))
    assert any("n° de TVA" in x for x in out) and any("Autoliquidation" in x for x in out)


def test_french_vat_to_foreign_business_is_flagged():
    assert "TVA française facturée" in check_invoice(inv(tax=20.0), cust("DK", "DK1"))[0]


def test_non_eu_business_needs_259_mention():
    assert check_invoice(inv(mention="TVA non applicable – art. 259-1 du CGI"), cust("CH")) == []
    assert "259-1" in check_invoice(inv(), cust("CH"))[0]


def test_private_eu_customer_without_vat_is_flagged():
    assert "particulier" in check_invoice(inv(), cust("DE", kind="individual"))[0]


def test_french_customer_and_credit_notes():
    assert check_invoice(inv(tax=20.0), cust("FR", "FR1")) == []
    assert check_invoice(inv(credited_invoice={"id": 3}), cust("ES")) == []


def test_period_filter():
    assert check_sales([inv()], [cust("ES")], "2027-02") == []
    assert check_sales([inv()], [cust("ES")], "2027-01")
