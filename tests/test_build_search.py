"""build_search.py: path sync, pruning, refresh, guards."""
from __future__ import annotations

import sqlite3

import pytest

import build_index
import build_search
from conftest import file_hash


class Env:
    def __init__(self, tmp_path):
        self.catalog = tmp_path / "catalog.sqlite"
        self.search = tmp_path / "search.sqlite"
        self.text = tmp_path / "ocr_text"
        self.text.mkdir()
        con = sqlite3.connect(str(self.catalog))
        con.executescript(build_index.SCHEMA)
        con.commit()
        con.close()

    def add(self, drive_id, relpath, body, folder="LibA", title=None):
        con = sqlite3.connect(str(self.catalog))
        con.execute(
            "INSERT INTO documents (id, drive_id, path, filename, folder, relpath, "
            "title, size, mtime, is_deleted) VALUES (?,?,?,?,?,?,?,?,?,0)",
            (drive_id, drive_id, relpath, relpath.rsplit("/", 1)[-1], folder,
             relpath, title or drive_id, 1000, 1),
        )
        con.commit()
        con.close()
        self.sidecar(drive_id, body)

    def sidecar(self, drive_id, body):
        d = self.text / drive_id[:2]
        d.mkdir(exist_ok=True)
        (d / f"{drive_id}.txt").write_text(
            f"# drive_id: {drive_id}\n# title: {drive_id}\n# lang: en\n#\n{body}\n",
            encoding="utf-8")

    def catalog_exec(self, sql, params=()):
        con = sqlite3.connect(str(self.catalog))
        con.execute(sql, params)
        con.commit()
        con.close()

    def docs(self):
        con = sqlite3.connect(str(self.search))
        con.row_factory = sqlite3.Row
        out = {r["drive_id"]: dict(r) for r in con.execute(
            "SELECT drive_id, relpath, folder, filename, body FROM docs")}
        con.close()
        return out

    def fts_hits(self, word, table="docs_fts_uni"):
        """Raw FTS match count, without joining docs (catches stale tokens)."""
        con = sqlite3.connect(str(self.search))
        n = con.execute(
            f"SELECT count(*) FROM {table} WHERE {table} MATCH ?", (word,)).fetchone()[0]
        con.close()
        return n


@pytest.fixture
def env(tmp_path, monkeypatch):
    e = Env(tmp_path)
    monkeypatch.setattr(build_search, "CATALOG_DB", e.catalog)
    monkeypatch.setattr(build_search, "SEARCH_DB", e.search)
    monkeypatch.setattr(build_search, "OCR_TEXT_DIR", e.text)
    return e


def test_build_and_search(env):
    env.add("aa001", "LibA/x.pdf", "the mantra of zebrafish studies")
    env.add("aa002", "LibA/y.pdf", "中観派の真言について論じる")
    assert build_search.main([]) == 0
    assert set(env.docs()) == {"aa001", "aa002"}
    assert env.fts_hits("zebrafish") == 1
    assert env.fts_hits("真言につ", "docs_fts_tri") == 1


def test_moved_docs_get_new_path_and_stay_searchable(env):
    env.add("aa001", "LibA/x.pdf", "the mantra of zebrafish studies")
    assert build_search.main([]) == 0
    env.catalog_exec(
        "UPDATE documents SET relpath='New/Place/x2.pdf', folder='New', "
        "filename='x2.pdf' WHERE id='aa001'")

    assert build_search.main([]) == 0
    doc = env.docs()["aa001"]
    assert (doc["relpath"], doc["folder"], doc["filename"]) == (
        "New/Place/x2.pdf", "New", "x2.pdf")
    assert env.fts_hits("zebrafish") == 1


