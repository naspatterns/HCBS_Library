#!/usr/bin/env python3
"""
build_search.py — Build/update the full-text search index (search.sqlite)
                  from catalog.sqlite metadata + OCR sidecar .txt files.

Creates a SQLite database with two FTS5 virtual tables:
  - docs_fts_uni  : unicode61 tokenizer (word-based, diacritics-folded)
                    → optimal for English / Sanskrit (transliterated) / European
  - docs_fts_tri  : trigram tokenizer
                    → optimal for Korean / Japanese / Chinese / CJK

Both indexes are queried in parallel by the search server and results merged.

Sidecar format (one per OCR'd PDF):
  # drive_id: <id>
  # relpath: ...
  # ... (more headers)
  #               <-- single hash line marks end of header
  <body text...>

Usage:
  python build_search.py --rebuild       # drop and recreate from scratch
  python build_search.py --incremental   # add only new sidecars (default)
  python build_search.py --status        # report counts, do nothing
  python build_search.py --query "..."   # quick sanity check
  python build_search.py --dry-run       # report pending changes, write nothing

Every incremental run also reconciles the index with catalog.sqlite: docs
whose relpath/folder/filename changed get the new location (no re-tokenizing),
and docs the catalog marks deleted are removed.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path

# --- Paths ------------------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parent.parent
CATALOG_DB = REPO_ROOT / "data" / "catalog.sqlite"
SEARCH_DB = REPO_ROOT / "data" / "search.sqlite"
OCR_TEXT_DIR = REPO_ROOT / "data" / "ocr_text"

# --- Constants --------------------------------------------------------------
# Maximum body chars per document (protects search.sqlite size and tokenizer
# performance). 500k chars ≈ 125 dense pages, plenty for full-text search.
MAX_BODY_CHARS = 500_000

# Header parser: collect `# key: value` lines until a bare `#` line.
HEADER_END_MARKER = "#\n"


def nfc(s: str | None) -> str | None:
    """Normalize to NFC (browser inputs are NFC, macOS filenames are NFD)."""
    return unicodedata.normalize("NFC", s) if s else s


# --- Schema -----------------------------------------------------------------
SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS docs (
    drive_id      TEXT PRIMARY KEY,
    relpath       TEXT NOT NULL,
    folder        TEXT NOT NULL,
    filename      TEXT NOT NULL,
    title         TEXT,
    authors       TEXT,
    year          INTEGER,
    publisher     TEXT,
    journal       TEXT,
    keywords      TEXT,
    lang          TEXT,
    size_mb       REAL,
    body          TEXT,
    body_chars    INTEGER,
    indexed_at    INTEGER
);

CREATE INDEX IF NOT EXISTS idx_docs_folder ON docs(folder);
CREATE INDEX IF NOT EXISTS idx_docs_year   ON docs(year);
CREATE INDEX IF NOT EXISTS idx_docs_lang   ON docs(lang);

-- Word-based FTS (English / Sanskrit / European; diacritics-folded)
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts_uni USING fts5(
    title, authors, keywords, journal, body,
    content='docs', content_rowid='rowid',
    tokenize="unicode61 remove_diacritics 1"
);

-- Trigram FTS (Korean / Japanese / Chinese; works for everything as fallback)
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts_tri USING fts5(
    title, authors, keywords, journal, body,
    content='docs', content_rowid='rowid',
    tokenize="trigram"
);

-- Keep FTS in sync with docs on insert / delete / update
CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON docs BEGIN
    INSERT INTO docs_fts_uni(rowid, title, authors, keywords, journal, body)
        VALUES (new.rowid, new.title, new.authors, new.keywords, new.journal, new.body);
    INSERT INTO docs_fts_tri(rowid, title, authors, keywords, journal, body)
        VALUES (new.rowid, new.title, new.authors, new.keywords, new.journal, new.body);
END;

CREATE TRIGGER IF NOT EXISTS docs_ad AFTER DELETE ON docs BEGIN
    INSERT INTO docs_fts_uni(docs_fts_uni, rowid, title, authors, keywords, journal, body)
        VALUES('delete', old.rowid, old.title, old.authors, old.keywords, old.journal, old.body);
    INSERT INTO docs_fts_tri(docs_fts_tri, rowid, title, authors, keywords, journal, body)
        VALUES('delete', old.rowid, old.title, old.authors, old.keywords, old.journal, old.body);
END;

"""

