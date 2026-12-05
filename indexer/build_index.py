#!/usr/bin/env python3
"""
HCBS Library incremental indexer.

Walks whitelisted folders under a Google Drive for Desktop mount, extracts
PDF text and metadata, and writes everything to data/catalog.sqlite.

Incremental: only processes files whose mtime/size differ from what's
already in the DB. Safe to re-run as often as you like.

Usage:
    python indexer/build_index.py                # uses indexer/config.yaml
    python indexer/build_index.py --config other.yaml
    python indexer/build_index.py --full         # force reprocess everything
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import multiprocessing as mp
import os
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional

import yaml
from tqdm import tqdm

import search_keys

# ---- PDF extraction (pdfminer primary, pypdf fallback) ----------------------

def _extract_worker(path_str: str, max_chars: int, q: "mp.Queue") -> None:
    """Run inside a child process so we can enforce a hard timeout."""
    text = ""
    meta: dict = {}
    try:
        from pdfminer.high_level import extract_text
        text = extract_text(path_str) or ""
    except Exception:
        try:
            from pypdf import PdfReader
            reader = PdfReader(path_str)
            parts = []
            for page in reader.pages:
                try:
                    parts.append(page.extract_text() or "")
                except Exception:
                    continue
            text = "\n".join(parts)
            if reader.metadata:
                meta = {
                    k.lstrip("/"): str(v)
                    for k, v in reader.metadata.items()
                    if v is not None
                }
        except Exception as e:
            q.put(("", {"_error": str(e)}))
            return
    if not meta:
        try:
            from pypdf import PdfReader
            reader = PdfReader(path_str)
            if reader.metadata:
                meta = {
                    k.lstrip("/"): str(v)
                    for k, v in reader.metadata.items()
                    if v is not None
                }
        except Exception:
            pass
    if len(text) > max_chars:
        text = text[:max_chars]
    q.put((text, meta))


def extract_pdf_text(path: Path, max_chars: int, timeout: int) -> tuple[str, dict]:
    """Return (body_text, embedded_metadata). Hard timeout via subprocess."""
    ctx = mp.get_context("spawn")
    q: mp.Queue = ctx.Queue()
    proc = ctx.Process(target=_extract_worker, args=(str(path), max_chars, q))
    proc.start()
    proc.join(timeout)
    if proc.is_alive():
        proc.terminate()
        proc.join(5)
        if proc.is_alive():
            proc.kill()
            proc.join(2)
        return "", {"_error": f"timeout after {timeout}s"}
    try:
        return q.get_nowait()
    except Exception:
        return "", {"_error": "no result"}


# ---- Metadata heuristics ----------------------------------------------------

YEAR_RE = re.compile(r"\b(1[89]\d{2}|20\d{2})\b")


def guess_metadata(filename: str, body: str, embedded: dict) -> dict:
    """Best-effort title/authors/year extraction."""
    title = embedded.get("Title") or ""
    authors = embedded.get("Author") or ""
    year = None

    if not title:
        # First non-empty line of body, truncated
        for line in (body or "").splitlines():
            line = line.strip()
            if len(line) >= 8 and not line.isdigit():
                title = line[:200]
                break
    if not title:
        title = Path(filename).stem

    # Year: embedded CreationDate or first 4-digit year in filename or first page
    create = embedded.get("CreationDate", "") or embedded.get("ModDate", "")
    m = YEAR_RE.search(create) or YEAR_RE.search(filename) or YEAR_RE.search(
        (body or "")[:2000]
    )
    if m:
        try:
            year = int(m.group(1))
        except ValueError:
            year = None

    return {
        "title": title.strip(),
        "authors": authors.strip(),
        "year": year,
    }


# ---- Drive file ID extraction ----------------------------------------------

def get_drive_file_id(path: Path) -> str | None:
    """Read Google Drive for Desktop's extended attribute for the file ID.

    Drive for Desktop on macOS stores the Drive file ID as an xattr. The
    attribute name has varied across versions; try the known ones.
    """
    candidates = [
        "user.drive.id",
        "com.google.drivefs.item-id#S",
        "com.google.drivefs.item-id",
    ]
    for attr in candidates:
        try:
            out = subprocess.run(
                ["xattr", "-p", attr, str(path)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if out.returncode == 0 and out.stdout.strip():
                val = out.stdout.strip()
                # Some variants return binary-escaped bytes; strip non-printables
                val = re.sub(r"[^A-Za-z0-9_\-]", "", val)
                if val:
                    return val
        except Exception:
            continue
    return None


# ---- DB schema --------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id          TEXT PRIMARY KEY,  -- drive file ID, or 'path:<sha>' fallback
    drive_id    TEXT,              -- real drive ID if available
    path        TEXT NOT NULL,
    filename    TEXT NOT NULL,
    folder      TEXT NOT NULL,     -- top-level include folder
    relpath     TEXT NOT NULL,     -- path relative to drive_root
    title       TEXT,
    authors     TEXT,
    year        INTEGER,
    size        INTEGER,
    mtime       INTEGER,
    indexed_at  INTEGER,
    is_deleted  INTEGER DEFAULT 0,
    body        TEXT,                -- extracted full text (truncated)
    body_lower  TEXT,                -- lowercased copy for case-insensitive LIKE
    publisher   TEXT,
    place       TEXT,                -- publisher location
    journal     TEXT,                -- journal / container title
    keywords    TEXT,
    kind        TEXT,                -- pdf / doc / hwp / txt / image-folder / audio-folder / web-folder
    item_count  INTEGER,             -- *-folder: number of images / audio files / pages
    name_author TEXT,                -- parsed from the filename (trusted)
    name_year   INTEGER,
    name_title  TEXT,
    search_path TEXT,                -- folded folder path, for search
    search_extra TEXT,               -- alternate spellings: loose romanisation, hanja readings
    verified    INTEGER DEFAULT 0,   -- 1: name_* come from data/authority/overrides.tsv
    note        TEXT,                -- curator's note from overrides.tsv
    topics      TEXT                 -- "grp:count,…": alias groups the body mentions often (data/doc_topics.tsv)
);

-- data/authority/aliases.tsv: the spellings of one person/text/school share a
-- grp. shown = 0 marks a derived Korean reading that is matched but not listed.
CREATE TABLE IF NOT EXISTS aliases (
    grp   INTEGER NOT NULL,
    kind  TEXT,
    form  TEXT NOT NULL,
    shown INTEGER DEFAULT 1
);

-- Readings for the hanja that occur in the catalog, so the browser can turn
-- a query's hanja into the same form as search_extra (仏 = 佛 = 불).
CREATE TABLE IF NOT EXISTS hanja_readings (
    ch      TEXT PRIMARY KEY,
    reading TEXT NOT NULL
);


CREATE TABLE IF NOT EXISTS build_log (
    started_at INTEGER,
    finished_at INTEGER,
    new_count INTEGER,
    updated_count INTEGER,
    deleted_count INTEGER,
    skipped_count INTEGER,
    error_count INTEGER,
    duration_sec REAL
);
"""


