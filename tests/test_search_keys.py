"""Search keys, filename parsing, and the catalog rows that are not PDFs."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import search_keys as sk

REPO = Path(__file__).resolve().parent.parent
VECTORS = json.loads((REPO / "tests" / "fixtures" / "fold_vectors.json").read_text(encoding="utf-8"))


# ---- the same folding rules in Python and in the browser --------------------

def test_python_folding_matches_the_vectors():
    for raw, want in VECTORS["fold"]:
        assert sk.fold_text(raw) == want, raw
    for raw, want in VECTORS["loose"]:
        assert sk.loose_latin(sk.fold_text(raw)) == want, raw


def test_javascript_folding_matches_the_vectors():
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    js = (REPO / "web" / "app.js").read_text(encoding="utf-8")
    src = "\n".join(
        re.search(pat, js, re.S | re.M).group(0)
        for pat in (r"^const LOOSE_RULES = \[.*?^\];\n",
                    r"^function foldText\(.*?^}\n",
                    r"^function looseLatin\(.*?^}\n"))
    script = src + """
const v = JSON.parse(process.argv[1]);
console.log(JSON.stringify({
  fold: v.fold.map(x => foldText(x[0])),
  loose: v.loose.map(x => looseLatin(foldText(x[0])))}));"""
    out = subprocess.run([node, "-e", script, json.dumps(VECTORS)],
                         capture_output=True, text=True, check=True)
    got = json.loads(out.stdout)
    assert got["fold"] == [w for _, w in VECTORS["fold"]]
    assert got["loose"] == [w for _, w in VECTORS["loose"]]


# ---- keys -------------------------------------------------------------------

LIB = "호불연도서관[HCBS_LIBRARY]"


def test_path_key_leaves_out_library_and_top_folder():
    rel = f"{LIB}/九大 Śiva ONLINE/PDF/仏教/日本仏教/真言宗全書/第21巻.pdf"
    key = sk.path_key(rel, "九大 Śiva ONLINE")
    assert key == "pdf 仏教 日本仏教 真言宗全書"
    assert "siva" not in key          # or `siva` would match the whole folder


def test_extra_key_adds_readings_and_loose_spellings():
    pytest.importorskip("hanja")
    rel = f"{LIB}/_東京大学DB/029naaTyazaastra_Unni/naaTyazaastra_Unni_v3.pdf"
    extra = sk.extra_key("naaTyazaastra_Unni_v3", rel, "_東京大学DB").split()
    assert "natyasastra" in extra

    rel = f"{LIB}/九大 Śiva ONLINE/PDF/仏教/中観派/龍樹論集.pdf"
    extra = sk.extra_key("龍樹論集", rel, "九大 Śiva ONLINE").split()
    assert "용수론집" in extra        # as a Korean reader would type it (龍 → 용 word-initially)
    assert "룡수론집" in extra        # per-character reading, matched for hanja queries
    assert "중관파" in extra          # shinjitai 観 reads the same as 觀
    assert "불교" in extra


def test_shinjitai_and_traditional_share_a_reading():
    pytest.importorskip("hanja")
    assert sk.reading_raw("仏教") == sk.reading_raw("佛教") == "불교"
    assert sk.reading_raw("経") == sk.reading_raw("經")


# ---- filename parsing -------------------------------------------------------

@pytest.mark.parametrize("name, author, year, title", [
    ("Nomura_野村隆_2003@竜光院の瑜祇塔.pdf", "Nomura (野村隆)", 2003, "竜光院の瑜祇塔"),
    ("Saito, Akira_2006@Is Nagarjuna a Madhyamika？.pdf", "Saito, Akira", 2006,
     "Is Nagarjuna a Madhyamika？"),
    ("Yano_Mi_1976_1764.pdf", "Yano, Mi", 1976, ""),
    ("Sanderson_A_1992_598.PDF", "Sanderson, A", 1992, ""),
    ("Harada_原田和宗_1997b.pdf", "Harada (原田和宗)", 1997, ""),
    ("함형석 2013a 성언량의 비량귀속 담론.pdf", "함형석", 2013, "성언량의 비량귀속 담론"),
    # A bare word before the year may be a title, not a surname.
    ("Sivastotravali_1964.pdf", "", 1964, ""),
    ("Mimaki_1982b.pdf", "", 1982, ""),
    # Not a known pattern: left alone.
    ("중관과유식-나가오가진-소운ocr.pdf", "", None, ""),
    ("第21巻.pdf", "", None, ""),
    ("20200919_workshop.pdf", "", None, ""),
])
def test_parse_filename(name, author, year, title):
    assert sk.parse_filename(name) == {"author": author, "year": year, "title": title}


def test_kind_and_extension():
    assert sk.kind_of("a.PDF") == "pdf"
    assert sk.kind_of("a.hwp") == "hwp"
    assert sk.kind_of("a.docx") == "doc"
    assert sk.strip_ext("Vol.2 notes.txt") == "Vol.2 notes"
    assert sk.strip_ext("Mahabhasya v1.2") == "Mahabhasya v1.2"   # not an extension


# ---- indexer: other document types and image folders -------------------------

def _with_extensions(drive, exts):
    drive.write_config(library_root="Lib")
    cfg = yaml.safe_load(drive.cfg_path.read_text(encoding="utf-8"))
    cfg["file_extensions"] = exts
    drive.cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")


def test_non_pdf_documents_are_catalogued_by_name(drive):
    drive.add("Lib/A/paper.pdf")
    drive.add("Lib/A/notes.hwp")
    drive.add("Lib/A/readme.txt")
    drive.add("Lib/A/photo.jpg")                     # not a document type
    _with_extensions(drive, [".pdf", ".hwp", ".txt"])
    assert drive.index("--no-body") == 0
    kinds = {r["filename"]: r["kind"] for r in drive.rows().values()}
    assert kinds == {"paper.pdf": "pdf", "notes.hwp": "hwp", "readme.txt": "txt"}


def test_image_folder_becomes_one_document(drive):
    for i in range(sk.IMAGE_FOLDER_MIN):
        drive.add(f"Lib/写本/H Lhasa PK/014 ('bum ka)/{i:03d}.tif")
    for i in range(3):                                # too few: not a document
        drive.add(f"Lib/写本/covers/{i}.jpg")
    for i in range(sk.IMAGE_FOLDER_MIN):              # images beside a PDF: figures
        drive.add(f"Lib/B/book/{i:03d}.png")
    drive.add("Lib/B/book/book.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0

    rows = [r for r in drive.rows().values() if not r["is_deleted"]]
    folders = [r for r in rows if r["kind"] == "image-folder"]
    assert [r["filename"] for r in folders] == ["014 ('bum ka)"]
    assert folders[0]["item_count"] == sk.IMAGE_FOLDER_MIN
    assert "lhasa" in folders[0]["search_path"]
    assert sorted(r["filename"] for r in rows if r["kind"] == "pdf") == ["book.pdf"]

    # A second run changes nothing and does not soft-delete the folder row.
    assert drive.index("--no-body") == 0
    assert [r["is_deleted"] for r in drive.rows().values() if r["kind"] == "image-folder"] == [0]


def test_removed_image_folder_is_soft_deleted(drive):
    for i in range(sk.IMAGE_FOLDER_MIN):
        drive.add(f"Lib/A/scan/{i:03d}.tif")
    for i in range(30):
        drive.add(f"Lib/A/p{i}.pdf")                  # enough rows to stay under the mass-delete guard
    _with_extensions(drive, [".pdf"])
    assert drive.index() == 0
    shutil.rmtree(drive.root / "Lib/A/scan")
    assert drive.index() == 0
    gone = [r for r in drive.rows().values() if r["kind"] == "image-folder"]
    assert [r["is_deleted"] for r in gone] == [1]


def test_search_columns_are_filled_for_every_active_row(drive):
    drive.add("Lib/中観派/Nomura_野村隆_2003@竜光院の瑜祇塔.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0
    (row,) = drive.rows().values()
    assert row["name_author"] == "Nomura (野村隆)"
    assert row["name_year"] == 2003
    assert row["name_title"] == "竜光院の瑜祇塔"
    # The top folder is the folder filter's job, not the search key's.
    assert row["search_path"] == ""


def test_audit_tool_runs_on_a_catalog(drive, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "findability_audit", REPO / "tools" / "findability_audit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    drive.add("Lib/真言宗全書/第21巻.pdf")
    drive.add("Lib/A/Nagarjuna and Madhyamaka.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0
    assert mod.main(["--db", str(drive.db)]) == 0
    assert "활성 문서 2건" in capsys.readouterr().out