# The update trigger only fires for the FTS-indexed columns, so a path-only
# change (relpath/folder/filename after a Drive reorganisation) does not
# re-tokenize a multi-megabyte body.
UPDATE_TRIGGER_SQL = """
CREATE TRIGGER docs_au AFTER UPDATE OF title, authors, keywords, journal, body ON docs BEGIN
    INSERT INTO docs_fts_uni(docs_fts_uni, rowid, title, authors, keywords, journal, body)
        VALUES('delete', old.rowid, old.title, old.authors, old.keywords, old.journal, old.body);
    INSERT INTO docs_fts_uni(rowid, title, authors, keywords, journal, body)
        VALUES (new.rowid, new.title, new.authors, new.keywords, new.journal, new.body);
    INSERT INTO docs_fts_tri(docs_fts_tri, rowid, title, authors, keywords, journal, body)
        VALUES('delete', old.rowid, old.title, old.authors, old.keywords, old.journal, old.body);
    INSERT INTO docs_fts_tri(rowid, title, authors, keywords, journal, body)
        VALUES (new.rowid, new.title, new.authors, new.keywords, new.journal, new.body);
END;
"""

# Refuse to prune more than this share of the index in one run.
MASS_DELETE_RATIO = 0.05
MASS_DELETE_MIN = 50
EXIT_MASS_DELETE = 3


