#!/usr/bin/env python3
"""
HCBS Library OCR / metadata agent.

This is the single source of body text and metadata for the library.
For every PDF in the configured folders it produces:

  - Tier 1 (canonical):  data/ocr_text/<bb>/<drive_id>.txt
                          A plain UTF-8 sidecar with a "# header" block
                          followed by the extracted body text.
  - Tier 2 (status):     data/ocr_index.tsv
                          One row per processed PDF with metadata + status.

Idempotency rule: if the sidecar file already exists for a given drive_id,
the file is considered done and is NEVER reprocessed. To force a redo, delete
the sidecar (and the corresponding TSV row).

The agent is designed to run for days/weeks unattended in the background.
It is safe to SIGINT/SIGTERM at any time — in-flight files may be lost,
but everything already written to a sidecar is permanent.

Usage:
    python indexer/ocr_agent.py                    # process everything
    python indexer/ocr_agent.py --workers 4        # set worker pool size
    python indexer/ocr_agent.py --max-files 10 -v  # smoke test
    python indexer/ocr_agent.py --status           # print stats and exit
    python indexer/ocr_agent.py --rebuild-tsv      # regen TSV from sidecars
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from concurrent.futures import ProcessPoolExecutor, as_completed
from concurrent.futures.process import BrokenProcessPool
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

import yaml

# Reuse iter_files() and get_drive_file_id() from build_index.py
sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_index import (  # type: ignore
    FileJob,
    iter_files,
    get_drive_file_id,
)

# ---- constants --------------------------------------------------------------

STATUS_TEXT_PDF = "TEXT_PDF"
STATUS_OCR_DONE = "OCR_DONE"
STATUS_TOO_LARGE = "TOO_LARGE"
STATUS_FAILED_TRANSIENT = "FAILED_TRANSIENT"
STATUS_FAILED_PERMANENT = "FAILED_PERMANENT"
STATUS_EMPTY = "EMPTY"  # extraction succeeded but produced 0 text

TSV_COLUMNS = [
    "drive_id", "relpath", "folder", "filename",
    "size_mb", "pages", "chars",
    "title", "authors", "year", "doi",
    "publisher", "place", "journal", "keywords", "lang",
    "status", "engine",
    "started_at", "completed_at", "duration_sec", "error",
]

YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")
DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.IGNORECASE)


# ---- record dataclass -------------------------------------------------------

@dataclass
class Record:
    drive_id: str
    relpath: str
    folder: str
    filename: str
    size_mb: float
    pages: Optional[int] = None
    chars: Optional[int] = None
    title: str = ""
    authors: str = ""
    year: Optional[int] = None
    doi: str = ""
    lang: str = ""
    status: str = ""
    engine: str = ""
    started_at: str = ""
    completed_at: str = ""
    duration_sec: float = 0.0
    error: str = ""

    def to_tsv_row(self) -> list[str]:
        d = asdict(self)
        return [str(d[c]) if d[c] is not None else "" for c in TSV_COLUMNS]


# ---- sidecar IO -------------------------------------------------------------

def sidecar_path_for(text_root: Path, drive_id: str) -> Path:
    return text_root / drive_id[:2] / f"{drive_id}.txt"


def write_sidecar_atomic(path: Path, header: dict, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"# {k}: {v}" for k, v in header.items()]
    content = "\n".join(lines) + "\n#\n" + (body or "")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


# ---- text extraction --------------------------------------------------------

def pdfminer_extract(path: Path, max_chars: int, max_pages: int = 0) -> str:
    """Extract text via pdfminer. max_pages=0 means all pages."""
    try:
        from pdfminer.high_level import extract_text
        kwargs = {}
        if max_pages:
            kwargs["maxpages"] = max_pages
        text = extract_text(str(path), **kwargs) or ""
        if max_chars and len(text) > max_chars:
            text = text[:max_chars]
        return text
    except Exception:
        return ""


def pdf_page_count(path: Path) -> int:
    try:
        from pypdf import PdfReader
        return len(PdfReader(str(path)).pages)
    except Exception:
        return 0


def run_ocrmypdf(
    in_pdf: Path,
    languages: str,
    jobs: int,
    timeout_sec: int,
    force: bool = False,
) -> tuple[str, str]:
    """
    Run ocrmypdf with --sidecar; return (sidecar_text, engine_str).
    If force=True, use --force-ocr (re-OCR pages even if they already have
    a text layer — needed for Google Books scans whose sparse watermark
    text otherwise defeats --skip-text). Otherwise use --skip-text.
    Raises subprocess.TimeoutExpired or RuntimeError on failure.
    """
    with tempfile.TemporaryDirectory(prefix="hcbs_ocr_") as td:
        sidecar = Path(td) / "out.txt"
        out_pdf = Path(td) / "out.pdf"   # required even with --output-type pdf
        cmd = [
            "ocrmypdf",
            "--force-ocr" if force else "--skip-text",
            "--sidecar", str(sidecar),
            "--language", languages,
            "--jobs", str(jobs),
            "--rotate-pages",
            "--deskew",
            "--quiet",
            str(in_pdf),
            str(out_pdf),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
            )
        except subprocess.TimeoutExpired:
            raise
        if proc.returncode != 0:
            tail = (proc.stderr or "").strip().splitlines()
            msg = tail[-1] if tail else f"exit {proc.returncode}"
            raise RuntimeError(f"ocrmypdf: {msg}")
        text = sidecar.read_text(encoding="utf-8", errors="replace") if sidecar.exists() else ""
        engine = _ocrmypdf_engine_string()
        return text, engine


_engine_cache: dict[str, str] = {}


def _ocrmypdf_engine_string() -> str:
    if "v" in _engine_cache:
        return _engine_cache["v"]
    try:
        omp = subprocess.run(
            ["ocrmypdf", "--version"], capture_output=True, text=True, timeout=10
        ).stdout.strip()
    except Exception:
        omp = "ocrmypdf"
    try:
        tsr = subprocess.run(
            ["tesseract", "--version"], capture_output=True, text=True, timeout=10
        ).stdout.splitlines()[0].strip() if True else "tesseract"
    except Exception:
        tsr = "tesseract"
    _engine_cache["v"] = f"ocrmypdf-{omp} / {tsr}"
    return _engine_cache["v"]


# ---- metadata heuristics ----------------------------------------------------

# Regex to split filenames like "Olivelle_2006_Between_the_Empires_PtII.pdf"
# or "Renou(1963)EVP 11.pdf" into (author_hint, year, title_fragment).
_FN_AUTHOR_RE = re.compile(
    r"^([A-Za-zÀ-ž\u3000-\u9fff\uac00-\ud7af]+)"  # leading author-like token
)
_FN_TITLE_RE = re.compile(
    r"[\(\)_\- ]*\d{4}[\(\)_\- ]*(.*)"  # everything after the year
)


def parse_filename(filename: str) -> dict:
    """Extract author_hint, year, title_fragment from a filename."""
    stem = Path(filename).stem
    # Clean underscores/hyphens to spaces for readability
    cleaned = re.sub(r"[_]+", " ", stem).strip()

    result = {"author": "", "year": None, "title_fragment": "", "cleaned": cleaned}

    # Extract year (use cleaned version where _ is replaced with space)
    ym = YEAR_RE.search(cleaned)
    if ym:
        try:
            y = int(ym.group(1))
            if 1500 <= y <= datetime.now().year + 1:
                result["year"] = y
        except ValueError:
            pass

    # Extract author hint (first token before year or parenthesis)
    am = _FN_AUTHOR_RE.match(cleaned)
    if am:
        result["author"] = am.group(1)

    # Extract title fragment (everything after year)
    tm = _FN_TITLE_RE.search(cleaned)
    if tm:
        frag = tm.group(1).strip(" _-()[]")
        # Replace remaining underscores/hyphens with spaces
        frag = re.sub(r"[_\-]+", " ", frag).strip()
        if len(frag) >= 4:
            result["title_fragment"] = frag

    return result


def _is_junk_title(line: str) -> bool:
    """Return True if a candidate title line looks like OCR noise or boilerplate."""
    if not line or len(line) < 5:
        return True
    # Mostly digits, punctuation, or whitespace
    alnum = sum(1 for c in line if c.isalnum())
    if alnum < len(line) * 0.4:
        return True
    # Common boilerplate patterns
    lower = line.lower()
    for pat in ("this is a digital copy", "google", "copyright", "all rights reserved",
                "table of contents", "licensed under", "downloaded from"):
        if pat in lower:
            return True
    return False


def heuristic_title(body: str, filename: str) -> str:
    """Pick the best title from body text or filename."""
    fn_info = parse_filename(filename)

    # Try body: first non-junk line of 8+ chars
    body_title = ""
    if body:
        for raw in body.splitlines()[:30]:
            line = raw.strip()
            if len(line) >= 8 and not line.isdigit() and not _is_junk_title(line):
                body_title = line[:200]
                break

    # If body title looks like garbage (very short alnum, or mostly OCR noise)
    # prefer the cleaned filename
    if body_title and not _is_junk_title(body_title):
        return body_title

    # Fallback: filename cleaned up
    return fn_info["cleaned"] or Path(filename).stem


def heuristic_year(body: str, filename: str) -> Optional[int]:
    for source in (filename, body[:5000] if body else ""):
        m = YEAR_RE.search(source)
        if m:
            try:
                y = int(m.group(1))
                if 1500 <= y <= datetime.now().year + 1:
                    return y
            except ValueError:
                pass
    return None


def heuristic_doi(body: str) -> str:
    if not body:
        return ""
    m = DOI_RE.search(body[:20000])
    return m.group(0).rstrip(".,;)") if m else ""


def detect_lang_simple(body: str) -> str:
    """Cheap script-based detection: returns hint like 'ko', 'ja', 'zh', 'en', 'mixed'."""
    if not body:
        return ""
    sample = body[:5000]
    counts = {"ko": 0, "ja": 0, "zh": 0, "latin": 0}
    for ch in sample:
        cp = ord(ch)
        if 0xAC00 <= cp <= 0xD7A3:  # Hangul syllables
            counts["ko"] += 1
        elif 0x3040 <= cp <= 0x30FF:  # Hiragana / Katakana
            counts["ja"] += 1
        elif 0x4E00 <= cp <= 0x9FFF:  # CJK Unified
            counts["zh"] += 1
        elif 0x0041 <= cp <= 0x007A:
            counts["latin"] += 1
    if not any(counts.values()):
        return ""
    top = max(counts.items(), key=lambda kv: kv[1])
    return top[0] if top[0] != "latin" else "en"


def crossref_lookup(
    title: str, author_hint: str, email: str
) -> Optional[dict]:
    if not title or len(title) < 12:
        return None
    params = {
        "query.title": title[:200],
        "rows": "1",
    }
    if author_hint:
        params["query.author"] = author_hint[:100]
    url = "https://api.crossref.org/works?" + urllib.parse.urlencode(params)
    headers = {"User-Agent": "HCBS-Library/0.1"}
    if email:
        headers["User-Agent"] += f" (mailto:{email})"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
    except Exception:
        return None
    items = (data.get("message") or {}).get("items") or []
    if not items:
        return None
    it = items[0]
    out = {
        "doi": it.get("DOI", ""),
        "title": " ".join(it.get("title") or [])[:300],
        "year": None,
        "authors": "",
        "publisher": (it.get("publisher") or "")[:200],
        "place": "",
        "journal": "",
        "keywords": "",
    }
    issued = (it.get("issued") or {}).get("date-parts") or []
    if issued and issued[0]:
        try:
            out["year"] = int(issued[0][0])
        except (ValueError, TypeError):
            pass
    auths = it.get("author") or []
    out["authors"] = "; ".join(
        f"{(a.get('given') or '').strip()} {(a.get('family') or '').strip()}".strip()
        for a in auths
    )[:300]
    # Journal / container title
    container = it.get("container-title") or []
    if container:
        out["journal"] = container[0][:200]
    # Publisher location (Crossref stores this sparsely)
    out["place"] = (it.get("publisher-location") or "")[:200]
    # Subject keywords (Crossref "subject" field)
    subjects = it.get("subject") or []
    out["keywords"] = "; ".join(subjects)[:300]
    return out


# ---- per-file processing ----------------------------------------------------

def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def process_one(args: tuple) -> dict:
    """
    Worker function. Pure function — no shared state. Returns a dict
    suitable for converting into a Record + writing to TSV.
    """
    job_dict, cfg, text_root_str = args
    job = FileJob(
        path=Path(job_dict["path"]),
        relpath=job_dict["relpath"],
        folder=job_dict["folder"],
        size=job_dict["size"],
        mtime=job_dict["mtime"],
    )
    text_root = Path(text_root_str)
    started_at = _now_iso()
    t0 = time.time()

    # 0. Pre-warm Google Drive cache: reading 1 byte forces Drive for Desktop
    # to download metadata + start streaming the file. Without this, very large
    # files (>500MB) often have missing xattr at first xattr -p call.
    try:
        with open(job.path, "rb") as _f:
            _f.read(1)
    except (IOError, OSError):
        pass

    # 1. drive_id (must succeed; without it we have no stable key)
    drive_id = get_drive_file_id(job.path)
    if not drive_id:
        # xattr-missing은 Drive 캐시가 늦은 일시적 상태일 가능성이 큼.
        # PERMANENT 대신 TRANSIENT로 분류해 다음 라운드에서 재시도되게 함.
        return {
            "drive_id": "", "relpath": job.relpath, "folder": job.folder,
            "filename": job.path.name,
            "size_mb": round(job.size / 1e6, 2),
            "status": STATUS_FAILED_TRANSIENT,
            "error": "no drive_id (xattr missing — Drive cache lag)",
            "started_at": started_at,
            "completed_at": _now_iso(),
            "duration_sec": round(time.time() - t0, 2),
        }

    sidecar_path = sidecar_path_for(text_root, drive_id)

    # 1. SKIP if sidecar already exists — the cardinal idempotency rule
    if sidecar_path.exists():
        return {
            "drive_id": drive_id, "relpath": job.relpath, "folder": job.folder,
            "filename": job.path.name,
            "size_mb": round(job.size / 1e6, 2),
            "status": "ALREADY_DONE",  # signal — caller will not update TSV row
            "started_at": started_at,
            "completed_at": _now_iso(),
            "duration_sec": round(time.time() - t0, 2),
        }

    # 2. Size guard
    max_ocr_mb = float(cfg.get("max_ocr_mb", 300))
    if job.size > max_ocr_mb * 1024 * 1024:
        rec = {
            "drive_id": drive_id, "relpath": job.relpath, "folder": job.folder,
            "filename": job.path.name,
            "size_mb": round(job.size / 1e6, 2),
            "pages": pdf_page_count(job.path) or None,
            "title": Path(job.path.name).stem,
            "year": heuristic_year("", job.path.name),
            "status": STATUS_TOO_LARGE,
            "engine": "size-skip",
            "started_at": started_at,
            "completed_at": _now_iso(),
            "duration_sec": round(time.time() - t0, 2),
        }
        # Still write a stub sidecar so we never re-attempt this file
        write_sidecar_atomic(
            sidecar_path,
            header={
                "drive_id": drive_id,
                "relpath": job.relpath,
                "folder": job.folder,
                "filename": job.path.name,
                "size_bytes": job.size,
                "pages": rec["pages"] or "",
                "engine": "size-skip",
                "status": STATUS_TOO_LARGE,
                "completed_at": rec["completed_at"],
                "title": rec["title"],
                "year": rec["year"] or "",
            },
            body="",
        )
        return rec

    # 3. Probe pages with pdfminer to decide text vs OCR
    probe_pages = int(cfg.get("text_probe_pages", 3))
    threshold = int(cfg.get("text_pdf_threshold_chars_per_page", 200))
    probe_text = ""
    try:
        probe_text = pdfminer_extract(job.path, max_chars=200_000, max_pages=probe_pages)
    except Exception as e:
        return _failure_record(
            drive_id, job, "FAILED_TRANSIENT", f"probe: {e}",
            started_at, t0,
        )

    is_text_pdf = (
        probe_text and (len(probe_text) / max(probe_pages, 1)) >= threshold
    )

    body = ""
    engine = ""
    pages = None
    lang_hint = ""

    if is_text_pdf:
        # Full extraction via pdfminer (no OCR needed)
        max_body = int(cfg.get("max_body_chars", 1_000_000))
        try:
            body = pdfminer_extract(job.path, max_chars=max_body)
        except Exception as e:
            return _failure_record(
                drive_id, job, "FAILED_TRANSIENT", f"extract: {e}",
                started_at, t0,
            )
        engine = "pdfminer-text"
        pages = pdf_page_count(job.path) or None
    else:
        # OCR path
        languages = cfg.get("languages", "eng")
        jobs = int(cfg.get("ocrmypdf_jobs", 2))
        timeout = int(cfg.get("per_file_timeout_sec", 3600))
        try:
            # If the PDF has some embedded text but it's below the text-pdf
            # threshold (e.g. Google Books sparse watermark), --skip-text
            # would preserve that junk instead of re-OCRing. Force OCR in
            # that case so we actually get the page content.
            force_ocr = bool(probe_text and probe_text.strip())
            body, engine = run_ocrmypdf(
                job.path, languages, jobs, timeout, force=force_ocr
            )
        except subprocess.TimeoutExpired:
            return _failure_record(
                drive_id, job, "FAILED_TRANSIENT",
                f"ocrmypdf timeout {timeout}s",
                started_at, t0,
            )
        except RuntimeError as e:
            return _failure_record(
                drive_id, job, "FAILED_PERMANENT", str(e),
                started_at, t0,
            )
        except FileNotFoundError:
            return _failure_record(
                drive_id, job, "FAILED_PERMANENT",
                "ocrmypdf not installed",
                started_at, t0,
            )
        pages = pdf_page_count(job.path) or None

    chars = len(body or "")
    if chars == 0:
        status = STATUS_EMPTY
    else:
        status = STATUS_TEXT_PDF if is_text_pdf else STATUS_OCR_DONE

    # Metadata heuristics
    fn_info = parse_filename(job.path.name)
    title = heuristic_title(body, job.path.name)
    year = heuristic_year(body, job.path.name)
    doi = heuristic_doi(body)
    lang_hint = detect_lang_simple(body)

    # Crossref enrichment (best-effort, two-pass strategy)
    #   Pass 1: query with filename-derived author + title fragment (often more
    #           reliable than OCR body, especially for scanned PDFs).
    #   Pass 2: query with body-derived title (only if pass 1 missed).
    authors = ""
    publisher = ""
    place = ""
    journal = ""
    keywords = ""
    cr_email = cfg.get("crossref_email", "") or ""

    def _crossref_plausible(cr: dict, query: str, year_hint: Optional[int]) -> bool:
        """Check if the Crossref result plausibly matches our file."""
        cr_title = (cr.get("title") or "").lower()
        query_words = set(re.findall(r"[a-zA-Z\u00c0-\u024f]{3,}", query.lower()))
        cr_words = set(re.findall(r"[a-zA-Z\u00c0-\u024f]{3,}", cr_title))
        if not query_words:
            return False
        # At least 30% of query words should appear in Crossref title
        overlap = len(query_words & cr_words) / len(query_words)
        if overlap < 0.3:
            return False
        # If we have a year hint, Crossref year should be within ±2
        if year_hint and cr.get("year"):
            if abs(cr["year"] - year_hint) > 2:
                return False
        return True

    def _apply_crossref(cr: Optional[dict], query: str = "", year_hint: Optional[int] = None) -> bool:
        """Apply Crossref result if plausible; return True if useful."""
        nonlocal title, year, doi, authors, publisher, place, journal, keywords
        if not cr:
            return False
        if not _crossref_plausible(cr, query, year_hint):
            return False
        if cr.get("doi"):
            doi = cr["doi"]
        if cr.get("title") and len(cr["title"]) > 8:
            title = cr["title"]
        if cr.get("year"):
            year = cr["year"]
        if cr.get("authors"):
            authors = cr["authors"]
        if cr.get("publisher"):
            publisher = cr["publisher"]
        if cr.get("place"):
            place = cr["place"]
        if cr.get("journal"):
            journal = cr["journal"]
        if cr.get("keywords"):
            keywords = cr["keywords"]
        return bool(cr.get("title"))

    if cfg.get("crossref_enabled", False) and chars > 0:
        found = False
        # Pass 1: filename-based (author + title fragment or cleaned filename)
        try:
            fn_query = fn_info.get("title_fragment") or fn_info.get("cleaned", "")
            fn_author = fn_info.get("author", "")
            fn_year = fn_info.get("year")
            if len(fn_query) >= 8:
                cr = crossref_lookup(title=fn_query, author_hint=fn_author, email=cr_email)
                found = _apply_crossref(cr, query=fn_query, year_hint=fn_year)
        except Exception:
            pass
        # Pass 2: body-derived title (only if pass 1 didn't find a title)
        if not found:
            try:
                body_title = ""
                if body:
                    for raw in body.splitlines()[:30]:
                        line = raw.strip()
                        if len(line) >= 12 and not _is_junk_title(line):
                            body_title = line[:200]
                            break
                if body_title and body_title != title:
                    cr = crossref_lookup(title=body_title, author_hint="", email=cr_email)
                    _apply_crossref(cr, query=body_title, year_hint=year)
            except Exception:
                pass

    completed_at = _now_iso()
    duration = round(time.time() - t0, 2)

    # Write sidecar
    write_sidecar_atomic(
        sidecar_path,
        header={
            "drive_id": drive_id,
            "relpath": job.relpath,
            "folder": job.folder,
            "filename": job.path.name,
            "size_bytes": job.size,
            "pages": pages or "",
            "engine": engine,
            "langs": cfg.get("languages", "") if not is_text_pdf else "-",
            "status": status,
            "completed_at": completed_at,
            "chars": chars,
            "title": title,
            "authors": authors,
            "year": year or "",
            "doi": doi,
            "publisher": publisher,
            "place": place,
            "journal": journal,
            "keywords": keywords,
            "lang_detected": lang_hint,
        },
        body=body,
    )

    return {
        "drive_id": drive_id, "relpath": job.relpath, "folder": job.folder,
        "filename": job.path.name,
        "size_mb": round(job.size / 1e6, 2),
        "pages": pages, "chars": chars,
        "title": title, "authors": authors, "year": year, "doi": doi,
        "publisher": publisher, "place": place, "journal": journal,
        "keywords": keywords, "lang": lang_hint,
        "status": status, "engine": engine,
        "started_at": started_at, "completed_at": completed_at,
        "duration_sec": duration,
        "error": "",
    }


def _failure_record(drive_id, job, status, err, started_at, t0):
    return {
        "drive_id": drive_id, "relpath": job.relpath, "folder": job.folder,
        "filename": job.path.name,
        "size_mb": round(job.size / 1e6, 2),
        "title": Path(job.path.name).stem,
        "year": heuristic_year("", job.path.name),
        "publisher": "", "place": "", "journal": "", "keywords": "",
        "status": status,
        "error": err,
        "started_at": started_at,
        "completed_at": _now_iso(),
        "duration_sec": round(time.time() - t0, 2),
    }


# ---- TSV management (main process only) ------------------------------------

def load_tsv(path: Path) -> dict[str, dict]:
    """Load TSV into {drive_id: row_dict}. Returns {} if file missing."""
    out: dict[str, dict] = {}
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        for row in reader:
            did = row.get("drive_id") or ""
            if did:
                out[did] = row
    return out


def flush_tsv_atomic(path: Path, rows: dict[str, dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=TSV_COLUMNS, delimiter="\t",
                           extrasaction="ignore")
        w.writeheader()
        for did in sorted(rows.keys()):
            w.writerow(rows[did])
    os.replace(tmp, path)


# ---- main loop --------------------------------------------------------------

def cmd_status(cfg: dict, repo_root: Path) -> int:
    text_root = repo_root / cfg["ocr"]["text_root"]
    tsv_path = repo_root / cfg["ocr"]["index_tsv"]
    rows = load_tsv(tsv_path)
    sidecar_count = sum(1 for _ in text_root.rglob("*.txt")) if text_root.exists() else 0
    by_status: dict[str, int] = {}
    for r in rows.values():
        by_status[r.get("status", "")] = by_status.get(r.get("status", ""), 0) + 1
    print(f"sidecar files on disk: {sidecar_count}")
    print(f"TSV rows: {len(rows)}")
    print("by status:")
    for k, v in sorted(by_status.items(), key=lambda kv: -kv[1]):
        print(f"  {k:<22} {v:>10}")
    return 0


def cmd_rebuild_tsv(cfg: dict, repo_root: Path) -> int:
    text_root = repo_root / cfg["ocr"]["text_root"]
    tsv_path = repo_root / cfg["ocr"]["index_tsv"]
    rows: dict[str, dict] = {}
    for sidecar in text_root.rglob("*.txt"):
        header = {}
        body_chars = 0
        try:
            with sidecar.open("r", encoding="utf-8", errors="replace") as f:
                in_header = True
                for line in f:
                    if in_header and line.startswith("# "):
                        kv = line[2:].rstrip("\n")
                        if ": " in kv:
                            k, v = kv.split(": ", 1)
                            header[k.strip()] = v.strip()
                    elif in_header and line.startswith("#"):
                        in_header = False
                    elif not in_header:
                        body_chars += len(line)
        except Exception:
            continue
        did = header.get("drive_id") or sidecar.stem
        rows[did] = {
            "drive_id": did,
            "relpath": header.get("relpath", ""),
            "folder": header.get("folder", ""),
            "filename": header.get("filename", ""),
            "size_mb": _size_mb_from_header(header),
            "pages": header.get("pages", ""),
            "chars": header.get("chars") or str(body_chars),
            "title": header.get("title", ""),
            "authors": header.get("authors", ""),
            "year": header.get("year", ""),
            "doi": header.get("doi", ""),
            "lang": header.get("lang_detected", ""),
            "status": header.get("status", ""),
            "engine": header.get("engine", ""),
            "started_at": "",
            "completed_at": header.get("completed_at", ""),
            "duration_sec": "",
            "error": "",
        }
    flush_tsv_atomic(tsv_path, rows)
    print(f"rebuilt {tsv_path} with {len(rows)} rows from sidecars in {text_root}")
    return 0


def _size_mb_from_header(h: dict) -> str:
    try:
        return str(round(int(h.get("size_bytes", "0")) / 1e6, 2))
    except (ValueError, TypeError):
        return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=None)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--max-files", type=int, default=0)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--rebuild-tsv", action="store_true")
    ap.add_argument("--skip-failed-transient", action="store_true",
                    help="Skip files whose last run ended in FAILED_TRANSIENT "
                         "(useful to process only never-attempted files first)")
    ap.add_argument("--sort-by-size", action="store_true",
                    help="Process files in ascending size order (smallest first) "
                         "to maximize early coverage. Walks the entire tree once "
                         "up front, then processes in size order.")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    here = Path(__file__).resolve().parent
    cfg_path = Path(args.config) if args.config else here / "config.yaml"
    with open(cfg_path, "r", encoding="utf-8") as f:
        full_cfg = yaml.safe_load(f)
    if "ocr" not in full_cfg:
        print("config.yaml missing 'ocr:' section", file=sys.stderr)
        return 2
    cfg = full_cfg["ocr"]
    repo_root = here.parent

    if args.status:
        return cmd_status(full_cfg, repo_root)
    if args.rebuild_tsv:
        return cmd_rebuild_tsv(full_cfg, repo_root)

    text_root = repo_root / cfg["text_root"]
    tsv_path = repo_root / cfg["index_tsv"]
    log_path = repo_root / cfg["log_path"]
    text_root.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    workers = args.workers or int(cfg.get("workers", 3))

    # Load existing TSV state into memory.
    tsv_rows = load_tsv(tsv_path)
    print(f"loaded {len(tsv_rows)} existing TSV rows from {tsv_path}",
          file=sys.stderr)

    # Build set of drive_ids to skip (FAILED_TRANSIENT, if requested)
    skip_transient_ids: set[str] = set()
    if args.skip_failed_transient:
        skip_transient_ids = {
            did for did, row in tsv_rows.items()
            if row.get("status") == STATUS_FAILED_TRANSIENT
        }
        print(
            f"[skip-failed-transient] {len(skip_transient_ids)} FAILED_TRANSIENT "
            "ids will be skipped this run",
            file=sys.stderr,
        )

    # Build job iterator (lazy — Drive walk streams as we go)
    # The catalog also lists non-PDF documents (file_extensions); only PDFs are OCRed.
    job_iter = (j for j in iter_files(full_cfg) if j.path.suffix.lower() == ".pdf")

    if args.sort_by_size:
        # Materialize the full file list and sort by ascending size.
        # Trades startup time (~minutes for full Drive walk) for predictable
        # processing order: smallest files first → maximum early coverage.
        print("[sort-by-size] walking entire tree and sorting by size...",
              file=sys.stderr)
        t_walk = time.time()
        all_jobs = list(job_iter)
        all_jobs.sort(key=lambda j: j.size)
        print(f"[sort-by-size] {len(all_jobs)} files sorted "
              f"(smallest {all_jobs[0].size/1e6:.2f}MB → largest "
              f"{all_jobs[-1].size/1e6:.1f}MB) in {time.time()-t_walk:.1f}s",
              file=sys.stderr)
        job_iter = iter(all_jobs)

    if args.max_files:
        def _take(it, n):
            for i, x in enumerate(it):
                if i >= n:
                    return
                yield x
        job_iter = _take(job_iter, args.max_files)

    # Each job dict crosses process boundary; we keep it minimal/picklable.
    def _job_dicts():
        skipped_transient = 0
        for j in job_iter:
            if skip_transient_ids:
                did = get_drive_file_id(j.path)
                if did and did in skip_transient_ids:
                    skipped_transient += 1
                    if args.verbose:
                        print(f"  [SKIP-TRANSIENT] {j.relpath}", file=sys.stderr)
                    continue
            yield {
                "path": str(j.path),
                "relpath": j.relpath,
                "folder": j.folder,
                "size": j.size,
                "mtime": j.mtime,
            }
        if skipped_transient:
            print(f"[skip-failed-transient] skipped {skipped_transient} files total",
                  file=sys.stderr)

    stats = {
        "submitted": 0, "already_done": 0, "text_pdf": 0,
        "ocr_done": 0, "too_large": 0, "failed": 0, "empty": 0,
    }
    started = time.time()
    last_flush = started

    # Graceful shutdown
    stop_flag = {"v": False}
    def _on_signal(signum, frame):
        stop_flag["v"] = True
        print(f"\n[signal {signum}] stopping after current files…", file=sys.stderr)
    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    log_fh = log_path.open("a", encoding="utf-8")

    text_root_str = str(text_root)

    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = {}
        # Prime the pool
        job_gen = _job_dicts()

        def submit_next() -> bool:
            try:
                jd = next(job_gen)
            except StopIteration:
                return False
            try:
                fut = pool.submit(process_one, (jd, cfg, text_root_str))
            except BrokenProcessPool:
                return False
            futures[fut] = jd
            stats["submitted"] += 1
            return True

        # Initial fill
        for _ in range(workers * 2):
            if not submit_next():
                break

        while futures:
            if stop_flag["v"]:
                # don't submit more, but drain in-flight
                pass
            # ---- BrokenProcessPool guard --------------------------------
            try:
                done_one = next(as_completed(list(futures.keys())))
            except BrokenProcessPool as exc:
                print(f"\n[FATAL] Worker pool broken: {exc}", file=sys.stderr)
                print("[FATAL] Flushing TSV and exiting with code 1 (wrapper will restart).",
                      file=sys.stderr)
                flush_tsv_atomic(tsv_path, tsv_rows)
                log_fh.close()
                sys.exit(1)
            except Exception as exc:
                print(f"\n[FATAL] Unexpected error in as_completed: {exc}", file=sys.stderr)
                flush_tsv_atomic(tsv_path, tsv_rows)
                log_fh.close()
                sys.exit(1)
            # -------------------------------------------------------------
            jd = futures.pop(done_one)
            try:
                rec = done_one.result()
            except BrokenProcessPool as e:
                print(f"\n[FATAL] BrokenProcessPool on result(): {e}", file=sys.stderr)
                flush_tsv_atomic(tsv_path, tsv_rows)
                log_fh.close()
                sys.exit(1)
            except Exception as e:
                rec = {
                    "drive_id": "", "relpath": jd["relpath"], "folder": jd["folder"],
                    "filename": Path(jd["path"]).name,
                    "size_mb": round(jd["size"] / 1e6, 2),
                    "status": STATUS_FAILED_TRANSIENT,
                    "error": f"worker exception: {e}",
                    "started_at": _now_iso(),
                    "completed_at": _now_iso(),
                    "duration_sec": 0,
                }
            # Tally
            st = rec.get("status", "")
            if st == "ALREADY_DONE":
                stats["already_done"] += 1
            elif st == STATUS_TEXT_PDF:
                stats["text_pdf"] += 1
            elif st == STATUS_OCR_DONE:
                stats["ocr_done"] += 1
            elif st == STATUS_TOO_LARGE:
                stats["too_large"] += 1
            elif st == STATUS_EMPTY:
                stats["empty"] += 1
            elif st.startswith("FAILED"):
                stats["failed"] += 1

            # Update TSV row in-memory (skip ALREADY_DONE — preserve existing row)
            if st and st != "ALREADY_DONE" and rec.get("drive_id"):
                tsv_rows[rec["drive_id"]] = {
                    c: rec.get(c, "") if rec.get(c) is not None else ""
                    for c in TSV_COLUMNS
                }

            # JSON log line
            log_fh.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
            log_fh.flush()

            if args.verbose:
                print(
                    f"  [{st}] {rec.get('relpath','?')[:90]} "
                    f"({rec.get('size_mb','?')}MB, {rec.get('duration_sec','?')}s)",
                    file=sys.stderr,
                )

            # Submit next job to keep pool full
            if not stop_flag["v"]:
                submit_next()

            # Periodic TSV flush (every 60s)
            now = time.time()
            if now - last_flush > 60:
                flush_tsv_atomic(tsv_path, tsv_rows)
                last_flush = now
                print(
                    f"[flush @ {int(now-started)}s] "
                    + " ".join(f"{k}={v}" for k, v in stats.items()),
                    file=sys.stderr,
                )

    # Final flush
    flush_tsv_atomic(tsv_path, tsv_rows)
    log_fh.close()

    finished = time.time()
    summary = {
        "duration_sec": round(finished - started, 2),
        **stats,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
