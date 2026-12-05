"""build_index.py: folder reorganisation, safety guards, dry-run."""
from __future__ import annotations

import sqlite3

import build_index
from conftest import file_hash


def _populate(drive, n_a=40, n_b=20):
    for i in range(n_a):
        drive.add(f"LibA/sub{i % 4}/a{i:03d}.pdf")
    for i in range(n_b):
        drive.add(f"_Library/LibB/b{i:03d}.pdf")
    drive.write_config(["LibA", "_Library/LibB"])


def test_first_index_registers_everything(drive):
    _populate(drive)
    assert drive.index() == 0
    rows = drive.rows()
    assert len(rows) == 60
    assert {r["folder"] for r in rows.values()} == {"LibA", "_Library/LibB"}
    assert all(r["is_deleted"] == 0 for r in rows.values())


def test_top_level_rename_is_a_move_not_delete_plus_new(drive):
    _populate(drive)
    assert drive.index() == 0
    before = drive.rows()

    # A hand-curated title must survive a path-only update.
    con = sqlite3.connect(str(drive.db))
    some_id = next(k for k, r in before.items() if r["folder"] == "LibA")
    con.execute("UPDATE documents SET title = 'Curated Title' WHERE id = ?", (some_id,))
    con.commit()
    con.close()

    (drive.root / "LibA").rename(drive.root / "Library-A (renamed)")
    (drive.root / "_Library").rename(drive.root / "Archive")
    drive.write_config(["Library-A (renamed)", "Archive/LibB"])

    assert drive.index() == 0
    after = drive.rows()
    assert set(after) == set(before), "Drive IDs must be stable across a move"
    assert all(r["is_deleted"] == 0 for r in after.values())
    assert {r["folder"] for r in after.values()} == {"Library-A (renamed)", "Archive/LibB"}
    assert all(not r["relpath"].startswith(("LibA/", "_Library/")) for r in after.values())
    assert after[some_id]["title"] == "Curated Title"
    assert after[some_id]["filename"] == before[some_id]["filename"]


def test_move_within_folder_updates_relpath(drive):
    _populate(drive)
    assert drive.index() == 0
    target = drive.root / "LibA" / "sub0"
    target.rename(drive.root / "LibA" / "moved-here")

    assert drive.index() == 0
    rels = [r["relpath"] for r in drive.rows().values()]
    assert not any("/sub0/" in r for r in rels)
    assert sum("/moved-here/" in r for r in rels) == 10


def test_unchanged_run_skips_everything(drive, capsys):
    _populate(drive)
    assert drive.index() == 0
    capsys.readouterr()
    assert drive.index() == 0
    out = capsys.readouterr().out
    assert '"skipped": 60' in out
    assert '"moved": 0' in out


def test_missing_include_folder_aborts_without_touching_db(drive):
    _populate(drive)
    assert drive.index() == 0
    h = file_hash(drive.db)

    (drive.root / "LibA").rename(drive.root / "LibA-renamed")  # config not updated
    assert drive.index() == build_index.EXIT_MISSING_FOLDER
    assert file_hash(drive.db) == h
    assert all(r["is_deleted"] == 0 for r in drive.rows().values())


def test_missing_drive_root_aborts_even_with_allow_missing(drive):
    _populate(drive)
    assert drive.index() == 0
    drive.root.rename(drive.root.parent / "unmounted")
    assert drive.index("--allow-missing") == build_index.EXIT_MISSING_FOLDER
    assert all(r["is_deleted"] == 0 for r in drive.rows().values())


def test_mass_delete_is_refused_then_allowed(drive):
    _populate(drive, n_a=100, n_b=20)
    assert drive.index() == 0
    for p in sorted((drive.root / "LibA").rglob("*.pdf"))[:60]:
        p.unlink()

    assert drive.index() == build_index.EXIT_MASS_DELETE
    assert sum(r["is_deleted"] for r in drive.rows().values()) == 0

    assert drive.index("--allow-mass-delete") == 0
    assert sum(r["is_deleted"] for r in drive.rows().values()) == 60


def test_small_delete_goes_through(drive):
    _populate(drive)
    assert drive.index() == 0
    for p in sorted((drive.root / "LibA").rglob("*.pdf"))[:3]:
        p.unlink()
    assert drive.index() == 0
    assert sum(r["is_deleted"] for r in drive.rows().values()) == 3


def test_dry_run_changes_nothing_and_writes_plan(drive):
    _populate(drive)
    assert drive.index() == 0
    h = file_hash(drive.db)

    (drive.root / "LibA" / "sub1").rename(drive.root / "LibA" / "elsewhere")  # 10 moved
    drive.add("LibA/new1.pdf")
    drive.add("LibA/new2.pdf")
    (drive.root / "_Library" / "LibB" / "b000.pdf").unlink()

    assert drive.index("--dry-run") == 0
    assert file_hash(drive.db) == h

    plan = drive.plan_rows()
    by_action = {}
    for action, _id, old, new in plan:
        by_action.setdefault(action, []).append((old, new))
    assert len(by_action["moved"]) == 10
    assert all("/sub1/" in old and "/elsewhere/" in new for old, new in by_action["moved"])
    assert len(by_action["new"]) == 2
    assert by_action["missing"] == [("_Library/LibB/b000.pdf", "")]


