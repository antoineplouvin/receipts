"""Acceptance test (SPEC §12): run the app on a month already checked by hand and
compare, document by document, with the manual recap.

    python -m receipts.acceptance --data ~/receipts/data/acceptance-2026-10 --period 2026-10

The data folder holds `Octobre_2026_recap.xlsx` (sheet "Achats vérifiés") and the
documents under `docs/october/`. Claude never sees file or folder names (they contain
the answers): only the file contents.

Nothing is sent to Pennylane.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from .models import Decision, Flag, Folder, Status
from .pipeline import Incoming, Outcome, decide_all, read_all
from .reader import Reader
from .rules import load_settings

FOLDERS = {
    "Facture avec TVA": Folder.with_vat,
    "Facture sans TVA": Folder.without_vat,
    "Carburant": Folder.fuel,
    "Autres mois - rattrapage": Folder.other_month,
    "Doublons et non-justificatifs": Folder.duplicate_or_non_receipt,
}
STATUSES = {
    "OK": Status.ok,
    "Corrigé": Status.ok,  # Pennylane was wrong; once corrected the document itself is fine
    "À noter": Status.note,
    "À vérifier": Status.to_check,
    "Autre mois": Status.other_month,
    "Doublon": Status.duplicate,
    "Non-justificatif": Status.non_receipt,
}
PENNYLANE_ERROR_STATUSES = {"Corrigé", "À vérifier", "Autre mois", "Doublon", "Non-justificatif"}


@dataclass
class Truth:
    n: int
    folder: Folder
    status_label: str
    real_date: Optional[str]
    supplier: str
    reference: str
    ttc: Optional[float]
    vat_recoverable: float
    remark: str
    vat_note: str
    pl_date: Optional[str]
    pl_supplier: Optional[str]
    pl_ttc: Optional[float]
    pl_vat: Optional[float]
    file: str

    @property
    def doc_id(self) -> str:
        return f"n{self.n}"

    @property
    def duplicate_of(self) -> Optional[str]:
        m = re.search(r"pièce n°\s*(\d+)", self.remark or "")
        return f"n{m.group(1)}" if m else None


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def load_truth(xlsx: Path) -> list[Truth]:
    import openpyxl

    wb = openpyxl.load_workbook(xlsx, data_only=True, read_only=True)
    rows = list(wb["Achats vérifiés"].iter_rows(min_row=2, values_only=True))
    out = []
    for r in rows:
        if r[0] is None:
            continue
        out.append(
            Truth(
                n=int(r[0]), folder=FOLDERS[r[1]], status_label=r[7] or "", real_date=_d(r[2]), supplier=r[3] or "",
                reference=str(r[4] or ""), ttc=_f(r[5]), vat_recoverable=_f(r[6]) or 0.0, remark=r[8] or "",
                vat_note=r[9] or "", pl_date=_d(r[10]), pl_supplier=r[11], pl_ttc=_f(r[12]), pl_vat=_f(r[13]),
                file=nfc(r[15] or ""),
            )
        )
    return out


def _d(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date().isoformat()
    return str(v)[:10]


def _f(v) -> Optional[float]:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def find_file(docs_root: Path, rel: str) -> Optional[Path]:
    """The recap's 'Fichier' path, under docs_root/<month folder>/ (names NFC-normalised)."""
    for p in docs_root.rglob("*"):
        if p.is_file() and nfc(str(p)).endswith("/" + rel):
            return p
    return None


# --------------------------------------------------------------------------- scoring


@dataclass
class RowResult:
    truth: Truth
    outcome: Outcome
    checks: dict  # name -> True / False / None (not applicable)
    pennylane_error_detected: Optional[bool]
    notes: str = ""

    @property
    def passed(self) -> bool:
        return all(v is not False for v in self.checks.values())