def open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")       # crash-safe writes
    conn.executescript(SCHEMA)
    # Nothing looks documents up by these (the browser and the indexer read
    # the table whole); they were a quarter of the file every visitor downloads.
    for idx in ("idx_documents_folder", "idx_documents_year", "idx_documents_path"):
        conn.execute(f"DROP INDEX IF EXISTS {idx}")
    # Migrate: add columns if they don't exist yet (for existing DBs)
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
    for col, ctype in [("publisher", "TEXT"), ("place", "TEXT"),
                       ("journal", "TEXT"), ("keywords", "TEXT"),
                       ("kind", "TEXT"), ("item_count", "INTEGER"),
                       ("name_author", "TEXT"), ("name_year", "INTEGER"),
                       ("name_title", "TEXT"), ("search_path", "TEXT"),
                       ("search_extra", "TEXT"),
                       ("verified", "INTEGER DEFAULT 0"), ("note", "TEXT"),
                       ("topics", "TEXT")]:
        if col not in existing_cols:
            conn.execute(f"ALTER TABLE documents ADD COLUMN {col} {ctype}")
    conn.commit()
    return conn


# ---- Sidecar reader (consumes ocr_agent output) ----------------------------

def read_sidecar(text_root: Path, drive_id: str, max_body_chars: int) -> Optional[dict]:
    """
    Read an OCR agent sidecar at data/ocr_text/<bb>/<drive_id>.txt and return a
    dict {title, authors, year, body, status, engine, pages, doi}, or None if
    the sidecar does not exist.

    Sidecar format:
        # drive_id: ...
        # title: ...
        # authors: ...
        # year: ...
        # ...other header lines...
        #
        <body text...>
    """
    if not drive_id:
        return None
    sidecar = text_root / drive_id[:2] / f"{drive_id}.txt"
    if not sidecar.exists():
        return None
    header: dict[str, str] = {}
    body_lines: list[str] = []
    in_header = True
    try:
        with sidecar.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if in_header:
                    if line.startswith("# ") and ": " in line:
                        k, v = line[2:].rstrip("\n").split(": ", 1)
                        header[k.strip()] = v.strip()
                        continue
                    if line.startswith("#"):
                        # Blank "#" separator → end of header
                        in_header = False
                        continue
                    in_header = False  # body line without preceding "#"
                    body_lines.append(line)
                else:
                    body_lines.append(line)
    except Exception:
        return None

    body = "".join(body_lines)
    if max_body_chars and len(body) > max_body_chars:
        body = body[:max_body_chars]

    year_str = header.get("year", "")
    try:
        year = int(year_str) if year_str else None
    except ValueError:
        year = None

    pages_str = header.get("pages", "")
    try:
        pages = int(pages_str) if pages_str else None
    except ValueError:
        pages = None

    return {
        "title": header.get("title", "") or None,
        "authors": header.get("authors", "") or None,
        "year": year,
        "body": body,
        "status": header.get("status", ""),
        "engine": header.get("engine", ""),
        "pages": pages,
        "doi": header.get("doi", ""),
        "publisher": header.get("publisher", ""),
        "place": header.get("place", ""),
        "journal": header.get("journal", ""),
        "keywords": header.get("keywords", ""),
    }