def test_dry_run_reports_mass_delete(drive):
    _populate(drive, n_a=100, n_b=20)
    assert drive.index() == 0
    h = file_hash(drive.db)
    (drive.root / "LibA").rename(drive.root / "gone")
    drive.write_config(["_Library/LibB"])
    assert drive.index("--dry-run") == build_index.EXIT_MASS_DELETE
    assert file_hash(drive.db) == h
    assert sum(1 for r in drive.plan_rows() if r[0] == "missing") == 100


def test_reupload_shows_as_new_plus_missing(drive):
    """A copied file gets a new Drive ID; the old sidecar no longer matches."""
    _populate(drive)
    assert drive.index() == 0
    src = drive.root / "LibA" / "sub0" / "a000.pdf"
    (drive.root / "LibA" / "copy.pdf").write_bytes(src.read_bytes())
    src.unlink()
    assert drive.index("--dry-run") == 0
    actions = sorted(r[0] for r in drive.plan_rows())
    assert actions == ["missing", "new"]


# ---- library_root: every folder directly under the library is indexed ----

def _library(drive):
    for i in range(30):
        drive.add(f"_Library/Tokyo/t{i:02d}.pdf")
    for i in range(30):
        drive.add(f"Siva/PDF/s{i:02d}.pdf")
    drive.write_config(["_Library/Tokyo", "Siva"])
    assert drive.index() == 0


def test_library_root_adopts_moved_folders_with_short_labels(drive):
    _library(drive)
    before = drive.rows()
    lib = drive.root / "도서관[LIB]"
    lib.mkdir()
    (drive.root / "_Library" / "Tokyo").rename(lib / "Tokyo")
    (drive.root / "Siva").rename(lib / "Siva")
    drive.add("도서관[LIB]/LANGs/1_Sanskrit/whitney.pdf")
    drive.add("도서관[LIB]/loose-file.pdf")            # not inside a subfolder
    drive.add("Private/secret.pdf")                     # outside the library
    drive.write_config(library_root="도서관[LIB]")

    assert drive.index() == 0
    after = drive.rows()
    assert set(before) <= set(after)
    assert all(r["is_deleted"] == 0 for r in after.values())
    assert {r["folder"] for r in after.values()} == {"Tokyo", "Siva", "LANGs"}
    assert len(after) == 61
    assert not any("secret" in r["relpath"] or "loose" in r["relpath"] for r in after.values())
    assert all(r["relpath"].startswith("도서관[LIB]/") for r in after.values())


def test_new_subfolder_is_picked_up_without_config_change(drive):
    drive.add("Lib/A/a.pdf")
    drive.write_config(library_root="Lib")
    assert drive.index() == 0
    drive.add("Lib/B/b.pdf")
    drive.add("Lib/.hidden/h.pdf")
    assert drive.index() == 0
    assert {r["folder"] for r in drive.rows().values()} == {"A", "B"}


def test_label_only_change_is_applied(drive):
    """Same relpath, but the folder used to be listed by its full path."""
    for i in range(5):
        drive.add(f"Lib/A/a{i}.pdf")
    drive.write_config(["Lib/A"])
    assert drive.index() == 0
    assert {r["folder"] for r in drive.rows().values()} == {"Lib/A"}

    drive.write_config(library_root="Lib")
    assert drive.index("--dry-run") == 0
    assert [r[0] for r in drive.plan_rows()] == ["moved"] * 5
    assert drive.index() == 0
    rows = drive.rows()
    assert {r["folder"] for r in rows.values()} == {"A"}
    assert all(r["is_deleted"] == 0 for r in rows.values())


def test_missing_or_empty_library_root_aborts(drive):
    drive.add("Lib/A/a.pdf")
    drive.write_config(library_root="Lib")
    assert drive.index() == 0
    h = file_hash(drive.db)

    drive.write_config(library_root="Renamed")
    assert drive.index() == build_index.EXIT_MISSING_FOLDER
    (drive.root / "Empty").mkdir()
    drive.write_config(library_root="Empty")
    assert drive.index() == build_index.EXIT_MISSING_FOLDER
    drive.write_config()
    assert drive.index() == build_index.EXIT_MISSING_FOLDER
    assert file_hash(drive.db) == h


def test_library_root_and_explicit_folders_combine(drive):
    drive.add("Lib/A/a.pdf")
    drive.add("Elsewhere/Extra/e.pdf")
    drive.write_config(["Elsewhere/Extra", "Lib/A"], library_root="Lib")
    assert drive.index() == 0
    assert {r["folder"] for r in drive.rows().values()} == {"A", "Elsewhere/Extra"}
    assert len(drive.rows()) == 2
