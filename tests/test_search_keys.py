"""Search keys, filename parsing, and the catalog rows that are not PDFs."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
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


# ---- data/authority: aliases and overrides ----------------------------------

def _authority(tmp_path, aliases="", overrides=""):
    d = tmp_path / "authority"
    d.mkdir(exist_ok=True)
    (d / "aliases.tsv").write_text(aliases, encoding="utf-8")
    (d / "overrides.tsv").write_text(overrides, encoding="utf-8")
    return d


def test_alias_file_is_read_line_by_line(tmp_path):
    d = _authority(tmp_path, aliases=(
        "# 설명\n"
        "인물\tNāgārjuna | 龍樹 | 나가르주나 | nagarjuna\n"   # last one folds to the first
        "문헌\tPramāṇavārttika | PV\n"
        "문헌\t혼자\n"                                         # one spelling: nothing to link
        "탭 없는 줄\n"))
    assert sk.load_aliases(d / "aliases.tsv") == [
        ("인물", ["Nāgārjuna", "龍樹", "나가르주나"]),
        ("문헌", ["Pramāṇavārttika", "PV"])]
    assert sk.load_aliases(d / "missing.tsv") == []


def test_alias_forms_for_matching():
    assert sk.is_trigger_only("pv") and sk.is_trigger_only("mmk") and sk.is_trigger_only("基")
    assert not sk.is_trigger_only("akbh") and not sk.is_trigger_only("中論")
    assert sk.alias_search_forms("PV") == []
    assert sk.alias_search_forms("Nāṭyaśāstra") == ["natyasastra"]
    assert sk.alias_search_forms("Śaṅkara") == ["sankara"]
    assert sk.alias_search_forms("Tsong kha pa") == ["tsong kha pa"]
    assert sk.alias_search_forms("龍樹") == ["龍樹", "룡수"]
    # 龍樹 is typed 용수 in Korean; the reading is added unless the line has it.
    assert sk.alias_hidden_forms(["Nāgārjuna", "龍樹"]) == ["용수"]
    assert sk.alias_hidden_forms(["中論", "중론"]) == []


def test_overrides_and_aliases_reach_the_catalog(drive, tmp_path):
    import sqlite3

    import build_index
    drive.add("Lib/DB/Yano_Mi_1976_1764.pdf")
    drive.add("Lib/DB/Other_1990.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0
    conn = sqlite3.connect(drive.db)
    doc_id = conn.execute(
        "SELECT id FROM documents WHERE filename LIKE 'Yano%'").fetchone()[0]
    d = _authority(
        tmp_path,
        aliases="인물\tNāgārjuna | 龍樹 | 竜樹\n",
        overrides=f"id\ttitle\tauthors\tyear\tnote\n"
                  f"{doc_id}\tインド医学概論\t矢野道雄\t\t의학사\n"
                  f"no-such-id\tX\t\t\t\n")
    info = build_index.refresh_derived(conn, d)
    assert info["overrides"] == 1 and info["alias_groups"] == 1
    title, author, year, verified, note, extra = conn.execute(
        "SELECT name_title, name_author, name_year, verified, note, search_extra "
        "FROM documents WHERE id = ?", (doc_id,)).fetchone()
    assert (title, author, year, verified, note) == ("インド医学概論", "矢野道雄", 1976, 1, "의학사")
    assert "의학개론" in extra                      # reading of the verified title
    assert conn.execute(
        "SELECT verified FROM documents WHERE filename LIKE 'Other%'").fetchone()[0] == 0
    assert conn.execute("SELECT form, shown FROM aliases ORDER BY rowid").fetchall() == [
        ("Nāgārjuna", 1), ("龍樹", 1), ("竜樹", 1), ("용수", 0)]
    readings = dict(conn.execute("SELECT ch, reading FROM hanja_readings"))
    assert readings["龍"] == readings["竜"] == "룡"   # alias hanja are readable in the browser
    # Taking the override away restores what the filename says.
    info = build_index.refresh_derived(conn, _authority(tmp_path))
    assert conn.execute(
        "SELECT name_title, verified FROM documents WHERE id = ?", (doc_id,)).fetchone() == ("", 0)
    conn.close()


def test_derived_only_does_not_need_the_drive(drive, monkeypatch, tmp_path, capsys):
    import sqlite3

    import build_index
    drive.add("Lib/A/龍樹論集.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0
    monkeypatch.setattr(build_index, "AUTHORITY_DIR",
                        _authority(tmp_path, aliases="인물\tNāgārjuna | 龍樹\n"))
    cfg = yaml.safe_load(drive.cfg_path.read_text(encoding="utf-8"))
    cfg["drive_root"] = str(tmp_path / "gone")          # Drive not mounted
    drive.cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    assert build_index.main(["--config", str(drive.cfg_path), "--db", str(drive.db),
                             "--derived-only"]) == 0
    conn = sqlite3.connect(drive.db)
    assert conn.execute("SELECT count(*) FROM aliases").fetchone()[0] == 3
    assert conn.execute("SELECT count(*) FROM documents WHERE is_deleted = 0").fetchone()[0] == 1
    conn.close()


def test_alias_report_tool(drive, tmp_path, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "alias_report", REPO / "tools" / "alias_report.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    drive.add("Lib/A/龍樹論集.pdf")
    drive.add("Lib/A/Nagarjuna's Middle Way.pdf")
    drive.add("Lib/A/Unrelated.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0
    d = _authority(tmp_path, aliases="인물\tNāgārjuna | 竜樹 | NJ\n")
    out = tmp_path / "report.tsv"
    assert mod.main(["--db", str(drive.db), "--aliases", str(d / "aliases.tsv"),
                     "--out", str(out)]) == 0
    row = out.read_text(encoding="utf-8-sig").splitlines()[1].split("\t")
    assert row[1] == "Nāgārjuna" and row[2] == "2"
    assert "竜樹: 1" in row[3] and "NJ: (약호)" in row[3]


# ---- alias search in the browser --------------------------------------------

def _alias_search(queries, alias_rows, names, readings, topics=None):
    """Run searchDocs from app.js in node over documents named `names`."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    js = (REPO / "web" / "app.js").read_text(encoding="utf-8")
    pats = [r"^const LOOSE_RULES = \[.*?^\];\n", r"^const FIELD_NAMES = \{.*?^\};\n",
            r"^const QUERY_RE = .*?\n", r"^const ALIAS_MAX_WORDS = .*?\n"]
    pats += [rf"^function {n}\(.*?^}}\n" for n in (
        "foldText", "looseLatin", "readHanja", "aliasTriggerOnly", "loadAliases",
        "aliasLookup", "termForms", "parseQuery", "hasAny", "inDoc", "searchDocs")]
    src = "\n".join(re.search(p, js, re.S | re.M).group(0) for p in pats)
    script = """
let hanjaReading = {}, aliasGroups = {}, aliasKeys = {}, lastAliased = [], docs = [], db,
    lastTopic = new Map(), lastNamed = null;
""" + src + """
const a = JSON.parse(process.argv[1]);
hanjaReading = a.readings;
db = { exec: () => [{ values: a.aliases }] };
loadAliases();
docs = a.names.map(n => { const d = { name: n, kName: foldText(n), kPath: "", kAuthor: "",
  kRest: looseLatin(foldText(n)) + " " + readHanja(foldText(n)),
  folder: "", kind: "pdf", shownYear: null, topics: (a.topics || {})[n] || null };
  d.group = [d]; return d; });
console.log(JSON.stringify(a.queries.map(q => {
  const off = q.startsWith("!"), bare = q.startsWith("~");
  const hits = searchDocs(off || bare ? q.slice(1) : q, "", "", false, off, bare);
  const out = [hits.map(d => d.name), lastAliased.map(x => x.forms)];
  if (a.topics) out.push(hits.filter(d => lastTopic.has(d)).map(d => lastTopic.get(d)));
  return out;
})));"""
    out = subprocess.run(
        [node, "-e", script, json.dumps({
            "queries": queries, "aliases": alias_rows, "names": names, "readings": readings,
            "topics": topics})],
        capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_alias_search_links_spellings_across_scripts():
    aliases = [[1, "Nāgārjuna", 1], [1, "龍樹", 1], [1, "竜樹", 1], [1, "klu sgrub", 1], [1, "용수", 0],
               [2, "Pramāṇavārttika", 1], [2, "PV", 1], [2, "量評釈", 1],
               [3, "Mūlamadhyamakakārikā", 1], [3, "MMK", 1], [3, "中論", 1]]
    names = ["Nagarjuna's Middle Way", "龍樹論集", "竜樹の空観", "klu sgrub lugs", "용수의 논리",
             "Pramanavarttika chapter 1", "量評釈の研究", "PV 1.1", "pvc pipes",
             "中論 註", "mmk 24.18", "Vasubandhu"]
    readings = {"龍": "룡", "竜": "룡", "樹": "수", "量": "량", "評": "평", "釈": "석", "中": "중", "論": "론"}
    person = {"Nagarjuna's Middle Way", "龍樹論集", "竜樹の空観", "klu sgrub lugs", "용수의 논리"}
    got = _alias_search(
        ["nagarjuna", "용수", "竜樹", "klu sgrub", "!용수", '"용수"',
         "PV", "pv", "mmk 24", "나가르주나 論集", "vasubandhu"],
        aliases, names, readings)
    for i in range(4):
        assert set(got[i][0]) == person, i
    assert got[0][0][0] == "Nagarjuna's Middle Way"      # spelling as typed comes first
    assert got[1][0][0] == "용수의 논리"
    assert got[1][1] == [["Nāgārjuna", "龍樹", "竜樹", "klu sgrub"]]   # hidden 용수 is not listed
    assert got[4] == [["용수의 논리"], []]                # aliases switched off
    assert got[5] == [["용수의 논리"], []]                # a quoted phrase is exact
    # PV as typed is the abbreviation; pv is just two letters.
    assert set(got[6][0]) == {"PV 1.1", "pvc pipes", "Pramanavarttika chapter 1", "量評釈の研究"}
    assert set(got[7][0]) == {"PV 1.1", "pvc pipes"} and got[7][1] == []
    # A short form finds its texts but is not itself spread as a search form.
    assert got[8][0] == ["mmk 24.18"]
    assert got[9][0] == []                               # unknown spelling: no expansion
    assert got[10] == [["Vasubandhu"], []]


# ---- audio and web bundles --------------------------------------------------

def test_audio_and_web_folders_become_one_document_each(drive):
    for i in range(3):
        drive.add(f"Lib/Hindi course/Unit 1/a{i}.mp3")
        drive.add(f"Lib/Hindi course/Unit 2/b{i}.mp3")
    drive.add("Lib/Hindi course/intro.mp3")            # the course folder is the bundle
    drive.add("Lib/Pali Names/index.htm")
    for i in range(6):
        drive.add(f"Lib/Pali Names/a/p{i}.htm")
    for i in range(sk.IMAGE_FOLDER_MIN):
        drive.add(f"Lib/Pali Names/img/i{i}.gif")       # a site's pictures, not a document
    drive.add("Lib/Shelf/saved.html")                   # too few pages
    drive.add("Lib/Shelf/Book.pdf")
    for i in range(5):                                  # pages outnumbered by documents
        drive.add(f"Lib/Seminar/page{i}.htm")
    for i in range(8):
        drive.add(f"Lib/Seminar/Paper {i}.pdf")
    drive.add("Lib/Site/_vti_cnf/x.htm")
    _with_extensions(drive, [".pdf"])
    cfg = yaml.safe_load(drive.cfg_path.read_text(encoding="utf-8"))
    cfg["exclude_patterns"] = cfg.get("exclude_patterns", []) + ["_vti_*"]
    drive.cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    assert drive.index("--no-body") == 0
    rows = [r for r in drive.rows().values() if not r["is_deleted"]]
    bundles = {(r["kind"], r["filename"], r["item_count"]) for r in rows if r["kind"].endswith("-folder")}
    assert bundles == {("audio-folder", "Hindi course", 7), ("web-folder", "Pali Names", 7)}
    assert sum(r["kind"] == "pdf" for r in rows) == 9
    assert drive.index("--no-body") == 0                # unchanged on a second run
    assert sum(1 for r in drive.rows().values() if not r["is_deleted"]) == len(rows)


def test_sibling_bundles_merge_into_the_course_but_not_the_shelf(drive):
    for cd in ("CD1", "CD2", "CD3"):
        for i in range(5):
            drive.add(f"Lib/Tibetan/Audio/Colloquial Tibetan/{cd}/t{i}.mp3")
    for ver in ("기본", "실전"):
        for part in ("1 첫째마당", "2 둘째마당"):
            for i in range(5):
                drive.add(f"Lib/Japanese/Casual/한자읽기/{ver}/{part}/k{i}.mp3")
    for i in range(6):
        drive.add(f"Lib/Japanese/Casual/회화/c{i}.mp3")
    for i in range(5):                                   # two bundles beside many papers
        drive.add(f"Lib/Seminar/week1/w{i}.mp3")
        drive.add(f"Lib/Seminar/week2/w{i}.mp3")
    for i in range(30):
        drive.add(f"Lib/Seminar/Paper {i}.pdf")
    _with_extensions(drive, [".pdf"])
    cfg = yaml.safe_load(drive.cfg_path.read_text(encoding="utf-8"))
    cfg["bundle_category_folders"] = ["Audio", "Casual"]
    drive.cfg_path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    assert drive.index("--no-body") == 0
    bundles = {(r["filename"], r["item_count"]) for r in drive.rows().values()
               if not r["is_deleted"] and r["kind"] == "audio-folder"}
    assert bundles == {("Colloquial Tibetan", 15), ("한자읽기", 20), ("회화", 6),
                       ("week1", 5), ("week2", 5)}
    # The merged subfolders stay searchable through the bundle.
    merged = next(r for r in drive.rows().values() if r["filename"] == "한자읽기")
    assert merged["keywords"] == "1 첫째마당 / 2 둘째마당 / 기본 / 실전"


# ---- Korean tense transliteration of Sanskrit (tools/alias_tense.py) ---------

def _alias_tense():
    import importlib.util
    spec = importlib.util.spec_from_file_location("alias_tense", REPO / "tools" / "alias_tense.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("iast, hangul", [
    ("Candrakīrti", "짠드라끼르띠"), ("Pramāṇavārttika", "쁘라마나바릇띠까"),
    ("Dharmakīrti", "다르마끼르띠"), ("Abhidharmakośa", "아비다르마꼬샤"),
    ("Tattvasaṃgraha", "땃뜨바쌍그라하"), ("Buddhapālita", "붓다빨리따"),
    ("Prajñāpāramitā", "쁘라즈냐빠라미따"), ("Kumārila", "꾸마릴라"),
    ("Patañjali", "빠딴잘리"), ("Upaniṣad", "우빠니샷"), ("Sāṃkhya", "쌍캬"),
    ("Īśvarakṛṣṇa", "이슈바라끄리슈나"), ("Yuktidīpikā", "육띠디삐까"),
    ("Sthiramati", "스티라마띠"),          # aspirates stay ㅌ ㅋ ㅍ ㅊ
    ("Kathāsaritsāgara", "까타싸릿싸가라"), ("Vātsyāyana", "바쯔야야나"),
    ("Vasubandhu", "바쑤반두"), ("Sarvāstivāda", "싸르바스띠바다"),
    ("Nāgārjuna", "나가르주나"),           # voiced stops are unchanged
    ("Maṇḍana Miśra", "만다나미슈라"),
])
def test_sanskrit_is_written_with_tense_consonants(iast, hangul):
    assert _alias_tense().tense_form(iast) == hangul


