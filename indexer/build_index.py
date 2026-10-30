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
    keywords    TEXT
);

CREATE INDEX IF NOT EXISTS idx_documents_folder ON documents(folder);
CREATE INDEX IF NOT EXISTS idx_documents_year   ON documents(year);
CREATE INDEX IF NOT EXISTS idx_documents_path   ON documents(path);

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
    # Migrate: add columns if they don't exist yet (for existing DBs)
    existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
    for col, ctype in [("publisher", "TEXT"), ("place", "TEXT"),
                       ("journal", "TEXT"), ("keywords", "TEXT")]:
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


def iter_files(cfg: dict) -> Iterator[FileJob]:
    drive_root = Path(cfg["drive_root"])
    exts = {e.lower() for e in cfg.get("file_extensions", [".pdf"])}
    excludes = cfg.get("exclude_patterns", [])

    def is_excluded(name: str) -> bool:
        return any(fnmatch.fnmatch(name, pat) for pat in excludes)

    for folder in cfg.get("include_folders", []):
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
                    folder=folder,
                    size=st.st_size,
                    mtime=int(st.st_mtime),
                )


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


def main() -> int:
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
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="Print each file as it's processed")
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    cfg_path = Path(args.config) if args.config else here / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)

    repo_root = here.parent
    db_path = Path(args.db) if args.db else repo_root / "data" / "catalog.sqlite"
    conn = open_db(db_path)

    # Load existing state: key -> (mtime, size, is_deleted)
    existing: dict[str, tuple[int, int, int, int]] = {
        row[0]: (row[1] or 0, row[2] or 0, row[3] or 0, row[4] or 0)
        for row in conn.execute(
            "SELECT id, mtime, size, is_deleted, length(coalesce(body,'')) FROM documents"
        )
    }

    refresh_ids: set[str] = set()
    if args.refresh_ids:
        with open(args.refresh_ids, "r", encoding="utf-8") as f:
            refresh_ids = {line.strip() for line in f if line.strip()}
        print(f"[refresh-ids] {len(refresh_ids):,} drive_ids will be force-refreshed")

    seen_keys: set[str] = set()
    stats = {
        "new": 0, "updated": 0, "skipped": 0, "errors": 0,
        "with_sidecar": 0, "without_sidecar": 0,
    }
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
        if unchanged:
            stats["skipped"] += 1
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

    # Soft-delete anything we didn't see (skip when --limit, since we
    # only walked a partial subset and "missing" doesn't mean deleted).
    deleted = 0
    if cfg.get("soft_delete", True) and not args.limit:
        missing = [k for k in existing.keys() if k not in seen_keys and existing[k][2] == 0]
        for k in missing:
            conn.execute(
                "UPDATE documents SET is_deleted = 1 WHERE id = ?", (k,)
            )
            deleted += 1
    stats["deleted"] = deleted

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

    # Strip sensitive/copyrighted data for public deployment
    if args.no_body:
        print("[info] --no-body: stripping body/body_lower and local paths for public deployment")
        conn.execute("UPDATE documents SET body = '', body_lower = ''")
        conn.execute("UPDATE documents SET path = relpath")  # remove local filesystem paths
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
    return 0


if __name__ == "__main__":
    sys.exit(main())
