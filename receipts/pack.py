"""Monthly pack (SPEC §9), modelled on Antoine's October 2026 pack:

    1 - Facture avec TVA / 2 - Facture sans TVA / 3 - Carburant /
    6 - Autres mois/<YYYY-MM>/ / 7 - Doublons et non-justificatifs /
    <Mois>_<YYYY>_recap.xlsx (Synthèse + Achats) / Visionneuse_<Mois>_<YYYY>.html

File names: `YYYY-MM-DD_Supplier_12,34EUR[_DOUBLON|_NON-JUSTIFICATIF].ext`.
Issued invoices, credit notes and the VAT report (folders 4, 5, 8) come from
Pennylane / the bank and are added by later modules.
"""

from __future__ import annotations

import html
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .models import Decision, Extraction, Flag, Folder, Status

MONTHS_FR = ["Janvier", "Février", "Mars", "Avril", "Mai", "Juin", "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre"]

FOLDER_LABEL = {
    Folder.with_vat: "Facture avec TVA",
    Folder.without_vat: "Facture sans TVA",
    Folder.fuel: "Carburant",
    Folder.other_month: "Autres mois",
    Folder.duplicate_or_non_receipt: "Doublons et non-justificatifs",
}


@dataclass
class PackItem:
    doc_id: str
    path: Path
    decision: Decision
    extraction: Optional[Extraction] = None
    received_date: Optional[str] = None
    payment: str = ""  # "Payée" / "À payer"


def money_fr(x: Optional[float]) -> str:
    if x is None:
        return "?"
    s = f"{x:,.2f}".replace(",", " ").replace(".", ",")
    return s


def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", s).strip()
    return re.sub(r"\s+", " ", s)[:80] or "Inconnu"


def file_name(item: PackItem) -> str:
    d = item.decision
    date = d.real_date or "0000-00-00"
    supplier = safe_name(d.supplier or "Inconnu")
    if d.total_incl_vat is not None:
        amount = money_fr(d.total_incl_vat).replace(" ", "") + "EUR"
    elif item.extraction and item.extraction.total_incl_vat is not None:
        amount = money_fr(item.extraction.total_incl_vat).replace(" ", "") + (item.extraction.currency or "")
    else:
        amount = "0,00EUR"
    suffix = {Status.duplicate: "_DOUBLON", Status.non_receipt: "_NON-JUSTIFICATIF"}.get(d.status, "")
    return f"{date}_{supplier}_{amount}{suffix}{item.path.suffix.lower()}"


def target_dir(root: Path, item: PackItem) -> Path:
    d = item.decision
    if d.folder == Folder.other_month:
        return root / d.folder.value / (d.real_date or "0000-00")[:7]
    return root / d.folder.value


def build_pack(items: list[PackItem], period: str, out_root: Path, overwrite: bool = False) -> Path:
    """Copy each document into its folder, then write the recap and the viewer. Returns the pack folder."""
    year, month = period.split("-")
    label = f"{MONTHS_FR[int(month) - 1]}_{year}"
    root = out_root / f"{period} pack"
    if root.exists():
        if not overwrite:
            raise FileExistsError(root)
        shutil.rmtree(root)
    root.mkdir(parents=True)

    placed: list[tuple[PackItem, str]] = []
    used: set[str] = set()
    for it in sorted(items, key=lambda i: (i.decision.folder.value, i.decision.real_date or "", i.doc_id)):
        folder = target_dir(root, it)
        folder.mkdir(parents=True, exist_ok=True)
        name = file_name(it)
        rel = str((folder / name).relative_to(root))
        n = 2
        while rel in used:  # two documents with the same date/supplier/amount
            stem, ext = Path(name).stem, Path(name).suffix
            rel = str((folder / f"{stem} ({n}){ext}").relative_to(root))
            n += 1
        used.add(rel)
        shutil.copy2(it.path, root / rel)
        placed.append((it, rel))

    write_recap(placed, period, root / f"{label}_recap.xlsx")
    write_viewer(placed, period, root / f"Visionneuse_{label}.html")
    return root


# --------------------------------------------------------------------------- recap


