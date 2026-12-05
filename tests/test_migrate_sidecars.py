"""tools/migrate_sidecars.py: carry OCR results over to re-uploaded copies."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

import build_search

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "migrate_sidecars", REPO / "tools" / "migrate_sidecars.py")
migrate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migrate)


def write_sidecar(drive, doc, body):
    d = drive.text_root / doc["id"][:2]
    d.mkdir(exist_ok=True)
    (d / f"{doc['id']}.txt").write_text(
        f"# drive_id: {doc['id']}\n# relpath: {doc['relpath']}\n# folder: {doc['folder']}\n"
        f"# filename: {doc['filename']}\n# title: Curated {doc['filename']}\n"
        f"# status: OCR_DONE\n#\n{body}\n", encoding="utf-8")


def run_migrate(drive, *extra):
    return migrate.main(["--config", str(drive.cfg_path), "--db", str(drive.db),
                         "--plan", str(drive.plan), *extra])


def replace_with_copy(drive, old_rel, new_rel, content=None):
    """Like deleting a file and uploading it again: same bytes, new Drive ID."""
    src = drive.root / old_rel
    data = src.read_bytes() if content is None else content.encode()
    drive.add(new_rel).write_bytes(data)
    src.unlink()


@pytest.fixture
def lib(drive):
    for i in range(6):
        drive.add(f"Old/Korean/k{i}.pdf", content=f"korean-{i}" * (i + 2))
    drive.add("Lib/Siva/s0.pdf", content="siva")
    drive.write_config(["Old/Korean"], library_root="Lib")
    assert drive.index() == 0
    for doc in drive.rows().values():
        write_sidecar(drive, doc, f"body of {doc['filename']} zebrafish")
    return drive


def sidecars(drive):
    return {p.stem: p.read_text(encoding="utf-8") for p in drive.text_root.rglob("*.txt")}


def test_copies_get_the_old_ocr_text(lib):
    old = {r["filename"]: r["id"] for r in lib.rows().values() if r["folder"] == "Old/Korean"}
    # Make every copy before deleting any original: the fake Drive IDs are
    # inode numbers, and a freed inode would be handed to the next new file.
    for i in range(6):
        src = lib.root / f"Old/Korean/k{i}.pdf"
        lib.add(f"Lib/한국어 출판자료/k{i}.pdf").write_bytes(src.read_bytes())
    for i in range(6):
        (lib.root / f"Old/Korean/k{i}.pdf").unlink()
    lib.write_config(library_root="Lib")
    assert lib.index("--dry-run") == 0

    before = sidecars(lib)
    assert run_migrate(lib) == 0
    assert sidecars(lib) == before, "preview must not write anything"

    assert run_migrate(lib, "--apply") == 0
    after = sidecars(lib)
    assert len(after) == len(before) + 6
    assert lib.index() == 0

    rows = lib.rows()
    live = {r["filename"]: r for r in rows.values()
            if r["is_deleted"] == 0 and r["filename"].startswith("k")}
    assert len(live) == 6
    for name, row in live.items():
        assert row["id"] != old[name]
        assert row["folder"] == "한국어 출판자료"
        assert row["title"] == f"Curated {name}"          # metadata came with the sidecar
        text = after[row["id"]]
        assert f"# drive_id: {row['id']}" in text
        assert f"# relpath: Lib/한국어 출판자료/{name}" in text
        assert "# folder: 한국어 출판자료" in text
        assert f"# migrated_from: {old[name]}" in text
        assert f"body of {name} zebrafish" in text
    assert all(rows[i]["is_deleted"] == 1 for i in old.values())
    assert set(old.values()) <= set(after), "old sidecars are kept"


def test_end_to_end_copy_is_full_text_searchable_under_new_id(lib, tmp_path, monkeypatch):
    replace_with_copy(lib, "Old/Korean/k1.pdf", "Lib/한국어 출판자료/k1.pdf")
    lib.write_config(["Old/Korean"], library_root="Lib")
    assert lib.index("--dry-run") == 0
    assert run_migrate(lib, "--apply") == 0
    assert lib.index() == 0

    monkeypatch.setattr(build_search, "CATALOG_DB", lib.db)
    monkeypatch.setattr(build_search, "SEARCH_DB", tmp_path / "search.sqlite")
    monkeypatch.setattr(build_search, "OCR_TEXT_DIR", lib.text_root)
    assert build_search.main([]) == 0
    con = sqlite3.connect(str(tmp_path / "search.sqlite"))
    hits = con.execute(
        "SELECT d.drive_id, d.folder FROM docs_fts_uni f JOIN docs d ON d.rowid = f.rowid "
        "WHERE docs_fts_uni MATCH 'k1'").fetchall()
    con.close()
    new_id = next(r["id"] for r in lib.rows().values()
                  if r["filename"] == "k1.pdf" and r["is_deleted"] == 0)
    assert hits == [(new_id, "한국어 출판자료")]   # old ID is not indexed


def test_same_name_different_size_is_not_matched(lib):
    replace_with_copy(lib, "Old/Korean/k2.pdf", "Lib/New/k2.pdf", content="a different edition")
    lib.write_config(library_root="Lib")
    assert lib.index("--dry-run") == 0
    before = sidecars(lib)
    assert run_migrate(lib, "--apply") == 0
    assert sidecars(lib) == before


def test_ambiguous_matches_are_left_alone(lib):
    same = "identical bytes"
    lib.add("Old/Korean/dup/x.pdf", content=same)
    lib.add("Old/Korean/dup2/x.pdf", content=same)
    assert lib.index() == 0
    for doc in lib.rows().values():
        if doc["filename"] == "x.pdf":
            write_sidecar(lib, doc, "dup body")
    lib.add("Lib/New/a/x.pdf", content=same)
    lib.add("Lib/New/b/x.pdf", content=same)
    (lib.root / "Old/Korean/dup/x.pdf").unlink()
    (lib.root / "Old/Korean/dup2/x.pdf").unlink()
    lib.write_config(library_root="Lib")
    assert lib.index("--dry-run") == 0
    before = sidecars(lib)
    assert run_migrate(lib, "--apply") == 0
    assert sidecars(lib) == before


def test_moved_files_need_no_migration(lib):
    (lib.root / "Old" / "Korean").rename(lib.root / "Lib" / "Korean")
    lib.write_config(library_root="Lib")
    assert lib.index("--dry-run") == 0
    assert all(r[0] == "moved" for r in lib.plan_rows())
    before = sidecars(lib)
    assert run_migrate(lib, "--apply") == 0
    assert sidecars(lib) == before


def test_missing_plan_is_an_error(lib):
    assert run_migrate(lib) == 2


def test_headerless_sidecar_is_copied_unchanged():
    assert migrate.rewrite_header("just body\nmore", {"drive_id": "n"}, "o") == "just body\nmore"