# ---- Walking ---------------------------------------------------------------

@dataclass
class FileJob:
    path: Path
    relpath: str
    folder: str   # top-level include folder
    size: int
    mtime: int


def resolve_include_folders(cfg: dict) -> list[tuple[str, str]]:
    """Folders to index, as (path relative to drive_root, display label).

    `library_root` names one folder whose direct subfolders are all indexed;
    their label is the bare subfolder name, so adding a folder to the library
    needs no config change. `include_folders` entries are indexed as well,
    labelled by the path as written.
    """
    drive_root = Path(cfg.get("drive_root") or "")
    excludes = cfg.get("exclude_patterns") or []
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    lib = str(cfg.get("library_root") or "").strip("/")
    if lib:
        try:
            names = sorted(os.listdir(drive_root / lib))
        except OSError:
            names = []
        for name in names:
            if name.startswith(".") or any(fnmatch.fnmatch(name, pat) for pat in excludes):
                continue
            if (drive_root / lib / name).is_dir():
                out.append((f"{lib}/{name}", name))
                seen.add(_nfc(f"{lib}/{name}"))

    for folder in cfg.get("include_folders") or []:
        if _nfc(folder) not in seen:
            out.append((folder, folder))
            seen.add(_nfc(folder))
    return out


def iter_files(cfg: dict) -> Iterator[FileJob]:
    drive_root = Path(cfg["drive_root"])
    exts = {e.lower() for e in cfg.get("file_extensions", [".pdf"])}
    excludes = cfg.get("exclude_patterns", [])

    def is_excluded(name: str) -> bool:
        return any(fnmatch.fnmatch(name, pat) for pat in excludes)

    for folder, label in resolve_include_folders(cfg):
        root = drive_root / folder
        if not root.exists():
            print(f"[warn] include folder missing: {root}", file=sys.stderr)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            # Prune excluded dirs in place
            dirnames[:] = [d for d in dirnames if not is_excluded(d)]
            for fn in filenames:
                if is_excluded(fn):
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if ext not in exts:
                    continue
                p = Path(dirpath) / fn
                try:
                    st = p.stat()
                except OSError:
                    continue
                yield FileJob(
                    path=p,
                    relpath=str(p.relative_to(drive_root)),
                    folder=label,
                    size=st.st_size,
                    mtime=int(st.st_mtime),
                )


# ---- Image folders ----------------------------------------------------------

def iter_bundle_folders(cfg: dict) -> Iterator[tuple[FileJob, int, str, str]]:
    """Folders that are a document in themselves → (job, item count, kind,
    names of the subfolders it covers, so those stay searchable).

    image-folder  scanned manuscripts and facsimiles kept as page images: a
                  folder with at least IMAGE_FOLDER_MIN images and no file of
                  an indexed type.
    audio-folder, web-folder
                  course audio, saved web sites. The bundle is the highest
                  folder that itself holds such a file; its count covers the
                  folders below it. It needs MEDIA_FOLDER_MIN files and must
                  not be outnumbered by indexed documents (a few saved pages
                  beside a shelf of PDFs are not a web site).
                  Sibling bundles are merged into their parent (CD1, CD2, CD3
                  → the course), except into a folder named in
                  bundle_category_folders (Audio, Casual: shelves of
                  unrelated courses).
    Image folders inside a web bundle are that site's pictures, not documents.
    """
    drive_root = Path(cfg["drive_root"])
    exts = {e.lower() for e in cfg.get("file_extensions", [".pdf"])}
    excludes = cfg.get("exclude_patterns", [])
    media = search_keys.MEDIA_EXTS
    categories = set(cfg.get("bundle_category_folders") or [])

    def is_excluded(name: str) -> bool:
        return any(fnmatch.fnmatch(name, pat) for pat in excludes)

    def job_for(p: Path, label: str, count: int) -> Optional[FileJob]:
        try:
            mtime = int(p.stat().st_mtime)
        except OSError:
            return None
        return FileJob(path=p, relpath=str(p.relative_to(drive_root)),
                       folder=label, size=count, mtime=mtime)

    for folder, label in resolve_include_folders(cfg):
        root = drive_root / folder
        if not root.exists():
            continue
        # One walk: what each folder holds directly.
        direct: dict[str, dict[str, int]] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not is_excluded(d)]
            c = {"image": 0, "doc": 0, **{k: 0 for k in media}}
            for fn in filenames:
                if is_excluded(fn):
                    continue
                ext = os.path.splitext(fn)[1].lower()
                if ext in exts:
                    c["doc"] += 1
                elif ext in search_keys.IMAGE_EXTS:
                    c["image"] += 1
                else:
                    for kind, kexts in media.items():
                        if ext in kexts:
                            c[kind] += 1
            direct[dirpath] = c
        # Totals including subfolders (children come after parents in the walk).
        total = {d: dict(c) for d, c in direct.items()}
        for d in sorted(direct, key=len, reverse=True):
            parent = os.path.dirname(d)
            if parent in total:
                for k, n in total[d].items():
                    total[parent][k] += n

        claimed: dict[str, list[str]] = {k: [] for k in media}
        for d in sorted(direct):
            for kind in media:
                if not direct[d][kind]:
                    continue
                if any(d.startswith(r + os.sep) for r in claimed[kind]):
                    continue
                n = total[d][kind]
                if n < search_keys.MEDIA_FOLDER_MIN or n < total[d]["doc"]:
                    continue
                claimed[kind].append(d)
        for kind in media:
            # Merge siblings upward until nothing changes.
            while True:
                by_parent: dict[str, list[str]] = {}
                for d in claimed[kind]:
                    by_parent.setdefault(os.path.dirname(d), []).append(d)
                target = next(
                    (p for p, ch in sorted(by_parent.items())
                     if len(ch) >= 2 and p in total and p != str(root)
                     and os.path.basename(p) not in categories
                     and total[p][kind] >= total[p]["doc"]), None)
                if target is None:
                    break
                claimed[kind] = [d for d in claimed[kind]
                                 if not d.startswith(target + os.sep)] + [target]
            for d in sorted(claimed[kind]):
                job = job_for(Path(d), label, total[d][kind])
                if job:
                    inner = sorted({part for sub, c in direct.items()
                                    if c[kind] and sub.startswith(d + os.sep)
                                    for part in sub[len(d) + 1:].split(os.sep)})
                    yield job, total[d][kind], kind, " / ".join(inner)
        for d in sorted(direct):
            c = direct[d]
            if c["doc"] or c["image"] < search_keys.IMAGE_FOLDER_MIN:
                continue
            if any(d == r or d.startswith(r + os.sep) for r in claimed["web-folder"]):
                continue
            job = job_for(Path(d), label, c["image"])
            if job:
                yield job, c["image"], "image-folder", ""