def test_deleted_in_catalog_is_pruned_from_index_and_fts(env):
    env.add("aa001", "LibA/x.pdf", "zebrafish")
    env.add("aa002", "LibA/y.pdf", "quokka")
    assert build_search.main([]) == 0
    env.catalog_exec("UPDATE documents SET is_deleted=1 WHERE id='aa001'")

    assert build_search.main([]) == 0
    assert set(env.docs()) == {"aa002"}
    assert env.fts_hits("zebrafish") == 0
    assert env.fts_hits("quokka") == 1
    # ...and the leftover sidecar must not bring it back on the next run.
    assert build_search.main([]) == 0
    assert set(env.docs()) == {"aa002"}


def test_refresh_replaces_old_tokens(env, tmp_path):
    env.add("aa001", "LibA/x.pdf", "zebrafish")
    assert build_search.main([]) == 0
    env.sidecar("aa001", "quokka")
    ids = tmp_path / "ids.txt"
    ids.write_text("aa001\n")

    assert build_search.main(["--refresh-ids", str(ids)]) == 0
    assert env.docs()["aa001"]["body"] == "quokka"
    assert env.fts_hits("quokka") == 1
    assert env.fts_hits("zebrafish") == 0, "old body tokens left behind in FTS"
    assert env.fts_hits("zebrafish", "docs_fts_tri") == 0


def test_orphan_sidecar_without_catalog_row_is_still_indexed(env):
    env.add("aa001", "LibA/x.pdf", "zebrafish")
    env.sidecar("zz999", "orphan text")
    assert build_search.main([]) == 0
    assert set(env.docs()) == {"aa001", "zz999"}
    assert build_search.main([]) == 0
    assert set(env.docs()) == {"aa001", "zz999"}


def test_mass_prune_is_refused_then_allowed(env):
    for i in range(120):
        env.add(f"d{i:04d}", f"LibA/f{i}.pdf", f"body{i}")
    assert build_search.main([]) == 0
    env.catalog_exec("UPDATE documents SET is_deleted=1 WHERE id < 'd0060'")
    h = file_hash(env.search)

    assert build_search.main([]) == build_search.EXIT_MASS_DELETE
    assert len(env.docs()) == 120
    assert file_hash(env.search) == h

    assert build_search.main(["--allow-mass-delete"]) == 0
    assert len(env.docs()) == 60


def test_dry_run_changes_nothing(env, capsys):
    env.add("aa001", "LibA/x.pdf", "zebrafish")
    env.add("aa002", "LibA/y.pdf", "quokka")
    assert build_search.main([]) == 0
    env.catalog_exec("UPDATE documents SET relpath='N/x.pdf', folder='N' WHERE id='aa001'")
    env.catalog_exec("UPDATE documents SET is_deleted=1 WHERE id='aa002'")
    env.add("aa003", "LibA/z.pdf", "numbat")
    h = file_hash(env.search)
    capsys.readouterr()

    assert build_search.main(["--dry-run"]) == 0
    assert file_hash(env.search) == h
    out = capsys.readouterr().out
    assert "would add/refresh 1, update paths of 1, remove 1" in out


def test_dry_run_without_existing_index(env, capsys):
    env.add("aa001", "LibA/x.pdf", "zebrafish")
    assert build_search.main(["--dry-run"]) == 0
    assert not env.search.exists()
    assert "would add/refresh 1" in capsys.readouterr().out


def test_legacy_update_trigger_is_migrated(env):
    env.add("aa001", "LibA/x.pdf", "zebrafish")
    assert build_search.main([]) == 0
    con = sqlite3.connect(str(env.search))
    con.execute("DROP TRIGGER docs_au")
    con.execute(
        "CREATE TRIGGER docs_au AFTER UPDATE ON docs BEGIN SELECT 1; END")
    con.commit()
    con.close()

    assert build_search.main([]) == 0
    con = sqlite3.connect(str(env.search))
    sql = con.execute(
        "SELECT sql FROM sqlite_master WHERE name='docs_au'").fetchone()[0]
    con.close()
    assert "UPDATE OF title, authors, keywords, journal, body" in sql
