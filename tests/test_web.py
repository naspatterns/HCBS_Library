"""Static checks on the frontend that have bitten before."""
from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent / "web"


def test_sri_hashes_match_the_files():
    """A stale integrity hash makes the browser refuse to run the script."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    tags = re.findall(r'<script src="([^"]+)" integrity="sha384-([^"]+)"', html)
    assert {src for src, _ in tags} >= {"app.js", "lib/sql-wasm.js"}
    for src, expected in tags:
        digest = hashlib.sha384((WEB / src).read_bytes()).digest()
        assert base64.b64encode(digest).decode() == expected, (
            f"{src} changed — update its integrity hash in web/index.html:\n"
            f"  openssl dgst -sha384 -binary web/{src} | openssl base64 -A")


def test_csp_allows_google_sign_in_and_remote_api():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    csp = re.search(r'Content-Security-Policy" content="([^"]+)"', html).group(1)
    rules = {r.split()[0]: r.split()[1:] for r in csp.split(";") if r.strip()}
    assert "https://accounts.google.com/gsi/client" in rules["script-src"]
    assert "https://accounts.google.com/gsi/" in rules["frame-src"]
    assert "https:" in rules["connect-src"]
    assert "'unsafe-inline'" not in rules["script-src"]


def test_search_api_override_is_limited_to_localhost():
    """?api= must not be able to send the sign-in token to another host."""
    js = (WEB / "app.js").read_text(encoding="utf-8")
    m = re.search(r"const LOCAL_API_RE = /(.+)/;", js)
    pattern = re.compile(m.group(1).replace("\\/", "/"))
    assert pattern.match("http://127.0.0.1:8765")
    assert pattern.match("http://localhost:9000")
    for bad in ("https://evil.example", "http://127.0.0.1.evil.example",
                "http://localhost@evil.example", "http://127.0.0.1:8765/x"):
        assert not pattern.match(bad)
