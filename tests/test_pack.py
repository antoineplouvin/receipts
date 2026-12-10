import openpyxl

from receipts.models import Decision, Folder, Status
from receipts.pack import PackItem, build_pack, file_name


def dec(folder, status=Status.ok, date="2026-10-05", supplier="Shop", total=12.5, vat=2.08):
    return Decision(folder=folder, status=status, real_date=date, supplier=supplier, reference="X1",
                    total_incl_vat=total, currency="EUR", vat_charged=vat, vat_recoverable=vat)


def test_file_names():
    p = __import__("pathlib").Path("a.PDF")
    assert file_name(PackItem("1", p, dec(Folder.with_vat, total=1234.5))) == "2026-10-05_Shop_1234,50EUR.pdf"
    assert file_name(PackItem("1", p, dec(Folder.duplicate_or_non_receipt, Status.duplicate))).endswith("_DOUBLON.pdf")


def test_build_pack(tmp_path):
    src = tmp_path / "in"; src.mkdir()
    items = []
    for i, (folder, date) in enumerate([(Folder.with_vat, "2026-10-05"), (Folder.with_vat, "2026-10-05"),
                                         (Folder.other_month, "2026-03-02"), (Folder.fuel, "2026-10-09")]):
        f = src / f"{i}.pdf"; f.write_bytes(b"%PDF fake")
        items.append(PackItem(str(i), f, dec(folder, date=date)))
    root = build_pack(items, "2026-10", tmp_path / "out")
    assert (root / "6 - Autres mois" / "2026-03" / "2026-03-02_Shop_12,50EUR.pdf").exists()
    assert len(list((root / "1 - Facture avec TVA").iterdir())) == 2  # same name twice → "(2)"
    ws = openpyxl.load_workbook(root / "Octobre_2026_recap.xlsx")["Synthèse"]
    assert [r for r in ws.iter_rows(min_row=4, max_row=4, values_only=True)][0][:2] == ("Facture avec TVA", 2)
    assert "Visionneuse" in (root / "Visionneuse_Octobre_2026.html").name
