"""
search_server.py — FastAPI server exposing /api/search over search.sqlite.

Responsibilities
================
1. Parse user query syntax:
     plain words            → AND
     "exact phrase"         → phrase match
     -word                  → must NOT contain
     field:value            → restrict to a field (title/author/keywords/journal/body)
     year:1990..2000        → year range filter
     folder:法典            → folder substring filter
     lang:en|ja|ko|...      → language filter
2. Route tokens to the right FTS5 table:
     - Latin / Sanskrit transliteration → docs_fts_uni  (word + diacritics fold)
     - CJK ≥ 3 chars                    → docs_fts_tri  (trigram)
     - Mixed query                      → query BOTH, merge by drive_id
3. Apply BM25 + custom field weights and additional bonuses.
4. Generate highlighted snippets from FTS5 snippet()/highlight().
5. Return JSON suitable for the existing web/ frontend to render.

Run
===
    HCBS_GOOGLE_CLIENT_ID=<client id> \\
    python -m uvicorn server.search_server:app --host 127.0.0.1 --port 8765

Access control
==============
/api/search requires a Google sign-in: the frontend sends a Google ID token
as `Authorization: Bearer <token>`, and the e-mail in it must be listed in
server/allowed_emails.txt (one per line — keep it in step with the people the
Drive library folder is shared with). The files themselves are never served
from here; results link to Drive, which checks permissions on its own.

Keep the bind address at 127.0.0.1 and put a tunnel in front of it. Requests
arriving through the tunnel look local, so the bind address is NOT a security
boundary — the token check is. `HCBS_AUTH=off` disables the check and must
only be used for development with no tunnel running.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sqlite3
import threading
import time
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

# --- Configuration ----------------------------------------------------------
REPO_ROOT = Path(__file__).resolve().parent.parent
SEARCH_DB = REPO_ROOT / "data" / "search.sqlite"

# Auth: "google" (default) or "off" (local development only).
AUTH_MODE = os.environ.get("HCBS_AUTH", "google").strip().lower()
# OAuth 2.0 Web client ID from Google Cloud Console (public, not a secret).
GOOGLE_CLIENT_ID = os.environ.get("HCBS_GOOGLE_CLIENT_ID", "").strip()
ALLOWED_EMAILS_FILE = Path(
    os.environ.get("HCBS_ALLOWED_EMAILS", REPO_ROOT / "server" / "allowed_emails.txt")
)

# Field weights — applied on top of FTS5 BM25 score
FIELD_WEIGHTS = {
    "title": 10.0,
    "authors": 5.0,
    "keywords": 3.0,
    "journal": 2.0,
    "body": 1.0,
}
# FTS5 column order must match: title, authors, keywords, journal, body
BM25_WEIGHTS_SQL = (
    f"bm25(docs_fts_uni, "
    f"{FIELD_WEIGHTS['title']}, "
    f"{FIELD_WEIGHTS['authors']}, "
    f"{FIELD_WEIGHTS['keywords']}, "
    f"{FIELD_WEIGHTS['journal']}, "
    f"{FIELD_WEIGHTS['body']})"
)
BM25_TRI_SQL = BM25_WEIGHTS_SQL.replace("docs_fts_uni", "docs_fts_tri")

# Hard limits
MAX_LIMIT = 100
DEFAULT_LIMIT = 20
SNIPPET_LEN_TOKENS = 16  # FTS5 snippet() context length

# Allowed origins for CORS (frontend)
# - Local development: any http://localhost:* or http://127.0.0.1:* port
# - Production: GitHub Pages (will switch to a Cloudflare Tunnel hostname in
#   Step 3 once the public deployment is wired up)
ALLOWED_ORIGINS = [
    "https://naspatterns.github.io",  # GitHub Pages
]
ALLOWED_ORIGIN_REGEX = r"^http://(localhost|127\.0\.0\.1)(:\d+)?$"

logger = logging.getLogger("hcbs.search")
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")


# --- Query parsing ----------------------------------------------------------
# Regexes for special syntax
RE_PHRASE = re.compile(r'"([^"]+)"')
RE_NEG_PHRASE = re.compile(r'-"([^"]+)"')
RE_NEG_WORD = re.compile(r"(?<!\S)-(\S+)")
RE_FIELD = re.compile(r"(\w+):(\S+)")
RE_YEAR_RANGE = re.compile(r"year:(\d{4})\.\.(\d{4})")
RE_YEAR_SINGLE = re.compile(r"year:(\d{4})")

# Map of frontend-friendly field aliases to FTS column names
FIELD_ALIASES = {
    "title": "title",
    "author": "authors",
    "authors": "authors",
    "keyword": "keywords",
    "keywords": "keywords",
    "journal": "journal",
    "body": "body",
}
# Filters (applied as SQL WHERE, not FTS5 MATCH)
FILTER_FIELDS = {"folder", "lang"}

# Heuristic: a token is CJK if it contains Han, Hiragana, Katakana, or Hangul
CJK_PATTERN = re.compile(
    r"[぀-ゟ゠-ヿ一-鿿가-힯]"
)


def is_cjk(token: str) -> bool:
    return bool(CJK_PATTERN.search(token))


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


class ParsedQuery:
    """Container for a parsed search query."""

    def __init__(self) -> None:
        # Tokens routed to FTS5
        self.uni_tokens: list[str] = []   # for docs_fts_uni (word)
        self.tri_tokens: list[str] = []   # for docs_fts_tri (trigram)
        # Field-restricted tokens, e.g. ("title", "śiva*")
        self.field_tokens: list[tuple[str, str]] = []
        # Phrase queries (apply to both indexes)
        self.phrases: list[str] = []
        # Negations (must-not-contain)
        self.negations: list[str] = []
        # Filters (applied as SQL WHERE)
        self.year_from: int | None = None
        self.year_to: int | None = None
        self.folder: str | None = None
        self.lang: str | None = None
        # For debug / response
        self.raw: str = ""


def fts_escape(token: str) -> str:
    """Quote a token for safe inclusion in an FTS5 MATCH expression."""
    # FTS5 treats most punctuation as separator; double-quote wrapping avoids
    # accidental operators (AND, OR, NEAR, NOT, etc.)
    return '"' + token.replace('"', '""') + '"'


def parse_query(raw: str) -> ParsedQuery:
    """Parse user input into routed tokens + filters."""
    pq = ParsedQuery()
    pq.raw = raw
    s = nfc(raw.strip())
    if not s:
        return pq

    # 1) Phrase ("...")
    for m in RE_PHRASE.finditer(s):
        pq.phrases.append(m.group(1).strip())
    s = RE_PHRASE.sub(" ", s)

    # 2) Negation -word and -"phrase"
    for m in RE_NEG_PHRASE.finditer(s):
        pq.negations.append(m.group(1).strip())
    s = RE_NEG_PHRASE.sub(" ", s)
    for m in RE_NEG_WORD.finditer(s):
        pq.negations.append(m.group(1).strip())
    s = RE_NEG_WORD.sub(" ", s)

    # 3) year:1990..2000
    m = RE_YEAR_RANGE.search(s)
    if m:
        pq.year_from = int(m.group(1))
        pq.year_to = int(m.group(2))
        s = RE_YEAR_RANGE.sub(" ", s)
    else:
        m = RE_YEAR_SINGLE.search(s)
        if m:
            pq.year_from = pq.year_to = int(m.group(1))
            s = RE_YEAR_SINGLE.sub(" ", s)

    # 4) field:value (after year handling, so year: not double-matched)
    for m in RE_FIELD.finditer(s):
        field, value = m.group(1).lower(), m.group(2)
        if field in FILTER_FIELDS:
            if field == "folder":
                pq.folder = value
            elif field == "lang":
                pq.lang = value
        elif field in FIELD_ALIASES:
            col = FIELD_ALIASES[field]
            pq.field_tokens.append((col, value))
    s = RE_FIELD.sub(" ", s)

    # 5) Remaining tokens → split by whitespace, route by script
    for tok in s.split():
        tok = tok.strip()
        if not tok:
            continue
        if is_cjk(tok):
            # CJK ≥ 3 chars → trigram works well; shorter → unicode61
            if len(tok) >= 3:
                pq.tri_tokens.append(tok)
            else:
                pq.uni_tokens.append(tok)
        else:
            pq.uni_tokens.append(tok)

    return pq


# --- Build FTS5 MATCH expressions ------------------------------------------
def build_match_uni(pq: ParsedQuery) -> str | None:
    """Build a docs_fts_uni MATCH expression. Returns None if no terms."""
    parts: list[str] = []
    # Plain tokens → word prefix (allow stemming-ish behavior)
    for tok in pq.uni_tokens:
        parts.append(fts_escape(tok) + "*")
    # Field-restricted tokens
    for col, val in pq.field_tokens:
        parts.append(f"{col}:{fts_escape(val)}*")
    # Phrases (use NEAR for multi-word phrases)
    for ph in pq.phrases:
        words = ph.split()
        if len(words) == 1:
            parts.append(fts_escape(words[0]) + "*")
        else:
            parts.append('"' + ph.replace('"', '""') + '"')
    if not parts:
        return None
    expr = " AND ".join(parts)
    # Negations
    for neg in pq.negations:
        expr += f" NOT {fts_escape(neg)}*"
    return expr


def build_match_tri(pq: ParsedQuery) -> str | None:
    """docs_fts_tri MATCH expression — only CJK tokens & phrases ≥ 3 chars."""
    parts: list[str] = []
    for tok in pq.tri_tokens:
        parts.append(fts_escape(tok))
    for ph in pq.phrases:
        if len(ph) >= 3:
            parts.append('"' + ph.replace('"', '""') + '"')
    if not parts:
        return None
    expr = " AND ".join(parts)
    for neg in pq.negations:
        if len(neg) >= 3:
            expr += f" NOT {fts_escape(neg)}"
    return expr


# --- SQL Filters ------------------------------------------------------------
def build_filters(pq: ParsedQuery) -> tuple[str, list[Any]]:
    """Build a WHERE-clause fragment (with placeholders) and params."""
    clauses: list[str] = []
    params: list[Any] = []
    if pq.year_from is not None:
        clauses.append("d.year >= ?")
        params.append(pq.year_from)
    if pq.year_to is not None:
        clauses.append("d.year <= ?")
        params.append(pq.year_to)
    if pq.folder:
        clauses.append("d.folder LIKE ?")
        params.append(f"%{pq.folder}%")
    if pq.lang:
        clauses.append("d.lang = ?")
        params.append(pq.lang)
    where = " AND ".join(clauses) if clauses else ""
    return where, params


# --- Search execution -------------------------------------------------------
def get_conn() -> sqlite3.Connection:
    if not SEARCH_DB.exists():
        raise HTTPException(500, "search.sqlite not built yet")
    con = sqlite3.connect(f"file:{SEARCH_DB}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def execute_uni(con: sqlite3.Connection, pq: ParsedQuery,
                limit: int) -> list[dict]:
    expr = build_match_uni(pq)
    if not expr:
        return []
    where, params = build_filters(pq)
    sql = f"""
        SELECT
            d.rowid AS rowid,
            d.drive_id, d.title, d.authors, d.year, d.folder,
            d.relpath, d.filename, d.publisher, d.journal, d.lang,
            d.body_chars,
            ({BM25_WEIGHTS_SQL}) AS bm25,
            snippet(docs_fts_uni, 0, '<mark>', '</mark>', '…', {SNIPPET_LEN_TOKENS}) AS snip_title,
            snippet(docs_fts_uni, 4, '<mark>', '</mark>', '…', {SNIPPET_LEN_TOKENS}) AS snip_body
        FROM docs_fts_uni
        JOIN docs d ON d.rowid = docs_fts_uni.rowid
        WHERE docs_fts_uni MATCH ?
        {('AND ' + where) if where else ''}
        ORDER BY bm25
        LIMIT ?
    """
    return [dict(r) for r in con.execute(sql, [expr, *params, limit * 3]).fetchall()]


def execute_tri(con: sqlite3.Connection, pq: ParsedQuery,
                limit: int) -> list[dict]:
    expr = build_match_tri(pq)
    if not expr:
        return []
    where, params = build_filters(pq)
    sql = f"""
        SELECT
            d.rowid AS rowid,
            d.drive_id, d.title, d.authors, d.year, d.folder,
            d.relpath, d.filename, d.publisher, d.journal, d.lang,
            d.body_chars,
            ({BM25_TRI_SQL}) AS bm25,
            snippet(docs_fts_tri, 0, '<mark>', '</mark>', '…', {SNIPPET_LEN_TOKENS}) AS snip_title,
            snippet(docs_fts_tri, 4, '<mark>', '</mark>', '…', {SNIPPET_LEN_TOKENS}) AS snip_body
        FROM docs_fts_tri
        JOIN docs d ON d.rowid = docs_fts_tri.rowid
        WHERE docs_fts_tri MATCH ?
        {('AND ' + where) if where else ''}
        ORDER BY bm25
        LIMIT ?
    """
    return [dict(r) for r in con.execute(sql, [expr, *params, limit * 3]).fetchall()]


def merge_results(uni: list[dict], tri: list[dict], limit: int) -> list[dict]:
    """Merge by drive_id keeping the best (most negative) BM25 score.

    Note: FTS5 BM25 in SQLite is negative — lower (more negative) is better.
    When merging, we want the smaller (more negative) score.
    """
    by_id: dict[str, dict] = {}
    for hit in uni:
        hit["source"] = "uni"
        by_id[hit["drive_id"]] = hit
    for hit in tri:
        existing = by_id.get(hit["drive_id"])
        if existing is None:
            hit["source"] = "tri"
            by_id[hit["drive_id"]] = hit
        else:
            # Pick the smaller (more negative) score, but combine snippets
            if hit["bm25"] < existing["bm25"]:
                hit["source"] = "uni+tri"
                # Keep richer snippets from uni when both matched
                hit["snip_title"] = existing.get("snip_title") or hit["snip_title"]
                hit["snip_body"] = existing.get("snip_body") or hit["snip_body"]
                by_id[hit["drive_id"]] = hit
            else:
                existing["source"] = "uni+tri"

    out = sorted(by_id.values(), key=lambda h: h["bm25"])
    return out[:limit]


def to_hit_payload(row: dict) -> dict:
    """Project a result row into the JSON shape consumed by the frontend."""
    drive_id = row["drive_id"]
    view_url = f"https://drive.google.com/file/d/{drive_id}/view" if drive_id else None
    return {
        "drive_id": drive_id,
        "title": row.get("title") or row.get("filename") or "(제목 없음)",
        "authors": row.get("authors"),
        "year": row.get("year"),
        "folder": row.get("folder"),
        "relpath": row.get("relpath"),
        "filename": row.get("filename"),
        "publisher": row.get("publisher"),
        "journal": row.get("journal"),
        "lang": row.get("lang"),
        "body_chars": row.get("body_chars"),
        "score": round(-row["bm25"], 3),  # flip to positive for human readability
        "source": row.get("source", "uni"),
        "snippets": {
            "title": row.get("snip_title") or "",
            "body": row.get("snip_body") or "",
        },
        "view_url": view_url,
    }


# --- Authentication ---------------------------------------------------------
_allowed_cache: tuple[float, frozenset] = (-1.0, frozenset())
_token_cache: dict[str, tuple[str, float]] = {}   # sha256(token) → (email, exp)
_token_lock = threading.Lock()
TOKEN_CACHE_MAX = 512


def load_allowed_emails() -> frozenset:
    """Allow-list, re-read whenever the file changes (no restart needed)."""
    global _allowed_cache
    try:
        mtime = ALLOWED_EMAILS_FILE.stat().st_mtime
    except OSError:
        return frozenset()
    if mtime != _allowed_cache[0]:
        emails = set()
        for line in ALLOWED_EMAILS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip().lower()
            if line:
                emails.add(line)
        _allowed_cache = (mtime, frozenset(emails))
    return _allowed_cache[1]


def verify_google_token(token: str) -> dict:
    """Validate a Google ID token (signature, audience, issuer, expiry) and
    return its claims. Raises ValueError if it is not valid."""
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token
    return id_token.verify_oauth2_token(
        token, google_requests.Request(), GOOGLE_CLIENT_ID)


def email_from_token(token: str) -> str:
    """Verified, lower-cased e-mail for a token. Raises ValueError if invalid.

    Verification fetches Google's signing keys over the network, so the
    result is cached until the token expires.
    """
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.time()
    with _token_lock:
        hit = _token_cache.get(key)
        if hit and hit[1] > now:
            return hit[0]
    claims = verify_google_token(token)
    email = str(claims.get("email") or "").strip().lower()
    if not email or claims.get("email_verified") is not True:
        raise ValueError("token has no verified e-mail")
    exp = float(claims.get("exp") or 0)
    with _token_lock:
        if len(_token_cache) >= TOKEN_CACHE_MAX:
            for k in [k for k, v in _token_cache.items() if v[1] <= now]:
                del _token_cache[k]
            if len(_token_cache) >= TOKEN_CACHE_MAX:
                _token_cache.clear()
        _token_cache[key] = (email, exp)
    return email


def require_user(authorization: str | None = Header(None)) -> str:
    """FastAPI dependency: the signed-in, allow-listed user's e-mail."""
    if AUTH_MODE == "off":
        return "local"
    allowed = load_allowed_emails()
    if not GOOGLE_CLIENT_ID or not allowed:
        # Fail closed: a half-configured server must not serve results.
        raise HTTPException(503, "authentication is not configured on the server")
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "sign-in required",
                            headers={"WWW-Authenticate": "Bearer"})
    try:
        email = email_from_token(authorization[7:].strip())
    except Exception:
        raise HTTPException(401, "invalid or expired sign-in",
                            headers={"WWW-Authenticate": "Bearer"})
    if email not in allowed:
        raise HTTPException(403, "this account does not have access to the library")
    return email