def upsert_bundle_folder(conn: sqlite3.Connection, key: str, drive_id: str | None,
                         job: FileJob, images: int, kind: str = "image-folder",
                         inner: str = "") -> None:
    conn.execute(
        """
        INSERT INTO documents
            (id, drive_id, path, filename, folder, relpath, title, authors, year,
             size, mtime, indexed_at, is_deleted, body, body_lower,
             kind, item_count, keywords)
        VALUES (?, ?, ?, ?, ?, ?, ?, '', NULL, ?, ?, ?, 0, '', '', ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            drive_id=excluded.drive_id, path=excluded.path,
            filename=excluded.filename, folder=excluded.folder,
            relpath=excluded.relpath, title=excluded.title,
            size=excluded.size, mtime=excluded.mtime,
            indexed_at=excluded.indexed_at, is_deleted=0,
            kind=excluded.kind, item_count=excluded.item_count,
            keywords=excluded.keywords
        """,
        (key, drive_id, str(job.path), _nfc(job.path.name), _nfc(job.folder),
         _nfc(job.relpath), _nfc(job.path.name), images, job.mtime,
         int(time.time()), kind, images, _nfc(inner)),
    )


AUTHORITY_DIR = Path(__file__).resolve().parent.parent / "data" / "authority"


def refresh_derived(conn: sqlite3.Connection,
                    authority_dir: Optional[Path] = None) -> dict:
    """Recompute the columns that depend only on a document's name and
    location: kind, parsed filename, search keys. Cheap, so it runs over
    every active row on each build rather than being threaded through the
    insert/move paths.

    Also merges the hand-kept files in data/authority/: overrides.tsv
    (verified title/author/year for a document) and aliases.tsv, and the
    body topic tags in data/doc_topics.tsv (written by build_topics.py)."""
    authority_dir = authority_dir or AUTHORITY_DIR
    overrides = search_keys.load_overrides(authority_dir / "overrides.tsv")
    aliases = search_keys.load_aliases(authority_dir / "aliases.tsv")
    used: set[str] = set()
    rows = conn.execute(
        "SELECT id, filename, relpath, folder, kind, keywords FROM documents "
        "WHERE is_deleted = 0"
    ).fetchall()
    chars: set[str] = set()
    for doc_id, filename, relpath, folder, kind, keywords in rows:
        filename, relpath, folder = filename or "", relpath or "", folder or ""
        if kind in search_keys.FOLDER_KINDS:
            # A bundle's keywords are the subfolders merged into it.
            name = (filename + " " + (keywords or "")).strip()
            # The folder itself is the document: its own name is the title,
            # the path key covers the folders above it.
            parsed = {"author": "", "year": None, "title": ""}
        else:
            kind = search_keys.kind_of(filename)
            name = search_keys.strip_ext(filename)
            parsed = search_keys.parse_filename(filename)
        ov = overrides.get(doc_id)
        note = ""
        if ov:
            used.add(doc_id)
            parsed = {"author": ov["authors"] or parsed["author"],
                      "year": ov["year"] or parsed["year"],
                      "title": ov["title"] or parsed["title"]}
            note = ov["note"]
            # The verified text is searched like the filename itself.
            name = " ".join(x for x in (name, ov["title"], ov["authors"], note) if x)
        chars |= search_keys.hanja_chars(name + " " + relpath)
        conn.execute(
            "UPDATE documents SET kind = ?, name_author = ?, name_year = ?, "
            "name_title = ?, search_path = ?, search_extra = ?, verified = ?, "
            "note = ? WHERE id = ?",
            (kind, parsed["author"], parsed["year"], parsed["title"],
             search_keys.path_key(relpath, folder),
             search_keys.extra_key(name, relpath, folder),
             1 if ov else 0, note, doc_id),
        )
    for missing in sorted(set(overrides) - used):
        print(f"[warn] overrides.tsv: 카탈로그에 없는 id {missing}", file=sys.stderr)

    conn.execute("DELETE FROM aliases")
    alias_rows = []
    for grp, (akind, forms) in enumerate(aliases, 1):
        chars |= search_keys.hanja_chars(" ".join(forms))
        alias_rows += [(grp, akind, f, 1) for f in forms]
        alias_rows += [(grp, akind, f, 0) for f in search_keys.alias_hidden_forms(forms)]
    conn.executemany(
        "INSERT INTO aliases (grp, kind, form, shown) VALUES (?, ?, ?, ?)", alias_rows)

    # Body topic tags: stored by alias group number so the browser compares
    # small integers instead of scanning text. Tags whose alias line is gone
    # are dropped; the file names lines by their first spelling.
    grp_of = {forms[0]: grp for grp, (_k, forms) in enumerate(aliases, 1)}
    by_doc: dict[str, list[str]] = {}
    stale = 0
    try:
        with open(authority_dir.parent / "doc_topics.tsv", encoding="utf-8") as f:
            for line in f:
                cols = unicodedata.normalize("NFC", line.rstrip("\n")).split("\t")
                if len(cols) < 3 or cols[0] == "drive_id":
                    continue
                grp = grp_of.get(cols[1])
                if grp is None or not cols[2].isdigit():
                    stale += 1
                    continue
                by_doc.setdefault(cols[0], []).append(f"{grp}:{cols[2]}")
    except OSError:
        pass
    conn.execute("UPDATE documents SET topics = NULL WHERE topics IS NOT NULL")
    live = {r[0] for r in rows}
    conn.executemany(
        "UPDATE documents SET topics = ? WHERE id = ?",
        [(",".join(v), d) for d, v in by_doc.items() if d in live])
    tagged = sum(1 for d in by_doc if d in live)
    if stale:
        print(f"[warn] doc_topics.tsv: 별칭 사전에 없는 주제 {stale}줄 "
              "(build_topics.py --select-only 로 다시 만들 것)", file=sys.stderr)

    table = search_keys._hanja_table()
    conn.execute("DELETE FROM hanja_readings")
    conn.executemany(
        "INSERT INTO hanja_readings (ch, reading) VALUES (?, ?)",
        [(ch, table[ch]) for ch in sorted(chars) if ch in table])
    conn.commit()
    return {"documents": len(rows), "overrides": len(used),
            "alias_groups": len(aliases), "alias_forms": len(alias_rows),
            "topic_docs": tagged}


