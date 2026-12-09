# receipts

CyclingPro.net receipts app: captures, reads, checks and classifies every supplier
document, then sends it to Pennylane with correct data. Spec: `docs/receipts/SPEC.md`
in cpn-dev.

## What exists so far
- `receipts/reader.py`: reads one document (PDF, photo, email text) with Claude into
  an `Extraction` (facts only). Cached by file hash, so reruns are free.
- `receipts/rules.py`: deterministic accounting rules → `Decision` (pack folder,
  status, recoverable VAT, flags, notes). Settings that are accounting choices are in
  `Settings` (e.g. share of French diesel VAT recoverable).
- `receipts/dedupe.py`: duplicates across documents; numbered labels billed twice.
- `receipts/pipeline.py`: read all → duplicates → decide.
- `receipts/acceptance.py`: the SPEC §12 test on October 2026.

## Running
```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest                       # rules, no API
set -a; . ~/.config/receipts/env; set +a   # ANTHROPIC_API_KEY (never print or commit it)
.venv/bin/python -m receipts.acceptance          # reads the October set, writes a report
.venv/bin/python -m receipts.acceptance --cached-only   # re-score after a rule change, no API cost
```
Test data lives outside git in `~/receipts/data/` (real money data: never commit it,
never put real amounts in fixtures).