# --- FastAPI app ------------------------------------------------------------
app = FastAPI(
    title="HCBS Library Search",
    description="Full-text search across the OCR'd PDF corpus.",
    version="0.2.0-dev",
)

if AUTH_MODE == "off":
    logger.warning("HCBS_AUTH=off — /api/search is open to anyone who can reach "
                   "this server. Do not run a tunnel in this mode.")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET"],
    allow_headers=["*"],
)


@app.get("/api/health")
def health() -> dict:
    """Public liveness probe. Also tells the frontend how to sign in; index
    statistics are behind /api/stats."""
    auth = "off" if AUTH_MODE == "off" else "google"
    return {
        "ok": SEARCH_DB.exists(),
        "auth": auth,
        "client_id": GOOGLE_CLIENT_ID if auth == "google" else None,
    }


@app.get("/api/stats")
def stats(user: str = Depends(require_user)) -> dict:
    """Index statistics, so monitoring can detect drift."""
    con = get_conn()
    n_docs = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    n_body = con.execute("SELECT COUNT(*) FROM docs WHERE body_chars > 0").fetchone()[0]
    size_mb = SEARCH_DB.stat().st_size / 1e6
    return {
        "ok": True,
        "docs": n_docs,
        "with_body": n_body,
        "size_mb": round(size_mb, 1),
    }