# ---- Main loop --------------------------------------------------------------

def doc_key(job: FileJob, drive_id: str | None) -> str:
    if drive_id:
        return drive_id
    # Fallback: stable key from path so rows survive between runs
    return f"path:{job.relpath}"


def _nfc(s: str | None) -> str | None:
    """Normalize to NFC — macOS/Google Drive uses NFD for filenames."""
    return unicodedata.normalize("NFC", s) if s else s


def upsert_document(
    conn: sqlite3.Connection,
    key: str,
    drive_id: str | None,
    job: FileJob,
    meta: dict,
    body: str,
) -> None:
    now = int(time.time())
    body = body or ""
    body_lower = body.lower()
    conn.execute(
        """
        INSERT INTO documents
            (id, drive_id, path, filename, folder, relpath,
             title, authors, year, size, mtime, indexed_at, is_deleted,
             body, body_lower,
             publisher, place, journal, keywords)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            drive_id=excluded.drive_id,
            path=excluded.path,
            filename=excluded.filename,
            folder=excluded.folder,
            relpath=excluded.relpath,
            title=excluded.title,
            authors=excluded.authors,
            year=excluded.year,
            size=excluded.size,
            mtime=excluded.mtime,
            indexed_at=excluded.indexed_at,
            is_deleted=0,
            body=excluded.body,
            body_lower=excluded.body_lower,
            publisher=excluded.publisher,
            place=excluded.place,
            journal=excluded.journal,
            keywords=excluded.keywords
        """,
        (
            key,
            drive_id,
            str(job.path),
            _nfc(job.path.name),
            _nfc(job.folder),
            _nfc(job.relpath),
            _nfc(meta.get("title")),
            _nfc(meta.get("authors")),
            meta.get("year"),
            job.size,
            job.mtime,
            now,
            body,
            body_lower,
            _nfc(meta.get("publisher", "")),
            _nfc(meta.get("place", "")),
            _nfc(meta.get("journal", "")),
            _nfc(meta.get("keywords", "")),
        ),
    )