def test_tense_forms_are_only_made_for_indic_spellings(tmp_path):
    mod = _alias_tense()
    for form in ("klu sgrub", "tshad ma rnam 'grel", "AKBh", "PVin", "MMK", "Heart Sutra", "中論", "용수"):
        assert mod.tense_form(form) == "", form
    p = tmp_path / "aliases.tsv"
    p.write_text("# c\n인물\tCandrakīrti | 月稱 | 찬드라키르티 | zla ba grags pa\n"
                 "인물\tNāgārjuna | 나가르주나\n"
                 "인물\tXuanzang | 玄奘\n", encoding="utf-8")
    assert mod.main(["--aliases", str(p), "--write"]) == 0
    assert mod.main(["--aliases", str(p), "--write"]) == 0          # running twice adds nothing
    assert p.read_text(encoding="utf-8").splitlines() == [
        "# c", "인물\tCandrakīrti | 月稱 | 찬드라키르티 | zla ba grags pa | 짠드라끼르띠",
        "인물\tNāgārjuna | 나가르주나", "인물\tXuanzang | 玄奘"]


# ---- what the browser has to download ---------------------------------------

def test_public_catalog_has_no_indexes_or_local_paths(drive):
    import sqlite3
    drive.add("Lib/A/Nagarjuna.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0
    conn = sqlite3.connect(drive.db)
    indexes = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index' AND name NOT LIKE 'sqlite_autoindex%'")]
    assert indexes == []
    assert conn.execute("SELECT path, relpath FROM documents").fetchone() == ("", "Lib/A/Nagarjuna.pdf")
    conn.close()


def test_perf_check_runs(drive):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    drive.add("Lib/A/Nagarjuna's Middle Way.pdf")
    drive.add("Lib/A/龍樹論集.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0
    out = subprocess.run([node, str(REPO / "tools" / "perf_check.mjs"), str(drive.db)],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert "문서 2건" in out.stdout and "예산 안" in out.stdout


# ---- 본문 기반 주제 태그 -------------------------------------------------------

def _topic_groups():
    import build_topics
    return build_topics, build_topics.compile_groups([
        ("인물", ["Nāgārjuna", "龍樹", "竜樹", "klu sgrub"]),
        ("문헌", ["Mūlamadhyamakakārikā", "MMK", "中論", "中論頌"]),
        ("인물", ["Śaṅkara", "샹카라"]),
        ("학파·개념", ["Yoga", "瑜伽"])])


def test_topic_counts_follow_the_alias_spellings():
    bt, groups = _topic_groups()
    body = ("Nāgārjuna says. Nagarjuna's view; NAGARJUNA.  nagarjunas is another word.\n"
            "龍 樹 の 中論頌 と 中論 、中論。klu  sgrub again, Shankara and Sankara and Śaṅkara. "
            "MMK 24.18 mmk yoga")
    got = bt.count_topics(body, groups)
    assert got[0] == 5        # 3 × nagarjuna + 龍樹 (OCR 띄어쓰기 무시) + klu sgrub
    assert got[1] == 3        # 中論 세 번 (中論頌 안의 것을 두 번 세지 않는다); MMK 는 약어라 안 센다
    assert got[2] == 3        # 느슨한 로마자: shankara = sankara = śaṅkara
    assert 3 not in got       # yoga 한 번은 FLOOR 미만
    # 사전에 없는 한글 독음(용수 = 用水)은 본문에서 세지 않는다.
    assert bt.count_topics("용수 용수 용수 용수", groups) == {}


def test_topic_thresholds():
    bt, groups = _topic_groups()
    rows = [("many", 300, {0: 25, 3: 25}),       # 20회 이상; 학파·개념은 문턱 3배
            ("short", 10, {0: 6, 1: 5}),         # 쪽당 0.3회 이상이고 6회 이상
            ("long", 400, {0: 12}),              # 긴 책에서 12회는 지나가는 언급
            ("school", 300, {3: 60})]
    topics, broad = bt.select_topics(rows, groups, 100)
    assert topics == [("many", "Nāgārjuna", 25), ("short", "Nāgārjuna", 6), ("school", "Yoga", 60)]
    assert not broad
    # 전체의 1/4 넘게 붙는 줄은 가려내는 힘이 없으므로 뺀다.
    assert bt.select_topics(rows, groups, 4)[0] == [("school", "Yoga", 60)]


def test_topics_can_skip_documents_whose_ocr_is_unreliable(tmp_path, monkeypatch, capsys):
    bt, groups = _topic_groups()
    assert bt.low_quality("tess", 70) and bt.low_quality("pdf", 79) and bt.low_quality("pdf", 40)
    for ok in (("tess", 80), ("tess", 59), ("vision", 70), ("pdf", 80)):
        assert not bt.low_quality(*ok)
    rows = [("good", 300, {0: 25}), ("noisy", 300, {0: 40})]
    assert bt.select_topics(rows, groups, 99, frozenset({"noisy"}))[0] == [("good", "Nāgārjuna", 25)]

    # 전체 훑기: 엔진·점수를 횟수 파일에 적고, --select-only 가 그것만으로 같은 결과를 낸다.
    text_root = tmp_path / "ocr_text"
    english = "Nagarjuna explains the doctrine of the middle way in this chapter of the text. " * 40
    for name, engine, body in (("good", "ocrmypdf-17 / tesseract 5", english),
                               ("born", "pdfminer-text", english),
                               ("noisy", "pdfminer-text", "Nagarjuna qx zzk 9%$ ~~ ^^ |||| " * 40),
                               *((f"other{i}", "vision-macos26", "the doctrine of the school " * 80)
                                 for i in range(12))):
        d = text_root / name[:2]
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.txt").write_text(f"# engine: {engine}\n# pages: 4\n#\n{body}", encoding="utf-8")
    _pages, _body, engine, score = bt.read_sidecar(text_root / "no" / "noisy.txt")
    assert engine == "pdf" and score < 80
    engine, score = bt.read_sidecar(text_root / "go" / "good.txt")[2:]
    assert engine == "tess" and score >= 80
    monkeypatch.setattr(bt, "TEXT_ROOT", text_root)
    monkeypatch.setattr(bt, "COUNTS_OUT", tmp_path / "counts.tsv")
    monkeypatch.setattr(bt, "TOPICS_OUT", tmp_path / "topics.tsv")
    monkeypatch.setattr(bt, "ROOT", tmp_path)
    monkeypatch.setattr(bt.search_keys, "load_aliases",
                        lambda _p: [("인물", ["Nāgārjuna", "龍樹"])])

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["x", "--jobs", "1", *argv])
        bt.main()
        return ({line.split("\t")[0] for line in (tmp_path / "topics.tsv").read_text().splitlines()[1:]},
                capsys.readouterr().out)

    tagged, out = run()                                   # 기본: 품질로 빼지 않는다
    assert tagged == {"good", "born", "noisy"} and "제외 0건, 태그 대상 15건" in out
    assert (tmp_path / "counts.tsv").read_text().splitlines()[0].endswith("engine\tscore")
    tagged, out = run("--quality-filter")
    assert tagged == {"good", "born"} and "제외 1건, 태그 대상 14건" in out
    assert run("--select-only", "--quality-filter")[0] == {"good", "born"}
    assert run("--select-only")[0] == {"good", "born", "noisy"}


def test_topics_reach_the_catalog_by_group_number(drive, tmp_path):
    import sqlite3

    import build_index
    drive.add("Lib/DB/Emptiness_1990.pdf")
    drive.add("Lib/DB/Other_1991.pdf")
    _with_extensions(drive, [".pdf"])
    assert drive.index("--no-body") == 0
    conn = sqlite3.connect(drive.db)
    doc_id = conn.execute(
        "SELECT id FROM documents WHERE filename LIKE 'Empt%'").fetchone()[0]
    d = _authority(tmp_path, aliases="인물\tĀryadeva | 提婆\n인물\tNāgārjuna | 龍樹\n")
    (tmp_path / "doc_topics.tsv").write_text(
        "drive_id\ttopic\tcount\n"
        f"{doc_id}\tNāgārjuna\t132\n{doc_id}\tĀryadeva\t21\n"
        f"{doc_id}\tGone From The Dictionary\t50\nno-such-doc\tNāgārjuna\t40\n",
        encoding="utf-8")
    info = build_index.refresh_derived(conn, d)
    assert info["topic_docs"] == 1
    assert conn.execute("SELECT filename, topics FROM documents WHERE topics IS NOT NULL"
                        ).fetchall() == [("Emptiness_1990.pdf", "2:132,1:21")]
    (tmp_path / "doc_topics.tsv").unlink()
    build_index.refresh_derived(conn, d)
    assert conn.execute("SELECT COUNT(*) FROM documents WHERE topics IS NOT NULL").fetchone()[0] == 0
    conn.close()


def test_body_mentions_are_found_below_name_matches():
    aliases = [[1, "Nāgārjuna", 1], [1, "龍樹", 1], [1, "용수", 0], [2, "Candrakīrti", 1], [2, "月称", 1]]
    names = ["龍樹論集", "Emptiness and logic", "A history of alchemy", "Candrakirti on Nagarjuna",
             "Madhyamaka readers", "Unrelated"]
    topics = {"Emptiness and logic": [1, 132, 2, 40], "A history of alchemy": [1, 178],
              "Madhyamaka readers": [2, 25], "龍樹論集": [1, 300]}
    got = _alias_search(["용수", "~용수", "!용수", '"nagarjuna"', "용수 月称", "용수 logic", "alchemy"],
                        aliases, names, {"龍": "룡", "樹": "수"}, topics)
    # 이름으로 찾은 것이 먼저, 본문 언급은 횟수 순으로 그 아래.
    assert got[0][0] == ["龍樹論集", "Candrakirti on Nagarjuna", "A history of alchemy", "Emptiness and logic"]
    assert got[0][2] == ["용수 178회", "용수 132회"]
    assert got[1][0] == ["龍樹論集", "Candrakirti on Nagarjuna"] and got[1][2] == []   # 본문 언급 빼기
    assert got[2][0] == [] and got[2][2] == []                # 입력한 표기로만: 별칭도 본문도 없음
    assert got[3][0] == ["Candrakirti on Nagarjuna"]          # 따옴표는 그대로만
    # 낱말마다 이름이든 본문이든 하나는 맞아야 한다.
    assert got[4][0] == ["Candrakirti on Nagarjuna", "Emptiness and logic"]
    assert got[4][2] == ["용수 132회, 月称 40회"]
    assert got[5][0] == ["Emptiness and logic"] and got[5][2] == ["용수 132회"]
    assert got[6][0] == ["A history of alchemy"] and got[6][2] == []


def test_alias_lines_sharing_a_first_spelling_are_reported():
    import search_keys
    aliases = [("인물", ["용수", "Nāgārjuna"]), ("문헌", ["중론", "中論"]), ("인물", ["용수", "龍樹"])]
    assert search_keys.duplicate_heads(aliases) == ["용수"]
    assert search_keys.duplicate_heads(aliases[:2]) == []