def score_row(t: Truth, o: Outcome) -> RowResult:
    d: Optional[Decision] = o.decision
    checks: dict = {}
    if d is None:
        checks = {"read": False}
        return RowResult(t, o, checks, False if t.status_label in PENNYLANE_ERROR_STATUSES else None)

    checks["folder"] = d.folder == t.folder
    expected = STATUSES.get(t.status_label)
    if t.status_label == "Corrigé" and t.folder == Folder.other_month:
        expected = Status.other_month  # corrected by hand, then filed in its real month
    checks["status"] = d.status == expected
    checks["date"] = d.real_date == t.real_date if t.folder != Folder.duplicate_or_non_receipt else None
    if t.folder == Folder.duplicate_or_non_receipt:
        checks["amount"] = None  # recap often sets 0 for non-receipts
        checks["vat_recoverable"] = None
    elif d.currency and d.currency != "EUR":
        checks["amount"] = None  # EUR amount comes from the bank line (not part of reading)
        checks["vat_recoverable"] = None
    else:
        checks["amount"] = d.total_incl_vat is not None and t.ttc is not None and abs(d.total_incl_vat - t.ttc) <= 0.011
        checks["vat_recoverable"] = abs(d.vat_recoverable - t.vat_recoverable) <= 0.021
    if t.status_label == "Doublon" and t.duplicate_of:
        # Either the same pair, kept the other way round, is also correct.
        checks["duplicate_pair"] = d.duplicate_of == t.duplicate_of
    # Fines must never be booked as an expense.
    if "amende" in (t.remark or "").lower():
        checks["fine_flag"] = Flag.fine in d.flags

    pl_detected = None
    if t.status_label in PENNYLANE_ERROR_STATUSES:
        differs = (
            d.status != Status.ok
            or (t.pl_date and d.real_date and t.pl_date[:7] != d.real_date[:7])
            or (t.pl_vat is not None and abs((t.pl_vat or 0) - d.vat_recoverable) > 0.021 and d.currency == "EUR")
            or (not t.pl_supplier and d.supplier)
        )
        pl_detected = bool(differs)
    return RowResult(t, o, checks, pl_detected)


def fix_swapped_pairs(results: list[RowResult]) -> None:
    """A duplicate pair found the other way round (kept B, dropped A) is still a correct detection."""
    by_id = {r.truth.doc_id: r for r in results}
    for r in results:
        if r.checks.get("duplicate_pair") is False and r.truth.duplicate_of in by_id:
            other = by_id[r.truth.duplicate_of]
            if other.outcome.decision and other.outcome.decision.duplicate_of == r.truth.doc_id:
                # Same pair, the app kept the other copy: same accounting effect.
                for row in (r, other):
                    for k in ("folder", "status", "date", "amount", "vat_recoverable"):
                        if row.checks.get(k) is False:
                            row.checks[k] = None
                r.checks["duplicate_pair"] = True
                r.notes = "pair kept the other way round"


# --------------------------------------------------------------------------- report


