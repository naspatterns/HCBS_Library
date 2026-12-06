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


def _run_js(function_names: list[str], expr: str):
    """Evaluate `expr` in node with the named top-level functions of app.js."""
    import json
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    parts = []
    for name in function_names:
        m = re.search(rf"^function {name}\(.*?^}}\n", js, re.S | re.M)
        assert m, f"{name} not found in app.js"
        parts.append(m.group(0))
    m = re.search(r"^const YEAR_RE = .*$", js, re.M)
    parts.insert(0, m.group(0))
    script = "\n".join(parts) + f"\nconsole.log(JSON.stringify({expr}));"
    out = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_search_key_ignores_latin_diacritics_but_keeps_cjk():
    """siva must find Śiva; Korean and Japanese text must survive folding."""
    got = _run_js(["foldText"], """[
        foldText("Śiva_Nāgārjuna-1990@Mūla.pdf"),
        foldText("중관사상연구"), foldText("ガンジス 真言"), foldText("ＡＢＣ")]""")
    assert got == ["siva nagarjuna 1990 mula pdf", "중관사상연구", "ガンジス 真言", "abc"]


def test_year_is_taken_from_the_filename_only():
    """Extracted years are unreliable; show one only if the filename has it."""
    got = _run_js(["yearFromName"], """[
        yearFromName("Nomura_野村隆_2003@竜光院", 1963),
        yearFromName("Vetter_T_1977_1119", 1977),
        yearFromName("平川著作集第7巻", 1820),
        yearFromName("20200919_workshop", null)]""")
    assert got == [2003, 1977, None, None]


def test_catalog_is_requested_once():
    """A preload whose address differs from the one app.js fetches (it has
    ?v=…) downloads the whole catalog twice."""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "catalog.sqlite" not in html
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert js.count("fetchWithProgress(") == 2          # the definition and one call


def test_database_memory_is_released_after_indexing():
    js = (WEB / "app.js").read_text(encoding="utf-8")
    load = re.search(r"^async function loadDb\(.*?^}\n", js, re.S | re.M).group(0)
    assert load.index("buildDocIndex()") < load.index("db.close()")
    # Nothing may query the database after that.
    rest = js.replace(load, "")
    used = re.findall(r"^(?:async )?function (\w+)\([^)]*\) \{(?:(?!^}\n).)*?\bdb\.(?:exec|prepare)", rest, re.S | re.M)
    assert set(used) <= {"buildDocIndex", "loadAliases"}


def test_published_catalog_has_no_body_text_or_local_paths():
    """data/catalog.sqlite 는 그대로 공개된다."""
    import sqlite3

    db = WEB.parent / "data" / "catalog.sqlite"
    if not db.exists():
        import pytest
        pytest.skip("catalog not built")
    con = sqlite3.connect(str(db))
    try:
        assert con.execute("SELECT count(*) FROM documents WHERE length(coalesce(body, '')) > 0 "
                           "OR length(coalesce(body_lower, '')) > 0").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM documents WHERE coalesce(path, '') <> ''").fetchone()[0] == 0
    finally:
        con.close()