@app.get("/api/search")
def search(
    q: str = Query(..., min_length=1, max_length=500, description="search query"),
    limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    folder: str | None = Query(None, description="folder substring filter"),
    lang: str | None = Query(None, description="language code filter (en, ja, ko, …)"),
    year_from: int | None = Query(None, ge=1, le=3000),
    year_to: int | None = Query(None, ge=1, le=3000),
    user: str = Depends(require_user),
) -> dict:
    """Main search endpoint."""
    t0 = time.perf_counter()
    pq = parse_query(q)

    # Merge query-level filters with explicit URL params (URL wins when both set)
    if folder:
        pq.folder = folder
    if lang:
        pq.lang = lang
    if year_from is not None:
        pq.year_from = year_from
    if year_to is not None:
        pq.year_to = year_to

    con = get_conn()
    try:
        uni_hits = execute_uni(con, pq, limit)
        tri_hits = execute_tri(con, pq, limit)
    except sqlite3.OperationalError as e:
        # Likely an FTS5 syntax error from a bad query
        raise HTTPException(400, f"query error: {e}")

    merged = merge_results(uni_hits, tri_hits, limit)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    logger.info("q=%r → uni=%d tri=%d merged=%d in %dms",
                q, len(uni_hits), len(tri_hits), len(merged), elapsed_ms)

    return {
        "query": q,
        "parsed": {
            "uni_tokens": pq.uni_tokens,
            "tri_tokens": pq.tri_tokens,
            "field_tokens": pq.field_tokens,
            "phrases": pq.phrases,
            "negations": pq.negations,
            "filters": {
                "folder": pq.folder,
                "lang": pq.lang,
                "year_from": pq.year_from,
                "year_to": pq.year_to,
            },
        },
        "total": len(merged),
        "took_ms": elapsed_ms,
        "hits": [to_hit_payload(r) for r in merged],
    }


@app.get("/")
def root() -> dict:
    return {
        "name": "HCBS Library Search API",
        "endpoints": ["/api/health", "/api/search?q=<query>"],
    }