# --- Sidecar parsing --------------------------------------------------------
def parse_sidecar(path: Path) -> tuple[dict, str] | None:
    """Parse a sidecar .txt file. Returns (header_dict, body) or None on error.

    Sidecar layout:
      # key: value
      # key2: value2
      ...
      #                <-- bare hash line marks end of header
      <body text>
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            header: dict[str, str] = {}
            body_lines: list[str] = []
            in_body = False
            for line in f:
                if in_body:
                    body_lines.append(line)
                    continue
                if line == HEADER_END_MARKER or line.strip() == "#":
                    in_body = True
                    continue
                if line.startswith("# ") and ":" in line:
                    k, _, v = line[2:].partition(":")
                    header[k.strip()] = v.strip()
                else:
                    # Unrecognized line in header → assume header is done
                    body_lines.append(line)
                    in_body = True
            body = "".join(body_lines).strip()
            if MAX_BODY_CHARS and len(body) > MAX_BODY_CHARS:
                body = body[:MAX_BODY_CHARS]
            return header, body
    except OSError as e:
        print(f"[warn] cannot read {path}: {e}", file=sys.stderr)
        return None


def iter_sidecars(root: Path):
    """Yield Path objects for every sidecar .txt under data/ocr_text/."""
    if not root.exists():
        return
    for sub in sorted(root.iterdir()):
        if sub.is_dir():
            for f in sorted(sub.iterdir()):
                if f.suffix == ".txt":
                    yield f


# --- Catalog metadata lookup ------------------------------------------------
def load_catalog_metadata(con_cat: sqlite3.Connection) -> dict[str, dict]:
    """Fetch metadata from catalog.sqlite, keyed by drive_id."""
    cur = con_cat.execute(
        """
        SELECT drive_id, relpath, folder, filename, title, authors, year,
               publisher, journal, keywords, size
        FROM documents
        WHERE is_deleted = 0 AND drive_id IS NOT NULL AND drive_id != ''
        """
    )
    out: dict[str, dict] = {}
    for row in cur:
        out[row[0]] = {
            "drive_id": row[0],
            "relpath": row[1],
            "folder": row[2],
            "filename": row[3],
            "title": row[4],
            "authors": row[5],
            "year": row[6],
            "publisher": row[7],
            "journal": row[8],
            "keywords": row[9],
            "size_mb": round((row[10] or 0) / 1e6, 2),
        }
    return out


# --- Build / incremental ----------------------------------------------------
def open_search_db(rebuild: bool = False) -> sqlite3.Connection:
    if rebuild and SEARCH_DB.exists():
        print(f"[rebuild] removing {SEARCH_DB.name}")
        SEARCH_DB.unlink()
        # Also remove WAL/SHM if present
        for suffix in ("-wal", "-shm"):
            p = SEARCH_DB.with_name(SEARCH_DB.name + suffix)
            if p.exists():
                p.unlink()
    con = sqlite3.connect(str(SEARCH_DB))
    con.executescript(SCHEMA_SQL)
    # (Re)create the update trigger; older databases have one that fires on
    # every column.
    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='docs_au'"
    ).fetchone()
    if row is None or "UPDATE OF" not in (row[0] or ""):
        con.execute("DROP TRIGGER IF EXISTS docs_au")
        con.executescript(UPDATE_TRIGGER_SQL)
    con.commit()
    return con


def existing_drive_ids(con: sqlite3.Connection) -> set[str]:
    cur = con.execute("SELECT drive_id FROM docs")
    return {row[0] for row in cur}


def load_deleted_ids(con_cat: sqlite3.Connection) -> set[str]:
    """drive_ids the catalog marks as deleted (file gone from Drive)."""
    cur = con_cat.execute(
        "SELECT drive_id FROM documents "
        "WHERE is_deleted = 1 AND drive_id IS NOT NULL AND drive_id != ''"
    )
    return {row[0] for row in cur}


def plan_sync(con: sqlite3.Connection, meta: dict[str, dict],
              deleted_ids: set[str]) -> tuple[list[tuple], list[str]]:
    """Compare the index with the catalog.

    Returns (moves, prune): `moves` are (relpath, folder, filename, drive_id)
    for docs whose location changed; `prune` are drive_ids to drop because
    the catalog marks them deleted.
    """
    moves: list[tuple] = []
    prune: list[str] = []
    for drive_id, relpath, folder, filename in con.execute(
        "SELECT drive_id, relpath, folder, filename FROM docs"
    ):
        m = meta.get(drive_id)
        if m is None:
            if drive_id in deleted_ids:
                prune.append(drive_id)
            continue
        want = (nfc(m.get("relpath")) or "", nfc(m.get("folder")) or "",
                nfc(m.get("filename")) or "")
        if want != (relpath or "", folder or "", filename or ""):
            moves.append((*want, drive_id))
    return moves, prune


def upsert_doc(con: sqlite3.Connection, doc: dict) -> None:
    """Insert or update a single doc row. Triggers will sync the FTS tables.

    A real UPSERT rather than INSERT OR REPLACE: REPLACE deletes the old row
    without firing the delete trigger, which leaves the old body's tokens
    behind in both FTS indexes.
    """
    con.execute(
        """
        INSERT INTO docs
          (drive_id, relpath, folder, filename, title, authors, year,
           publisher, journal, keywords, lang, size_mb, body, body_chars, indexed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(drive_id) DO UPDATE SET
            relpath=excluded.relpath, folder=excluded.folder,
            filename=excluded.filename, title=excluded.title,
            authors=excluded.authors, year=excluded.year,
            publisher=excluded.publisher, journal=excluded.journal,
            keywords=excluded.keywords, lang=excluded.lang,
            size_mb=excluded.size_mb, body=excluded.body,
            body_chars=excluded.body_chars, indexed_at=excluded.indexed_at
        """,
        (
            doc["drive_id"],
            doc.get("relpath", ""),
            doc.get("folder", ""),
            doc.get("filename", ""),
            doc.get("title"),
            doc.get("authors"),
            doc.get("year"),
            doc.get("publisher"),
            doc.get("journal"),
            doc.get("keywords"),
            doc.get("lang"),
            doc.get("size_mb"),
            doc.get("body"),
            len(doc.get("body") or ""),
            int(time.time()),
        ),
    )


def build(incremental: bool = True, rebuild: bool = False,
          refresh_ids: set | None = None, dry_run: bool = False,
          allow_mass_delete: bool = False) -> int:
    """Build or update search.sqlite. Returns a process exit code."""
    started = time.time()
    print(f"[start] mode={'rebuild' if rebuild else ('incremental' if incremental else 'full')}"
          f"{' (dry-run)' if dry_run else ''}")

    if dry_run:
        if SEARCH_DB.exists() and not rebuild:
            con_search = sqlite3.connect(f"file:{SEARCH_DB}?mode=ro", uri=True)
        else:
            con_search = sqlite3.connect(":memory:")
            con_search.execute(
                "CREATE TABLE docs (drive_id TEXT, relpath TEXT, folder TEXT, filename TEXT)")
    else:
        con_search = open_search_db(rebuild=rebuild)
    con_catalog = sqlite3.connect(f"file:{CATALOG_DB}?mode=ro", uri=True)

    print(f"[catalog] loading metadata from {CATALOG_DB.name}…")
    meta = load_catalog_metadata(con_catalog)
    deleted_ids = load_deleted_ids(con_catalog)
    print(f"[catalog] loaded {len(meta):,} documents "
          f"({len(deleted_ids):,} marked deleted)")

    indexed_ids = existing_drive_ids(con_search)
    skip_ids = set(indexed_ids) if incremental and not rebuild else set()
    if refresh_ids:
        n_before = len(skip_ids)
        skip_ids -= refresh_ids
        print(f"[refresh-ids] {n_before - len(skip_ids):,} docs will be force-refreshed")
    if skip_ids:
        print(f"[incremental] {len(skip_ids):,} docs already in search.sqlite, will skip")

    sidecars = list(iter_sidecars(OCR_TEXT_DIR))
    print(f"[scan] found {len(sidecars):,} sidecar files")

    # --- Reconcile the existing index with the catalog (moves / deletions) --
    moves, prune = plan_sync(con_search, meta, deleted_ids)
    print(f"[sync] {len(moves):,} docs moved/renamed, "
          f"{len(prune):,} docs deleted from the catalog")
    threshold = max(MASS_DELETE_MIN, int(len(indexed_ids) * MASS_DELETE_RATIO))
    if len(prune) > threshold and not allow_mass_delete:
        print(f"[abort] 색인된 {len(indexed_ids):,}건 중 {len(prune):,}건을 지우려 합니다 "
              f"(허용 한도 {threshold:,}건). 아무것도 바꾸지 않았습니다. "
              "catalog.sqlite가 올바르게 재색인됐는지 확인하세요. "
              "(의도한 경우 --allow-mass-delete)", file=sys.stderr)
        return EXIT_MASS_DELETE

    if dry_run:
        n_new = sum(1 for p in sidecars
                    if p.stem not in skip_ids and p.stem not in deleted_ids)
        print(f"\n[dry-run] would add/refresh {n_new:,}, update paths of "
              f"{len(moves):,}, remove {len(prune):,}. Nothing was changed.")
        return 0

    if moves:
        con_search.executemany(
            "UPDATE docs SET relpath = ?, folder = ?, filename = ? WHERE drive_id = ?",
            moves,
        )
    if prune:
        con_search.executemany(
            "DELETE FROM docs WHERE drive_id = ?", [(d,) for d in prune])
    con_search.commit()

    n_added = 0
    n_skipped = 0
    n_no_meta = 0
    n_bad = 0
    n_deleted_skipped = 0

    con_search.execute("BEGIN")
    for i, side_path in enumerate(sidecars, 1):
        # drive_id from filename (e.g. 1xyz...abc.txt → 1xyz...abc)
        drive_id = side_path.stem
        if drive_id in skip_ids:
            n_skipped += 1
            continue
        if drive_id in deleted_ids:
            # File is gone from Drive; its link would be dead.
            n_deleted_skipped += 1
            continue

        parsed = parse_sidecar(side_path)
        if parsed is None:
            n_bad += 1
            continue
        header, body = parsed

        # Prefer catalog metadata; fall back to sidecar header.
        m = meta.get(drive_id)
        if m is None:
            n_no_meta += 1
            # Still index using sidecar header if catalog row missing
            m = {
                "drive_id": drive_id,
                "relpath": header.get("relpath", ""),
                "folder": header.get("folder", ""),
                "filename": header.get("filename", ""),
                "title": header.get("title") or None,
                "authors": header.get("authors") or None,
                "year": int(header["year"]) if header.get("year", "").isdigit() else None,
                "publisher": header.get("publisher") or None,
                "journal": header.get("journal") or None,
                "keywords": header.get("keywords") or None,
                "size_mb": None,
            }

        doc = {
            **m,
            "title": nfc(m.get("title")),
            "authors": nfc(m.get("authors")),
            "publisher": nfc(m.get("publisher")),
            "journal": nfc(m.get("journal")),
            "keywords": nfc(m.get("keywords")),
            "filename": nfc(m.get("filename")),
            "relpath": nfc(m.get("relpath")),
            "folder": nfc(m.get("folder")),
            "lang": header.get("lang_detected") or header.get("lang") or None,
            "body": nfc(body) or "",
        }

        upsert_doc(con_search, doc)
        n_added += 1

        if i % 500 == 0:
            con_search.commit()
            con_search.execute("BEGIN")
            elapsed = time.time() - started
            rate = i / elapsed if elapsed > 0 else 0
            print(f"  [{i:>5}/{len(sidecars)}] +{n_added} added, "
                  f"{n_skipped} skipped, {rate:.0f}/s")

    con_search.commit()
    con_catalog.close()

    # Optimize FTS for query performance after a big bulk load
    if n_added > 100:
        print("[optimize] running FTS5 optimize on docs_fts_uni…")
        con_search.execute("INSERT INTO docs_fts_uni(docs_fts_uni) VALUES('optimize')")
        print("[optimize] running FTS5 optimize on docs_fts_tri…")
        con_search.execute("INSERT INTO docs_fts_tri(docs_fts_tri) VALUES('optimize')")
        con_search.commit()

    elapsed = time.time() - started
    print(f"\n[done] {n_added:,} added, {n_skipped:,} skipped, "
          f"{len(moves):,} paths updated, {len(prune):,} removed, "
          f"{n_deleted_skipped:,} deleted-in-catalog sidecars ignored, "
          f"{n_no_meta:,} without catalog meta, {n_bad:,} bad — in {elapsed:.1f}s")
    return 0


# --- Status / Query helpers -------------------------------------------------
def cmd_status() -> int:
    if not SEARCH_DB.exists():
        print(f"[status] {SEARCH_DB.name} does not exist yet")
        return 0
    con = sqlite3.connect(f"file:{SEARCH_DB}?mode=ro", uri=True)
    n_docs = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    n_with_body = con.execute(
        "SELECT COUNT(*) FROM docs WHERE body_chars > 0"
    ).fetchone()[0]
    total_chars = con.execute("SELECT COALESCE(SUM(body_chars), 0) FROM docs").fetchone()[0]
    by_folder = con.execute(
        "SELECT folder, COUNT(*) FROM docs GROUP BY folder ORDER BY 2 DESC"
    ).fetchall()
    print(f"docs:           {n_docs:,}")
    print(f"with body:      {n_with_body:,}")
    print(f"total chars:    {total_chars:,}")
    print(f"file size:      {SEARCH_DB.stat().st_size / 1e6:.1f} MB")
    print("\nby folder:")
    for folder, n in by_folder:
        print(f"  {n:>6}  {folder}")
    return 0


def cmd_query(q: str, limit: int = 5) -> int:
    """Quick sanity check: query both FTS tables and show top hits."""
    if not SEARCH_DB.exists():
        print("[error] search.sqlite does not exist; run --rebuild or --incremental first")
        return 2
    con = sqlite3.connect(f"file:{SEARCH_DB}?mode=ro", uri=True)
    for table in ("docs_fts_uni", "docs_fts_tri"):
        print(f"\n=== {table} ===")
        try:
            rows = con.execute(
                f"""
                SELECT
                    d.drive_id, d.title, d.folder,
                    bm25({table}) AS score,
                    snippet({table}, 4, '«', '»', '…', 12) AS snip
                FROM {table}
                JOIN docs d ON d.rowid = {table}.rowid
                WHERE {table} MATCH ?
                ORDER BY score
                LIMIT ?
                """,
                (q, limit),
            ).fetchall()
        except sqlite3.OperationalError as e:
            print(f"  [error] {e}")
            continue
        if not rows:
            print("  (no matches)")
        for drive_id, title, folder, score, snip in rows:
            print(f"  [{score:.2f}] {title}")
            print(f"         📁 {folder}")
            print(f"         💬 {snip}")
    return 0


# --- Main -------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--rebuild", action="store_true",
                   help="drop and recreate search.sqlite from scratch")
    g.add_argument("--incremental", action="store_true",
                   help="add only sidecars not already indexed (default)")
    g.add_argument("--status", action="store_true",
                   help="print index statistics and exit")
    g.add_argument("--query", metavar="Q",
                   help="run a sanity-check FTS query against both indexes")
    ap.add_argument("--limit", type=int, default=5,
                    help="rows for --query (default 5)")
    ap.add_argument("--refresh-ids", default=None, metavar="FILE",
                    help="file with drive_ids (one per line) to force-refresh "
                         "even if already indexed (implies incremental)")
    ap.add_argument("--dry-run", action="store_true",
                    help="change nothing; report how many docs would be added, "
                         "re-pathed and removed")
    ap.add_argument("--allow-mass-delete", action="store_true",
                    help="proceed even if more than 5%% of the index would be removed")
    args = ap.parse_args(argv)

    if args.status:
        return cmd_status()
    if args.query:
        return cmd_query(args.query, args.limit)

    # Default: incremental
    rebuild = args.rebuild
    incremental = args.incremental or (not rebuild)
    refresh_ids = None
    if args.refresh_ids:
        with open(args.refresh_ids, "r", encoding="utf-8") as f:
            refresh_ids = {line.strip() for line in f if line.strip()}
    return build(incremental=incremental, rebuild=rebuild,
                 refresh_ids=refresh_ids, dry_run=args.dry_run,
                 allow_mass_delete=args.allow_mass_delete)


if __name__ == "__main__":
    sys.exit(main())