def update_location(conn: sqlite3.Connection, key: str, job: FileJob) -> None:
    """Moved/renamed file whose content is unchanged: refresh only the path
    columns, keeping title/authors/body as they are."""
    conn.execute(
        "UPDATE documents SET path = ?, filename = ?, folder = ?, relpath = ?, "
        "indexed_at = ? WHERE id = ?",
        (
            str(job.path),
            _nfc(job.path.name),
            _nfc(job.folder),
            _nfc(job.relpath),
            int(time.time()),
            key,
        ),
    )


# Soft-delete guard: refuse to mark more than this share of the active
# catalog as deleted in one run (a renamed include folder or an unmounted
# Drive otherwise wipes the whole catalog).
MASS_DELETE_RATIO = 0.05
MASS_DELETE_MIN = 50

EXIT_MISSING_FOLDER = 2
EXIT_MASS_DELETE = 3


def check_folders(cfg: dict) -> list[str]:
    """Return human-readable problems with drive_root / include_folders."""
    problems: list[str] = []
    drive_root = Path(cfg.get("drive_root") or "")
    if not cfg.get("drive_root") or not drive_root.is_dir():
        problems.append(f"drive_root 없음: {drive_root}")
        return problems
    lib = str(cfg.get("library_root") or "").strip("/")
    if lib and not (drive_root / lib).is_dir():
        problems.append(f"library_root 없음: {drive_root / lib}")
    for folder in cfg.get("include_folders") or []:
        if not (drive_root / folder).is_dir():
            problems.append(f"include 폴더 없음: {drive_root / folder}")
    if not problems and not resolve_include_folders(cfg):
        problems.append(
            "색인할 폴더가 없음 (library_root 아래에 폴더가 없거나, "
            "library_root·include_folders 둘 다 비어 있음)")
    return problems


