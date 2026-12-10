# Sending to Pennylane

`receipts/pennylane.py` is the output adapter (API v2). The app's own store is the record; Pennylane is one output.

## Safety
- The client refuses the real company outright until live use is switched on (2027).
- Before any write it checks with `GET /me` that the token opens the company it was configured for.
- Idempotent: each document is imported with `external_reference = receipts-<doc id>`; a second send finds it and stops.

## What is sent
- Folders 1, 2, 3 and 6. Never folder 7 (duplicates, non-receipts), never a document without an EUR amount
  (USD invoices wait for the bank line).
- One invoice line per French VAT rate. A line keeps its full amount incl. VAT; its tax is only the recoverable part
  (e.g. tourism car fuel: 80 %). Foreign VAT, hotels, transport, tolls: one line, tax 0, `exempt`.
- Parts without VAT (tips, tourist tax) become an extra `exempt` line so the totals match.
- Photos and e-mails are converted to PDF before upload (ImageMagick / LibreOffice).
- Anything doubtful or with reverse charge is imported as *incomplete* (`import_as_incomplete`).

## To confirm with the accountant
- Expense account per kind (defaults in `DEFAULT_ACCOUNTS`, override with `ledger_accounts` in settings.json):
  fuel 6062, travel/hotels/tolls/parking 6251, meals 6257, software 6135, services 6226, goods 6064, fees 627.
- `vat_rate` for 20 % intra-EU reverse charge: Pennylane has `intracom_21/55/85/100` but no `intracom_200`.

## Tested
10 Dec 2026, sandbox company 293333: a French PDF invoice, a fuel photo and an Italian hotel photo imported with the
expected lines and accounts; re-sending returned "already there".