def summary_rows(placed: list[tuple[PackItem, str]]) -> list[tuple[str, int, float, float]]:
    rows = []
    for folder in Folder:
        its = [i for i, _ in placed if i.decision.folder == folder]
        counted = folder not in (Folder.duplicate_or_non_receipt,)
        total = sum((i.decision.total_incl_vat or 0) for i in its) if counted else 0.0
        vat = sum(i.decision.vat_recoverable for i in its) if counted else 0.0
        rows.append((FOLDER_LABEL[folder], len(its), round(total, 2), round(vat, 2)))
    return rows


def attention_points(placed: list[tuple[PackItem, str]]) -> list[str]:
    pts = []
    for it, _ in placed:
        d = it.decision
        if d.status in (Status.to_check, Status.note) or Flag.foreign_currency in d.flags:
            what = "; ".join(n for n in d.notes if not n.startswith("Lecture :")) or ", ".join(f.value for f in d.flags)
            pts.append(f"• {d.real_date or '?'} {d.supplier or '?'} ({money_fr(d.total_incl_vat)} €) — {d.status.value} : {what}")
    return pts


def write_recap(placed: list[tuple[PackItem, str]], period: str, path: Path) -> None:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    year, month = period.split("-")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Synthèse"
    ws.append([f"Pack comptable {MONTHS_FR[int(month) - 1].lower()} {year} — Antoine Plouvin SARL (généré par l'app justificatifs)"])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append([])
    ws.append(["Dossier", "Pièces", "Total TTC", "TVA récupérable"])
    for c in ws[3]:
        c.font = Font(bold=True)
    for r in summary_rows(placed):
        ws.append(list(r))
    fuel_vat = sum(i.decision.vat_recoverable for i, _ in placed if i.decision.folder == Folder.fuel)
    ws.append([])
    ws.append([f"TVA carburant ({money_fr(fuel_vat)} €) : suivie à part pour la régularisation annuelle, hors calcul mensuel."])
    ws.append([])
    ws.append(["Points d'attention"])
    ws.cell(ws.max_row, 1).font = Font(bold=True)
    for p in attention_points(placed):
        ws.append([p])
    ws.column_dimensions["A"].width = 60
    for col in "BCD":
        ws.column_dimensions[col].width = 16

    ws2 = wb.create_sheet("Achats")
    head = ["Dossier", "Date réelle", "Fournisseur", "Référence", "TTC", "Devise", "TVA facturée", "TVA récupérable",
            "Statut", "Paiement", "Signalements", "Remarque", "Fichier"]
    ws2.append(head)
    fill = PatternFill("solid", fgColor="2B2D31")
    for c in ws2[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = fill
    for it, rel in placed:
        d = it.decision
        ws2.append([
            FOLDER_LABEL[d.folder], d.real_date, d.supplier, d.reference, d.total_incl_vat, d.currency, d.vat_charged,
            d.vat_recoverable, d.status.value, it.payment, ", ".join(f.value for f in d.flags),
            "; ".join(n for n in d.notes if not n.startswith("Lecture :")), rel,
        ])
    for col, w in zip("ABCDEFGHIJKLM", (24, 12, 28, 22, 11, 7, 11, 13, 12, 22, 28, 60, 60)):
        ws2.column_dimensions[col].width = w
    for row in ws2.iter_rows(min_row=2):
        row[11].alignment = Alignment(wrap_text=True, vertical="top")
    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = ws2.dimensions
    wb.save(path)


# --------------------------------------------------------------------------- viewer

_VIEWER_CSS = """
:root{--bg:#f4f5f7;--card:#fff;--ink:#1d2129;--mute:#667085;--line:#d9dde3;--acc:#2f6f3e;--hd:#2b2d31;--warn:#b54708}
@media (prefers-color-scheme:dark){:root{--bg:#16181c;--card:#202329;--ink:#e8eaed;--mute:#9aa1ad;--line:#343842;--acc:#7ab800;--warn:#f79009}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.45 -apple-system,Segoe UI,Roboto,sans-serif}
header{background:var(--hd);color:#fff;padding:16px;border-bottom:3px solid #7ab800}header h1{margin:0;font-size:19px}header p{margin:2px 0 0;color:#c9cdd2;font-size:13px}
main{padding:16px;max-width:1200px;margin:0 auto}.bar{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
.bar input{flex:1;min-width:180px;padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit}
.chip{border:1px solid var(--line);background:var(--card);color:var(--ink);padding:5px 11px;border-radius:999px;cursor:pointer;font:inherit;font-size:13px}.chip.on{background:var(--acc);border-color:var(--acc);color:#fff}
.sum{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:8px;margin-bottom:14px}.tile{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px}.tile b{display:block;font-size:18px}.tile span{color:var(--mute);font-size:12.5px}
.list{display:flex;flex-direction:column;gap:6px}.row{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px;display:grid;grid-template-columns:96px 1fr auto;gap:4px 12px;align-items:baseline}
.row a{color:inherit;font-weight:600;text-decoration:none}.row a:hover{text-decoration:underline}.amt{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}
.meta{grid-column:2/4;color:var(--mute);font-size:12.5px}.st{font-size:12px;padding:1px 8px;border-radius:999px;border:1px solid var(--line);margin-left:6px}.st.w{color:var(--warn);border-color:var(--warn)}
@media (max-width:560px){.row{grid-template-columns:1fr auto}.row .d{grid-column:1/3;color:var(--mute);font-size:12.5px}.meta{grid-column:1/3}}
"""

_VIEWER_JS = """
const D=JSON.parse(document.getElementById('data').textContent);let F='all',Q='';
const L=document.getElementById('list'),C=document.getElementById('count');
function fmt(x){return x==null?'?':x.toLocaleString('fr-FR',{minimumFractionDigits:2,maximumFractionDigits:2})}
function draw(){const q=Q.toLowerCase();const r=D.filter(d=>(F==='all'||d.folder===F||(F==='review'&&d.warn))&&(!q||JSON.stringify(d).toLowerCase().includes(q)));
C.textContent=r.length+' pièce(s)';L.innerHTML='';for(const d of r){const e=document.createElement('div');e.className='row';
e.innerHTML=`<div class="d">${d.date||''}</div><div><a href="${encodeURI(d.file)}" target="_blank" rel="noopener"></a><span class="st${d.warn?' w':''}"></span></div><div class="amt">${fmt(d.ttc)} ${d.cur||''}</div><div class="meta"></div>`;
e.querySelector('a').textContent=d.supplier||'?';e.querySelector('.st').textContent=d.status;e.querySelector('.meta').textContent=[d.folder_label,d.vat?('TVA récup. '+fmt(d.vat)+' €'):'',d.notes].filter(Boolean).join(' · ');L.appendChild(e)}}
document.querySelectorAll('.chip').forEach(b=>b.onclick=()=>{document.querySelectorAll('.chip').forEach(x=>x.classList.remove('on'));b.classList.add('on');F=b.dataset.f;draw()});
document.getElementById('q').oninput=e=>{Q=e.target.value;draw()};draw();
"""


def write_viewer(placed: list[tuple[PackItem, str]], period: str, path: Path) -> None:
    year, month = period.split("-")
    title = f"{MONTHS_FR[int(month) - 1]} {year} — Visionneuse"
    data = []
    for it, rel in placed:
        d = it.decision
        data.append({
            "date": d.real_date, "supplier": d.supplier, "ttc": d.total_incl_vat, "cur": d.currency, "vat": d.vat_recoverable,
            "folder": d.folder.name, "folder_label": FOLDER_LABEL[d.folder], "status": d.status.value,
            "warn": d.status in (Status.to_check, Status.note),
            "notes": "; ".join(n for n in d.notes if not n.startswith("Lecture :")), "file": rel,
        })
    tiles = "".join(
        f'<div class="tile"><b>{n}</b><span>{html.escape(lbl)} · {money_fr(t)} € · TVA {money_fr(v)} €</span></div>'
        for lbl, n, t, v in summary_rows(placed)
    )
    chips = '<button class="chip on" data-f="all">Tout</button><button class="chip" data-f="review">À vérifier / à noter</button>' + "".join(
        f'<button class="chip" data-f="{f.name}">{html.escape(FOLDER_LABEL[f])}</button>' for f in Folder
    )
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    page = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>{_VIEWER_CSS}</style></head><body>
<header><h1>{html.escape(title)}</h1><p>Antoine Plouvin SARL · CyclingPro.net · pack généré par l'app justificatifs</p></header>
<main><div class="sum">{tiles}</div><div class="bar"><input id="q" placeholder="Rechercher (fournisseur, montant, remarque…)">{chips}</div>
<p id="count" style="color:var(--mute);margin:0 0 8px"></p><div class="list" id="list"></div></main>
<script type="application/json" id="data">{payload}</script><script>{_VIEWER_JS}</script></body></html>"""
    path.write_text(page, encoding="utf-8")