def write_plan(plan_path: Path, rows: list[tuple[str, str, str, str]]) -> None:
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    with plan_path.open("w", encoding="utf-8", newline="") as f:
        f.write("action\tdrive_id\told_relpath\tnew_relpath\n")
        for row in rows:
            f.write("\t".join(c.replace("\t", " ").replace("\n", " ") for c in row) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None, help="Path to config.yaml")
    ap.add_argument("--db", default=None, help="Override catalog.sqlite path")
    ap.add_argument("--full", action="store_true",
                    help="Force reprocess all files even if unchanged")
    ap.add_argument("--limit", type=int, default=0,
                    help="Stop after N files (debugging)")
    ap.add_argument("--no-body", action="store_true",
                    help="Strip body/body_lower (for public deployment)")
    ap.add_argument("--refresh-ids", default=None, metavar="FILE",
                    help="File with drive_ids (one per line) to force-refresh "
                         "from sidecars even if the PDF is unchanged")
    ap.add_argument("--dry-run", action="store_true",
                    help="Change nothing; report what would be moved/new/missing "
                         "and write the list to data/reindex_plan.tsv")
    ap.add_argument("--plan-out", default=None, metavar="FILE",
                    help="Where --dry-run writes its plan (default data/reindex_plan.tsv)")
    ap.add_argument("--allow-missing", action="store_true",
                    help="Proceed even if an include folder does not exist")
    ap.add_argument("--allow-mass-delete", action="store_true",
                    help="Proceed even if more than 5%% of the catalog would be "
                         "marked deleted")
    ap.add_argument("--derived-only", action="store_true",
                    help="Do not look at Drive: only recompute search keys and "
                         "re-read data/authority/ (aliases.tsv, overrides.tsv)")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="Print each file as it's processed")
    args = ap.parse_args(argv)

    here = Path(__file__).resolve().parent
    cfg_path = Path(args.config) if args.config else here / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    repo_root = here.parent
    db_path = Path(args.db) if args.db else repo_root / "data" / "catalog.sqlite"

    if args.derived_only:
        if not db_path.exists():
            print(f"[abort] {db_path} 가 없습니다.", file=sys.stderr)
            return 1
        conn = open_db(db_path)
        info = refresh_derived(conn)
        public = conn.execute("SELECT 1 FROM documents WHERE length(coalesce(body, '')) > 0 "
                              "LIMIT 1").fetchone() is None
        if public:      # a catalog built with --no-body stays free of local paths
            conn.execute("UPDATE documents SET path = '' WHERE path <> ''")
            conn.commit()
        conn.execute("VACUUM")
        conn.close()
        print(json.dumps({"db": str(db_path), **info}, indent=2, ensure_ascii=False))
        return 0

    # Refuse to run against a missing Drive mount / renamed include folder:
    # everything under it would otherwise be soft-deleted below.
    problems = check_folders(cfg)
    if problems:
        for p in problems:
            print(f"[error] {p}", file=sys.stderr)
        if not args.allow_missing or not Path(cfg.get("drive_root") or "").is_dir():
            print("[abort] 색인 대상 폴더를 찾을 수 없어 중단합니다. Drive 마운트와 "
                  "config.yaml의 drive_root/include_folders를 확인하세요. "
                  "(의도한 경우 --allow-missing)", file=sys.stderr)
            return EXIT_MISSING_FOLDER

    if args.dry_run:
        if db_path.exists():
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        else:
            conn = sqlite3.connect(":memory:")
            conn.executescript(SCHEMA)
    else:
        conn = open_db(db_path)

    # Load existing state: key -> (mtime, size, is_deleted, body_len, relpath, folder)
    existing: dict[str, tuple[int, int, int, int, str, str]] = {
        row[0]: (row[1] or 0, row[2] or 0, row[3] or 0, row[4] or 0,
                 row[5] or "", row[6] or "")
        for row in conn.execute(
            "SELECT id, mtime, size, is_deleted, length(coalesce(body,'')), "
            "relpath, folder FROM documents"
        )
    }

    refresh_ids: set[str] = set()
    if args.refresh_ids:
        with open(args.refresh_ids, "r", encoding="utf-8") as f:
            refresh_ids = {line.strip() for line in f if line.strip()}
        print(f"[refresh-ids] {len(refresh_ids):,} drive_ids will be force-refreshed")

    seen_keys: set[str] = set()
    # "moved" counts every existing document whose relpath changed, whether
    # or not its content was also re-read ("updated").
    stats = {
        "new": 0, "updated": 0, "moved": 0, "skipped": 0, "errors": 0,
        "with_sidecar": 0, "without_sidecar": 0,
    }
    plan_rows: list[tuple[str, str, str, str]] = []
    writes = 0
    started = time.time()
    max_body = int(cfg.get("max_body_chars", 1_000_000))

    # Sidecar root produced by ocr_agent.py — single source of body/metadata.
    ocr_cfg = cfg.get("ocr") or {}
    text_root = repo_root / ocr_cfg.get("text_root", "data/ocr_text")

    # Lazy iteration: don't materialize the whole list, especially important
    # for Drive for Desktop where directory listings stream on demand.
    job_iter = iter_files(cfg)
    if args.limit:
        def _take(it, n):
            for i, x in enumerate(it):
                if i >= n:
                    return
                yield x
        job_iter = _take(job_iter, args.limit)

    for job in tqdm(job_iter, desc="indexing", unit="file"):
        drive_id = get_drive_file_id(job.path)
        key = doc_key(job, drive_id)
        seen_keys.add(key)

        prev = existing.get(key)
        # If body is empty but a sidecar now exists, force re-process so
        # the OCR text gets merged into the catalog.
        sidecar_available = (
            drive_id is not None
            and (text_root / drive_id[:2] / f"{drive_id}.txt").exists()
        )
        unchanged = (
            prev is not None
            and prev[0] == job.mtime
            and prev[1] == job.size
            and prev[2] == 0
            and not args.full
            and not (prev[3] == 0 and sidecar_available)
            and not (drive_id is not None and drive_id in refresh_ids)
        )
        new_rel = _nfc(job.relpath) or ""
        # A changed folder label counts too (same path, library_root adopted).
        moved = prev is not None and prev[2] == 0 and (
            prev[4] != new_rel or prev[5] != (_nfc(job.folder) or ""))
        if moved:
            stats["moved"] += 1
            plan_rows.append(("moved", key, prev[4], new_rel))
        elif prev is None:
            plan_rows.append(("new", key, "", new_rel))

        if unchanged and not moved:
            stats["skipped"] += 1
            continue

        if args.dry_run:
            if prev is None:
                stats["new"] += 1
            elif not unchanged:
                stats["updated"] += 1
            continue

        if unchanged:
            # Same content, new location: cheap path-only update.
            try:
                update_location(conn, key, job)
            except Exception as e:
                stats["errors"] += 1
                print(f"[error] {job.path}: {e}", file=sys.stderr)
                continue
            writes += 1
            if writes % 200 == 0:
                conn.commit()
            continue

        try:
            if args.verbose:
                tqdm.write(f"  → {job.relpath} ({job.size/1e6:.1f}MB)")

            sidecar = read_sidecar(text_root, drive_id, max_body)
            if sidecar is not None:
                stats["with_sidecar"] += 1
                meta = {
                    "title": sidecar["title"] or Path(job.path.name).stem,
                    "authors": sidecar["authors"] or "",
                    "year": sidecar["year"],
                    "publisher": sidecar.get("publisher", ""),
                    "place": sidecar.get("place", ""),
                    "journal": sidecar.get("journal", ""),
                    "keywords": sidecar.get("keywords", ""),
                }
                body = sidecar["body"] or ""
            else:
                # No sidecar yet — OCR agent hasn't processed this file.
                # Register the document with thin metadata so it's still
                # findable by filename/folder. Body remains empty until
                # the agent produces a sidecar and we re-run.
                stats["without_sidecar"] += 1
                meta = {
                    "title": Path(job.path.name).stem,
                    "authors": "",
                    "year": None,
                }
                # Best-effort year from filename
                m = re.search(r"\b(1[5-9]\d{2}|20\d{2})\b", job.path.name)
                if m:
                    try:
                        meta["year"] = int(m.group(1))
                    except ValueError:
                        pass
                body = ""

            upsert_document(conn, key, drive_id, job, meta, body)
            if prev is None:
                stats["new"] += 1
            else:
                stats["updated"] += 1
        except Exception as e:
            stats["errors"] += 1
            print(f"[error] {job.path}: {e}", file=sys.stderr)
            continue

        # Commit periodically so a crash doesn't lose everything
        if (stats["new"] + stats["updated"]) % 5 == 0:
            conn.commit()

    # Folders of page images, audio or saved web pages: one document each.
    if not args.limit:
        for job, images, bkind, inner in iter_bundle_folders(cfg):
            drive_id = get_drive_file_id(job.path)
            key = doc_key(job, drive_id)
            seen_keys.add(key)
            prev = existing.get(key)
            new_rel = _nfc(job.relpath) or ""
            same = (prev is not None and prev[2] == 0 and prev[1] == images
                    and prev[4] == new_rel and prev[5] == (_nfc(job.folder) or "")
                    and not inner)   # a bundle with subfolders: keep their names current
            if same:
                stats["skipped"] += 1
                continue
            if prev is None or prev[2] != 0:
                stats["new"] += 1
                plan_rows.append(("new", key, "", new_rel))
            elif prev[4] != new_rel:
                stats["moved"] += 1
                plan_rows.append(("moved", key, prev[4], new_rel))
            else:
                stats["updated"] += 1
            stat_key = "image_folders" if bkind == "image-folder" else "media_folders"
            stats[stat_key] = stats.get(stat_key, 0) + 1
            if not args.dry_run:
                upsert_bundle_folder(conn, key, drive_id, job, images, bkind, inner)

    # Soft-delete anything we didn't see (skip when --limit, since we
    # only walked a partial subset and "missing" doesn't mean deleted).
    deleted = 0
    exit_code = 0
    if cfg.get("soft_delete", True) and not args.limit:
        active = sum(1 for v in existing.values() if v[2] == 0)
        missing = [k for k in existing.keys() if k not in seen_keys and existing[k][2] == 0]
        for k in missing:
            plan_rows.append(("missing", k, existing[k][4], ""))
        threshold = max(MASS_DELETE_MIN, int(active * MASS_DELETE_RATIO))
        if len(missing) > threshold and not args.allow_mass_delete:
            exit_code = EXIT_MASS_DELETE
            stats["missing_not_deleted"] = len(missing)
            print(f"[abort] 카탈로그 활성 문서 {active:,}건 중 {len(missing):,}건이 "
                  f"보이지 않습니다 (허용 한도 {threshold:,}건). 삭제 표시를 하지 "
                  "않았습니다. include_folders가 맞는지, 파일이 재업로드되어 "
                  "Drive ID가 바뀐 것은 아닌지 확인하세요. "
                  "(의도한 경우 --allow-mass-delete)", file=sys.stderr)
        elif args.dry_run:
            deleted = len(missing)
        else:
            for k in missing:
                conn.execute(
                    "UPDATE documents SET is_deleted = 1 WHERE id = ?", (k,)
                )
                deleted += 1
    stats["deleted"] = deleted

    if args.dry_run:
        conn.close()
        plan_path = (Path(args.plan_out) if args.plan_out
                     else repo_root / "data" / "reindex_plan.tsv")
        write_plan(plan_path, plan_rows)
        summary = {
            "dry_run": True,
            "db": str(db_path),
            "plan": str(plan_path),
            "duration_sec": round(time.time() - started, 2),
            **stats,
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return exit_code

    finished = time.time()
    conn.execute(
        """
        INSERT INTO build_log
            (started_at, finished_at, new_count, updated_count,
             deleted_count, skipped_count, error_count, duration_sec)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(started), int(finished),
            stats["new"], stats["updated"], stats["deleted"],
            stats["skipped"], stats["errors"], finished - started,
        ),
    )
    conn.commit()

    refresh_derived(conn)

    # Strip sensitive/copyrighted data for public deployment
    if args.no_body:
        print("[info] --no-body: stripping body/body_lower and local paths for public deployment")
        conn.execute("UPDATE documents SET body = '', body_lower = ''")
        conn.execute("UPDATE documents SET path = ''")  # no local paths; relpath has the location
        conn.commit()

    # Reclaim space (especially after re-indexing replaces big body blobs)
    try:
        conn.execute("VACUUM")
    except sqlite3.OperationalError:
        pass

    conn.close()

    summary = {
        "db": str(db_path),
        "duration_sec": round(finished - started, 2),
        **stats,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