def write_report(results: list[RowResult], out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    n = len(results)
    passed = sum(r.passed for r in results)
    lines = [f"# Acceptance test — {n} documents", ""]
    lines.append(f"**Passed: {passed}/{n}**")
    for name in ("read", "folder", "status", "date", "amount", "vat_recoverable", "duplicate_pair", "fine_flag"):
        vals = [r.checks.get(name) for r in results if r.checks.get(name) is not None]
        if vals:
            lines.append(f"- {name}: {sum(vals)}/{len(vals)}")
    pl = [r.pennylane_error_detected for r in results if r.pennylane_error_detected is not None]
    lines.append(f"- Pennylane errors detected: {sum(pl)}/{len(pl)}")
    lines += ["", "## Differences", "", "| N° | expected | app | failed checks | notes |", "|---|---|---|---|---|"]
    for r in sorted(results, key=lambda r: r.truth.n):
        if r.passed and r.pennylane_error_detected is not False:
            continue
        d = r.outcome.decision
        failed = [k for k, v in r.checks.items() if v is False]
        if r.pennylane_error_detected is False:
            failed.append("pennylane_error_missed")
        exp = f"{r.truth.folder.value} / {r.truth.status_label} / {r.truth.real_date} / {r.truth.ttc} / TVA {r.truth.vat_recoverable}"
        app = (
            f"{d.folder.value} / {d.status.value} / {d.real_date} / {d.total_incl_vat} {d.currency} / TVA {d.vat_recoverable}"
            + (f" / dup of {d.duplicate_of}" if d.duplicate_of else "")
            if d else f"NOT READ: {r.outcome.error}"
        )
        notes = (r.notes + " " + "; ".join(d.notes))[:200] if d else ""
        lines.append(f"| {r.truth.n} {r.truth.supplier} | {exp} | {app} | {', '.join(failed)} | {notes} |")
    md = out_dir / "report.md"
    md.write_text("\n".join(lines) + "\n")

    rows = []
    for r in sorted(results, key=lambda r: r.truth.n):
        d = r.outcome.decision
        rows.append(
            {
                "n": r.truth.n,
                "passed": r.passed,
                "checks": r.checks,
                "pennylane_error_detected": r.pennylane_error_detected,
                "decision": d.model_dump(mode="json") if d else None,
                "error": r.outcome.error,
            }
        )
    (out_dir / "results.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1))
    return md


def reader_month(cache: Path) -> float:
    return Reader(cache, day_cap=0, month_cap=0).spent()[1]


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=Path, default=Path.home() / "receipts/data/acceptance-2026-10")
    ap.add_argument("--recap", default="Octobre_2026_recap.xlsx")
    ap.add_argument("--period", default="2026-10")
    ap.add_argument("--only", help="comma-separated recap numbers, e.g. 3,7,104")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--settings", type=Path, default=Path.home() / "receipts/data/settings.json")
    ap.add_argument("--pack", type=Path, help="also build the monthly pack into this folder")
    ap.add_argument("--cached-only", action="store_true", help="use cached readings only, no API calls")
    ap.add_argument("--spend", type=float, default=0.0,
                    help="USD this run may spend on new readings (default 0: cached readings only). Ask Antoine first.")
    args = ap.parse_args(argv)

    truth = load_truth(args.data / args.recap)
    if args.only:
        wanted = {int(x) for x in args.only.split(",")}
        truth = [t for t in truth if t.n in wanted]
    docs_root = args.data / "docs"
    incoming, missing = [], []
    for t in truth:
        p = find_file(docs_root, t.file)
        if p is None:
            missing.append(t.n)
            continue
        # The date the document reached Pennylane stands in for "date received".
        incoming.append(Incoming(doc_id=t.doc_id, path=p, received_date=t.pl_date))
    if missing:
        print(f"files not found for recap rows: {missing}", file=sys.stderr)
    # Arrival order: by date received, then recap number.
    incoming.sort(key=lambda i: (i.received_date or "", int(i.doc_id[1:])))

    reader = Reader(args.data / "cache", day_cap=args.spend, month_cap=args.spend + reader_month(args.data / "cache"))
    if args.cached_only or args.spend <= 0:
        extractions = {}
        for inc in incoming:
            ex = reader.cached(inc.path)
            extractions[inc.doc_id] = ex if ex else None
    else:
        extractions = read_all(reader, incoming, workers=args.workers)

    settings = load_settings(args.settings)
    outcomes = {o.doc_id: o for o in decide_all(incoming, extractions, args.period, settings)}
    results = [score_row(t, outcomes[t.doc_id]) for t in truth if t.doc_id in outcomes]
    fix_swapped_pairs(results)
    out = write_report(results, args.data / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S"))
    print(out.read_text().split("## Differences")[0])
    if args.pack:
        from .pack import PackItem, build_pack

        by_id = {i.doc_id: i for i in incoming}
        items = [PackItem(o.doc_id, by_id[o.doc_id].path, o.decision, o.extraction, by_id[o.doc_id].received_date)
                 for o in outcomes.values() if o.decision]
        print(f"pack: {build_pack(items, args.period, args.pack, overwrite=True)}")
    print(f"full report: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
