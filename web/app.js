// HCBS Library — static search UI backed by sql.js
//
// Two search modes:
//   meta: searches title/authors/filename/journal/publisher/keywords
//   body: searches OCR full-text (body_lower), shows snippets

;(function () {
"use strict";

const DB_URL = "../data/catalog.sqlite";
const DB_VERSION = "20261206h"; // bump on each catalog rebuild for cache busting

// ---- Body-search API (Step 2/3 of v0.2 search system) ----
// The body-search backend (server/search_server.py) runs on the admin's Mac
// behind a tunnel; its public address is set in web/config.js.
//
// For development the address can be overridden with ?api=<url> or
// localStorage["hcbs-search-api"], but only to a local server: the page sends
// the user's Google sign-in token to this address, so a crafted link must
// not be able to redirect it to someone else's server.

const SEARCH_API_LOCAL = "http://127.0.0.1:8765";
const LOCAL_API_RE = /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/;

function getSearchApiUrl() {
  var override = new URLSearchParams(window.location.search).get("api");
  if (!override) {
    try { override = localStorage.getItem("hcbs-search-api"); } catch (e) { override = null; }
  }
  if (override) {
    override = override.replace(/\/+$/, "");
    if (LOCAL_API_RE.test(override)) return override;
    console.warn("Ignoring non-local search API override:", override);
  }
  var configured = (window.HCBS_CONFIG && window.HCBS_CONFIG.searchApi) || "";
  return configured.replace(/\/+$/, "") || SEARCH_API_LOCAL;
}

// ---- Google sign-in for body search ----
// Body search is limited to people the Drive library folder is shared with.
// The server tells us (via /api/health) whether sign-in is required and
// which Google client ID to use; we then send the ID token with each search.

const GSI_SRC = "https://accounts.google.com/gsi/client";
let apiInfo = null;      // /api/health response, fetched once
let idToken = null;      // kept in memory only
let idTokenExp = 0;      // epoch seconds
let userEmail = "";
let gsiReady = null;     // Promise, resolves once the Google script is initialised

function parseJwtPayload(token) {
  try {
    var b64 = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    var bytes = Uint8Array.from(atob(b64), function (c) { return c.charCodeAt(0); });
    return JSON.parse(new TextDecoder().decode(bytes));
  } catch (e) {
    return {};
  }
}

function hasValidToken() {
  return !!idToken && Date.now() / 1000 < idTokenExp - 30;
}

function clearToken() {
  idToken = null;
  idTokenExp = 0;
}

function onGoogleCredential(response) {
  var claims = parseJwtPayload(response.credential || "");
  idToken = response.credential || null;
  idTokenExp = claims.exp || (Date.now() / 1000 + 3000);
  userEmail = claims.email || "";
  renderAuthBar();
  loadBodyDocs();
  if (mode === "body") {
    if (qEl && qEl.value.trim()) runSearch(); else showWelcome();
  }
}

function loadGsi(clientId) {
  if (gsiReady) return gsiReady;
  gsiReady = new Promise(function (resolve, reject) {
    var s = document.createElement("script");
    s.src = GSI_SRC;
    s.async = true;
    s.onload = function () {
      try {
        google.accounts.id.initialize({
          client_id: clientId,
          callback: onGoogleCredential,
          auto_select: true,
          cancel_on_tap_outside: false,
        });
        resolve();
      } catch (e) { reject(e); }
    };
    s.onerror = function () { reject(new Error("Google 로그인 스크립트를 불러오지 못했습니다")); };
    document.head.appendChild(s);
  });
  gsiReady.catch(function () { gsiReady = null; });
  return gsiReady;
}

async function getApiInfo() {
  if (apiInfo) return apiInfo;
  var resp = await fetch(getSearchApiUrl() + "/api/health");
  if (!resp.ok) throw new Error("HTTP " + resp.status);
  apiInfo = await resp.json();
  return apiInfo;
}

// The published catalog carries no body text, so the number of full-text
// searchable documents has to come from the search server.
async function loadBodyDocs() {
  try {
    if (apiInfo && apiInfo.auth === "google" && !hasValidToken()) return;
    var headers = hasValidToken() ? { "Authorization": "Bearer " + idToken } : {};
    var resp = await fetch(getSearchApiUrl() + "/api/stats", { headers: headers });
    if (resp.ok) bodyDocs = (await resp.json()).with_body || 0;
  } catch (e) { /* cosmetic only */ }
}

function renderAuthBar() {
  var bar = document.getElementById("auth-bar");
  if (!bar) return;
  bar.textContent = "";
  if (mode !== "body" || !hasValidToken()) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  bar.appendChild(document.createTextNode(userEmail + " 계정으로 로그인됨 · "));
  var out = document.createElement("a");
  out.href = "#";
  out.textContent = "로그아웃";
  out.addEventListener("click", function (e) {
    e.preventDefault();
    signOut();
  });
  bar.appendChild(out);
}

function signOut() {
  clearToken();
  userEmail = "";
  try { google.accounts.id.disableAutoSelect(); } catch (e) { /* script not loaded */ }
  renderAuthBar();
  if (mode === "body") showSignIn();
}

// Show the sign-in prompt in the status area. `denied` is the e-mail that the
// server rejected (signed in, but not on the library's access list).
async function showSignIn(denied) {
  resultsEl.innerHTML = "";
  statusEl.textContent = "";
  var box = document.createElement("div");
  box.className = "signin";
  var p = document.createElement("p");
  if (denied) {
    p.className = "signin-denied";
    p.textContent = denied + " 계정은 도서관 열람 권한이 없습니다. "
      + "Google Drive 도서관 폴더를 공유받은 계정으로 로그인하거나, 관리자에게 공유를 요청해 주세요.";
  } else {
    p.textContent = "본문 검색은 Google Drive 도서관 폴더를 공유받은 분만 이용할 수 있습니다. "
      + "공유받은 Google 계정으로 로그인해 주세요.";
  }
  box.appendChild(p);
  var btn = document.createElement("div");
  btn.id = "gsi-button";
  box.appendChild(btn);
  statusEl.appendChild(box);

  try {
    await loadGsi(apiInfo.client_id);
    google.accounts.id.renderButton(btn, {
      theme: "outline", size: "large", text: "signin_with", locale: "ko",
    });
    if (!denied) google.accounts.id.prompt();
  } catch (e) {
    console.error("Google sign-in init failed:", e);
    btn.textContent = "Google 로그인을 불러오지 못했습니다. 광고 차단 기능을 끄고 새로고침해 주세요.";
  }
}

// ---- Theme toggle (light / dark / auto) ----
// JS controls data-theme attribute on <html>. CSS only defines :root (light) + [data-theme="dark"].

const THEME_KEY = "hcbs-theme";
const THEME_LABELS = { light: "\uB77C\uC774\uD2B8", dark: "\uB2E4\uD06C", auto: "\uC2DC\uC2A4\uD15C" };
// Line icons in the text colour instead of emoji, which every device draws differently.
const THEME_ICONS = {
  light: '<circle cx="8" cy="8" r="3"/><path d="M8 1.5v1.5M8 13v1.5M1.5 8H3M13 8h1.5M3.4 3.4l1 1M11.6 11.6l1 1M3.4 12.6l1-1M11.6 4.4l1-1"/>',
  dark: '<path d="M13 9.5A5.5 5.5 0 0 1 6.5 3 5.5 5.5 0 1 0 13 9.5z"/>',
  auto: '<rect x="2" y="3" width="12" height="8" rx="1.5"/><path d="M6 14h4M8 11v3"/>'
};
const darkMQ = window.matchMedia("(prefers-color-scheme: dark)");

function resolveTheme(pref) {
  return pref === "auto" || !pref ? (darkMQ.matches ? "dark" : "light") : pref;
}

function applyTheme() {
  var pref = localStorage.getItem(THEME_KEY) || "auto";
  document.documentElement.setAttribute("data-theme", resolveTheme(pref));
  var btn = document.getElementById("theme-toggle");
  if (btn) {
    var key = THEME_LABELS[pref] ? pref : "auto";
    btn.innerHTML = '<svg class="icon" viewBox="0 0 16 16" aria-hidden="true">' + THEME_ICONS[key] + '</svg>' +
      THEME_LABELS[key];
  }
}

function cycleTheme() {
  var current = localStorage.getItem(THEME_KEY) || "auto";
  var next = current === "auto" ? "light" : current === "light" ? "dark" : "auto";
  if (next === "auto") { localStorage.removeItem(THEME_KEY); } else { localStorage.setItem(THEME_KEY, next); }
  applyTheme();
}

// Apply immediately to prevent flash of wrong theme
applyTheme();
// Re-apply when system preference changes (only matters in auto mode)
darkMQ.addEventListener("change", applyTheme);

const $ = (sel) => document.querySelector(sel);
const statusEl = $("#status");
const resultsEl = $("#results");
let qEl = null;      // cached after init
let acListEl = null;  // cached after init

let db = null;        // open only while the document index is being built
let ready = false;    // the in-memory index is built
let mode = "meta";
let totalDocs = 0;
let bodyDocs = 0;
const BODY_SEARCH_ENABLED = false; // 1단계: 메타데이터 검색만 공개. 본문 검색 서버를 열면 true 로.
let debounceTimer = null;
let acTimer = null;   // autocomplete debounce
let acIndex = -1;     // currently highlighted autocomplete item

const MODE_PLACEHOLDER = {
  meta: "파일명, 저자, 폴더, 연도로 검색… (예: nagarjuna 1990)",
  body: "OCR 본문에서 키워드 검색…",
};

// ---- Utilities ----

function setStatus(msg, showSpinner) {
  statusEl.textContent = "";
  if (showSpinner) {
    const spin = document.createElement("span");
    spin.className = "spinner";
    statusEl.appendChild(spin);
    statusEl.appendChild(document.createTextNode(" "));
  }
  statusEl.appendChild(document.createTextNode(msg));
}

function showBodyEmptyState(q) {
  statusEl.textContent = "";
  statusEl.appendChild(document.createTextNode(
    "\u201C" + q + "\u201D\uC5D0 \uB300\uD55C \uBCF8\uBB38 \uAC80\uC0C9 \uACB0\uACFC\uAC00 \uC5C6\uC2B5\uB2C8\uB2E4. "
  ));
  const hint = document.createElement("span");
  hint.className = "status-hint";
  hint.textContent = "\uBCF8\uBB38 \uAC80\uC0C9\uC740 OCR \uCC98\uB9AC\uB41C " + bodyDocs.toLocaleString() + "\uAC74\uB9CC \uB300\uC0C1\uC785\uB2C8\uB2E4. ";
  const link = document.createElement("a");
  link.href = "#";
  link.textContent = "\uBA54\uD0C0\uB370\uC774\uD130 \uAC80\uC0C9";
  link.addEventListener("click", function (e) {
    e.preventDefault();
    document.querySelector('[data-mode="meta"]').click();
  });
  hint.appendChild(link);
  hint.appendChild(document.createTextNode("\uC73C\uB85C \uC2DC\uB3C4\uD574\uBCF4\uC138\uC694."));
  statusEl.appendChild(hint);
}

function escapeHtml(s) {
  return (s || "").replace(/[&<>"']/g, function (c) {
    return {"&": "&amp;", "<": "&lt;", ">": "&gt;",
            '"': "&quot;", "'": "&#39;"}[c];
  });
}

// ---- Drive URL helper with ID validation ----

const DRIVE_ID_RE = /^[a-zA-Z0-9_-]{10,}$/;

function driveViewUrl(id) {
  if (!DRIVE_ID_RE.test(id)) return null;
  return "https://drive.google.com/file/d/" + id + "/view";
}

function escapeLike(s) {
  return s.replace(/[\\%_]/g, function (c) { return "\\" + c; });
}

// ---- DB loading with progress & retry ----

async function fetchWithProgress(url, maxRetries) {
  maxRetries = maxRetries || 3;
  for (var attempt = 1; attempt <= maxRetries; attempt++) {
    try {
      var resp = await fetch(url);
      if (!resp.ok) throw new Error("HTTP " + resp.status);

      var total = parseInt(resp.headers.get("Content-Length") || "0", 10);
      if (!total || !resp.body) {
        // No streaming support — fall back to simple download
        var buf = await resp.arrayBuffer();
        return new Uint8Array(buf);
      }

      // Stream with progress
      var reader = resp.body.getReader();
      var chunks = [];
      var received = 0;

      while (true) {
        var result = await reader.read();
        if (result.done) break;
        chunks.push(result.value);
        received += result.value.length;
        var mb = (received / 1e6).toFixed(1);
        var totalMb = (total / 1e6).toFixed(1);
        var pct = Math.round((received / total) * 100);
        setStatus("DB \uB85C\uB529 \uC911\u2026 (" + mb + " / " + totalMb + " MB, " + pct + "%)", true);
      }

      // Merge chunks
      var merged = new Uint8Array(received);
      var offset = 0;
      for (var ci = 0; ci < chunks.length; ci++) {
        merged.set(chunks[ci], offset);
        offset += chunks[ci].length;
      }
      return merged;
    } catch (e) {
      if (attempt < maxRetries) {
        var delay = Math.pow(2, attempt - 1) * 1000;
        console.error("DB fetch attempt " + attempt + " failed:", e);
        setStatus("DB \uB85C\uB4DC \uC2E4\uD328. " + (delay / 1000) + "\uCD08 \uD6C4 \uC7AC\uC2DC\uB3C4\u2026 (" + attempt + "/" + maxRetries + ")", true);
        await new Promise(function (r) { setTimeout(r, delay); });
      } else {
        throw e;
      }
    }
  }
}

// The catalog is kept in the browser's Cache Storage under its version, so a
// return visit needs no download at all. Older versions are removed.
const CATALOG_CACHE = "hcbs-catalog";

async function loadCatalog(url) {
  var store = null;
  try {
    if (window.caches) {
      store = await caches.open(CATALOG_CACHE);
      var hit = await store.match(url);
      if (hit) return new Uint8Array(await hit.arrayBuffer());
    }
  } catch (e) { store = null; }
  var data = await fetchWithProgress(url);
  if (store) {
    try {
      var old = await store.keys();
      await Promise.all(old.map(function (k) { return store.delete(k); }));
      await store.put(url, new Response(data, { headers: { "Content-Type": "application/octet-stream" } }));
    } catch (e) { /* storage full or private mode: the page still works */ }
  }
  return data;
}

async function loadDb() {
  setStatus("DB \uB85C\uB529 \uC911\u2026", true);
  // Start the catalog download before the SQLite engine finishes loading.
  var dbUrl = DB_URL + "?v=" + DB_VERSION;
  var dataPromise = loadCatalog(dbUrl);
  dataPromise.catch(function () { /* reported by the await below */ });
  var SQL = await initSqlJs({ locateFile: function (f) { return "lib/" + f; } });
  var data = await dataPromise;
  db = new SQL.Database(data);
  data = null;

  totalDocs = db.exec(
    "SELECT count(*) FROM documents WHERE is_deleted=0"
  )[0].values[0][0];

  var bodyResult = db.exec(
    "SELECT count(*) FROM documents WHERE is_deleted=0 AND length(body)>100"
  );
  bodyDocs = bodyResult.length ? bodyResult[0].values[0][0] : 0;

  buildDocIndex();
  fillFilters();
  // Everything the search needs is now in plain arrays: give the database's
  // memory (the whole catalog file) back to the browser.
  db.close();
  db = null;
  ready = true;

  // Update footer
  $("#footer small").textContent =
    "HCBS Library \u00B7 Powered by sql.js \u00B7 \uCD1D " + totalDocs.toLocaleString() + "\uAC74 \uC778\uB371\uC2F1";

  showWelcome();
}

// ---- Welcome / empty states ----

function showBodyDisabledNotice() {
  statusEl.textContent = "";
  var notice = document.createElement("span");
  notice.className = "status-hint";
  notice.textContent = "\uBCF8\uBB38 \uAC80\uC0C9\uC740 \uD604\uC7AC \uC9C0\uC6D0\uB418\uC9C0 \uC54A\uC2B5\uB2C8\uB2E4. \uCD94\uD6C4 \uC5C5\uB370\uC774\uD2B8 \uC608\uC815\uC785\uB2C8\uB2E4.";
  statusEl.appendChild(notice);
  resultsEl.innerHTML = "";
}

// The lines above the results that explain a search ("함께 검색 …", "본문에서
// 자주 언급한 자료 …") belong to that search only.
function clearNotes() {
  ["alias-note", "topic-note"].forEach(function (id) {
    var el = document.getElementById(id);
    if (el) el.remove();
  });
}

function showWelcome() {
  clearNotes();
  if (mode === "body" && !BODY_SEARCH_ENABLED) {
    showBodyDisabledNotice();
    return;
  }
  if (mode === "body") {
    setStatus(
      "\uCD1D " + totalDocs.toLocaleString() + "\uAC74\uC758 \uC790\uB8CC"
        + (bodyDocs ? " \u00B7 \uBCF8\uBB38 \uAC80\uC0C9 \uAC00\uB2A5 " + bodyDocs.toLocaleString() + "\uAC74" : "")
        + " \u00B7 \uAC80\uC0C9\uC5B4\uB97C \uC785\uB825\uD558\uC138\uC694",
      false
    );
    // Ask for sign-in up front rather than after the first query.
    getApiInfo().then(function (info) {
      if (mode !== "body" || qEl.value.trim()) return;
      if (info.auth === "google" && !hasValidToken()) { showSignIn(); return; }
      if (!bodyDocs) loadBodyDocs().then(function () {
        if (bodyDocs && mode === "body" && !qEl.value.trim()) showWelcome();
      });
    }).catch(function () { /* server unreachable: reported on search */ });
  } else {
    setStatus(
      "\uCD1D " + totalDocs.toLocaleString() + "\uAC74\uC758 \uC790\uB8CC \u00B7 \uAC80\uC0C9\uC5B4\uB97C \uC785\uB825\uD558\uC138\uC694",
      false
    );
  }
  resultsEl.innerHTML = "";
  if (mode === "meta") renderExamples();
}

// A blank first screen says nothing: offer a few searches that show what
// the box understands. They go away with the first results.
const EXAMPLES = ["nagarjuna 1990", "\u4E2D\u8AD6", "\uAD6C\uC0AC\uB860", "\uC800\uC790:kano", "\uD3F4\uB354:\u5199\u672C"];

function renderExamples() {
  var box = document.createElement("div");
  box.className = "examples";
  box.appendChild(document.createTextNode("\uC608:"));
  EXAMPLES.forEach(function (q) {
    var b = document.createElement("button");
    b.type = "button";
    b.className = "example";
    b.textContent = q;
    b.addEventListener("click", function () { qEl.value = q; runSearch(); });
    box.appendChild(b);
  });
  resultsEl.appendChild(box);
}

// ---- Autocomplete ----
// Extensible: each entry in AC_FIELDS defines a searchable field.
// When OCR metadata (authors, journal, keywords) is populated, just add entries here.

const AC_FIELDS = [
  { column: "title",    label: "제목" },
  { column: "authors",  label: "저자" },
  { column: "journal",  label: "학술지" },
  { column: "keywords", label: "키워드" }
];

const AC_LIMIT = 8;
const AC_MIN_CHARS = 2;
const AC_DEBOUNCE = 150;

function runAutocomplete() {
  var q = qEl.value.trim();

  // Autocomplete is metadata-only; skip in body mode.
  if (mode === "body" || !docs.length || q.length < AC_MIN_CHARS) {
    closeAc();
    return;
  }

  var hits = lastNamed && lastNamed.key === q ? lastNamed.hits : searchDocs(q, "", "", true);
  var seen = {};
  var unique = [];
  for (var i = 0; i < hits.length && unique.length < AC_LIMIT; i++) {
    var d = hits[i];
    if (seen[d.kName]) continue;
    seen[d.kName] = true;
    unique.push({ text: d.name, year: d.shownYear, field: "", column: "title" });
  }

  if (!unique.length) {
    closeAc();
    return;
  }

  renderAcList(unique, q);
}

function pushContentDown() {
  // Push status/results below the AC dropdown so they don't overlap
  requestAnimationFrame(function () {
    var h = acListEl.offsetHeight;
    statusEl.style.marginTop = h ? (h + "px") : "";
  });
}

function resetContentPush() {
  statusEl.style.marginTop = "";
}

function renderAcList(items, q) {
  acListEl.innerHTML = "";
  acIndex = -1;

  for (var i = 0; i < items.length; i++) {
    var item = items[i];
    var li = document.createElement("li");
    li.className = "ac-item";
    li.setAttribute("role", "option");
    li.setAttribute("aria-selected", "false");
    li.id = "ac-opt-" + i;
    li.dataset.text = item.text;
    li.dataset.column = item.column;

    // Title with highlight
    var titleSpan = document.createElement("span");
    titleSpan.className = "ac-title";
    highlightMatch(titleSpan, item.text, q);
    li.appendChild(titleSpan);

    // Year
    if (item.year) {
      var yearSpan = document.createElement("span");
      yearSpan.className = "ac-meta";
      yearSpan.textContent = item.year;
      li.appendChild(yearSpan);
    }

    // Field label (only show if not title)
    if (item.column !== "title") {
      var fieldSpan = document.createElement("span");
      fieldSpan.className = "ac-field";
      fieldSpan.textContent = item.field;
      li.appendChild(fieldSpan);
    }

    li.addEventListener("mousedown", acItemClick);
    acListEl.appendChild(li);
  }

  acListEl.hidden = false;
  qEl.setAttribute("aria-expanded", "true");
  pushContentDown();
}

function highlightMatch(container, text, q) {
  var lower = text.toLowerCase();
  var qLower = q.toLowerCase();
  var idx = lower.indexOf(qLower);
  if (idx < 0) {
    container.textContent = text;
    return;
  }
  container.appendChild(document.createTextNode(text.slice(0, idx)));
  var mark = document.createElement("mark");
  mark.textContent = text.slice(idx, idx + q.length);
  container.appendChild(mark);
  container.appendChild(document.createTextNode(text.slice(idx + q.length)));
}

function acItemClick(e) {
  e.preventDefault();
  var li = e.currentTarget;
  selectAcItem(li);
}

function selectAcItem(li) {
  qEl.value = li.dataset.text;
  closeAc();
  clearTimeout(debounceTimer);
  runSearch();
}

function closeAc() {
  acListEl.hidden = true;
  acListEl.innerHTML = "";
  acIndex = -1;
  qEl.setAttribute("aria-expanded", "false");
  qEl.removeAttribute("aria-activedescendant");
  resetContentPush();
}

function navigateAc(delta) {
  var items = acListEl.querySelectorAll(".ac-item");
  if (!items.length) return;

  // Remove current highlight
  if (acIndex >= 0 && acIndex < items.length) {
    items[acIndex].classList.remove("ac-active");
    items[acIndex].setAttribute("aria-selected", "false");
  }

  // Calculate new index (wrap around)
  acIndex += delta;
  if (acIndex >= items.length) acIndex = 0;
  if (acIndex < 0) acIndex = items.length - 1;

  // Apply highlight
  items[acIndex].classList.add("ac-active");
  items[acIndex].setAttribute("aria-selected", "true");
  items[acIndex].scrollIntoView({ block: "nearest" });
  qEl.setAttribute("aria-activedescendant", items[acIndex].id);
}

// ---- In-memory metadata index ----
// Filenames are the curated metadata of this library (Author_Year@Title.pdf);
// the title/authors/year columns are machine-extracted and often wrong. So
// search and display are built around the filename and its folder path.
//
// Matching is done in memory on folded keys: case-insensitive, Latin
// diacritics ignored (siva = Śiva), punctuation treated as spaces, every
// query word must match. Each word is also tried in two alternate forms that
// the indexer precomputed for every document (indexer/search_keys.py):
//   loose romanisation   natyasastra = naaTyazaastra, krishna = kRSNa
//   hanja reading        佛教 = 仏教 = 불교
// foldText and looseLatin must stay identical to fold_text and loose_latin
// there; tests/fixtures/fold_vectors.json checks both.

// Cards drawn at a time ("더 보기" adds more): fewer on a phone.
const PAGE_SIZE = (typeof window !== "undefined" && window.matchMedia &&
  window.matchMedia("(max-width: 640px)").matches) ? 30 : 50;
let docs = [];
let folderEl = null;
let kindEl = null;
let hanjaReading = {};   // hanja → Korean reading, for the characters in the catalog
let lastHits = [];       // grouped results of the current search
let shownCount = 0;
let vocab = null;        // filename words, built on the first "no results"
let vocabText = "";

function foldText(s) {
  return (s || "")
    .normalize("NFKD")
    .replace(/[̀-ͯ]/g, "")   // Latin combining marks only; kana dakuten (U+3099) stay
    .normalize("NFC")
    .toLowerCase()
    .replace(/[\s_\-@.,;:!?()\[\]{}<>'"`‘’“”·・、。\/\\+&=~|*#]+/g, " ")
    .trim();
}

const LOOSE_RULES = [
  [/chh/g, "c"], [/ch/g, "c"], [/sh/g, "s"], [/z/g, "s"], [/w/g, "v"], [/x/g, "ks"],
  [/aa+/g, "a"], [/ii+/g, "i"], [/uu+/g, "u"], [/ri/g, "r"],
  [/[mn](?=[bcdfghjklpqstvxyz])/g, "n"]
];

function looseLatin(folded) {
  return folded.replace(/[a-z]+/g, function (w) {
    for (var i = 0; i < LOOSE_RULES.length; i++) w = w.replace(LOOSE_RULES[i][0], LOOSE_RULES[i][1]);
    return w;
  });
}

// 龍樹 → 룡수: the per-character reading the indexer stored in search_extra.
function readHanja(folded) {
  var out = "", changed = false;
  for (var i = 0; i < folded.length; i++) {
    var r = hanjaReading[folded[i]];
    if (r) { out += r; changed = true; } else out += folded[i];
  }
  return changed ? out : "";
}

const YEAR_RE = /(^|\D)(1[5-9]\d\d|20[0-2]\d)(?=\D|$)/;

// Only a year that is written in the filename is shown.
function yearFromName(name, extracted) {
  if (extracted && name.indexOf(String(extracted)) >= 0) return extracted;
  var m = YEAR_RE.exec(name);
  return m ? parseInt(m[2], 10) : null;
}

const KIND_LABELS = {
  pdf: "PDF", doc: "Word·RTF", hwp: "한글(HWP)", txt: "텍스트", djvu: "DjVu",
  epub: "EPUB", archive: "압축파일", chm: "CHM", "image-folder": "이미지 묶음",
  "audio-folder": "음원 묶음", "web-folder": "웹페이지 묶음", file: "기타"
};
const DOC_EXT_RE = /\.(pdf|djvu?|epub|docx?|rtf|hwpx?|txt|zip|rar|7z|chm)$/i;

function buildDocIndex() {
  docs = [];
  var cols = {};
  db.exec("PRAGMA table_info(documents)")[0].values.forEach(function (v) { cols[v[1]] = true; });
  var opt = function (c) { return cols[c] ? c : "NULL AS " + c; };
  try {
    var hr = db.exec("SELECT ch, reading FROM hanja_readings");
    if (hr.length) hr[0].values.forEach(function (v) { hanjaReading[v[0]] = v[1]; });
  } catch (e) { /* older catalog without the table */ }

  var stmt = db.prepare(
    "SELECT drive_id, filename, title, authors, year, folder, relpath, size," +
    " publisher, journal, keywords, " +
    ["kind", "item_count", "name_author", "name_year", "name_title",
     "search_path", "search_extra", "verified", "note", "topics"].map(opt).join(", ") +
    " FROM documents WHERE is_deleted = 0"
  );
  var groups = {};
  while (stmt.step()) {
    var r = stmt.getAsObject();
    var kind = r.kind || "pdf";
    var isFolder = /-folder$/.test(kind);
    var name = isFolder ? (r.filename || "") : (r.filename || "").replace(DOC_EXT_RE, "");
    var rel = r.relpath || "";
    var dir = rel.slice(0, Math.max(0, rel.lastIndexOf("/")));
    var at = r.folder ? dir.indexOf(r.folder) : -1;
    if (at > 0) dir = dir.slice(at);
    // A curator's title/author/note (overrides.tsv) is searched like the filename.
    var kName = foldText(r.verified
      ? [name, r.name_title, r.name_author, r.note].filter(Boolean).join(" ") : name);
    var kTitle = foldText(r.title);
    // Extracted title/authors (PDF text, Crossref lookup) are often those of
    // a different paper. Show them only when the filename corroborates them:
    // at least two longer words of the extracted title occur in the filename.
    var looked = !!(r.authors || r.journal);       // a Crossref lookup filled these in
    var trusted = false;
    if (!r.name_title && looked && kTitle && kTitle !== kName) {
      var shared = 0, words = kTitle.split(" ");
      for (var w = 0; w < words.length && shared < 2; w++) {
        if (words[w].length >= 4 && kName.indexOf(words[w]) >= 0) shared++;
      }
      trusted = shared >= 2;
    }
    // A lookup the filename does not corroborate is usually another paper
    // (a physics journal for a Sanskrit article): keep it out of the search.
    // A bundle's keywords are the subfolders merged into it and always count.
    var rest = [];
    if (kTitle && kTitle !== kName && (trusted || !looked)) rest.push(kTitle);
    if (trusted) rest.push(foldText([r.authors, r.journal, r.publisher].filter(Boolean).join(" ")));
    if (r.keywords && (isFolder || trusted)) rest.push(foldText(r.keywords));
    if (r.search_extra) rest.push(r.search_extra);
    var kPath = r.search_path != null ? r.search_path : foldText(dir.split("/").join(" "));
    var d = {
      drive_id: r.drive_id, name: name, folder: r.folder || "", dir: dir, size: r.size,
      kind: kind, items: r.item_count || 0,
      nameTitle: r.name_title || "", nameAuthor: r.name_author || "",
      verified: !!r.verified, note: r.note || "",
      title: trusted ? r.title : "", authors: trusted ? (r.authors || "") : "",
      journal: r.journal || "", publisher: r.publisher || "",
      shownYear: r.name_year || yearFromName(name, r.year),
      kName: kName, kPath: kPath,
      kAuthor: foldText((r.name_author || "") + " " + (trusted ? r.authors || "" : "")),
      kRest: rest.join(" "),     // searched after kName and kPath: no text is stored twice
      // Alias groups the body mentions often, as [grp, count, grp, count, …].
      topics: r.topics ? r.topics.split(/[:,]/).map(Number) : null,
      group: null
    };
    // The same file kept in several folders is shown as one card.
    var gk = isFolder ? null : (r.filename || "").normalize("NFC") + "|" + (r.size || 0);
    if (gk && groups[gk]) { d.group = groups[gk]; d.group.push(d); }
    else { d.group = [d]; if (gk) groups[gk] = d.group; }
    docs.push(d);
  }
  stmt.free();
  loadAliases();
}

// ---- Alias dictionary (data/authority/aliases.tsv, shipped in the catalog) ----
// A query word or phrase that is one spelling of a person, text or school is
// also searched under the other spellings on its line:
//   용수 → Nāgārjuna, 龍樹, ナーガールジュナ, klu sgrub …

let aliasGroups = {};    // grp → { shown: [as written], search: [folded search forms] }
let aliasKeys = {};      // lookup key → [{ g: grp, exact: form as written | null }]
const ALIAS_MAX_WORDS = 4;

// Same rule as is_trigger_only in indexer/search_keys.py.
function aliasTriggerOnly(folded) {
  var s = folded.replace(/ /g, "");
  return /^[a-z0-9]+$/.test(s) ? s.length <= 3 : s.length <= 1;
}

function loadAliases() {
  aliasGroups = {};
  aliasKeys = {};
  var res;
  try { res = db.exec("SELECT grp, form, shown FROM aliases ORDER BY grp, rowid"); }
  catch (e) { return; }                       // older catalog without the table
  if (!res.length) return;
  var addKey = function (key, g, exact) {
    if (!key) return;
    var list = aliasKeys[key] || (aliasKeys[key] = []);
    for (var i = 0; i < list.length; i++) if (list[i].g === g && list[i].exact === exact) return;
    list.push({ g: g, exact: exact });
  };
  res[0].values.forEach(function (v) {
    var g = v[0], form = v[1], f = foldText(form);
    if (!f) return;
    var grp = aliasGroups[g] || (aliasGroups[g] = { shown: [], search: [] });
    if (v[2]) grp.shown.push(form);
    var compact = f.replace(/ /g, "");
    // A one- or two-letter abbreviation must be typed exactly as written (PV, not pv).
    var exact = /^[a-z0-9]{1,2}$/.test(compact) ? form.normalize("NFC") : null;
    var loose = looseLatin(f), reading = readHanja(f);
    [f, loose, reading, compact].forEach(function (k) { addKey(k, g, exact); });
    if (aliasTriggerOnly(f)) return;
    [f, loose, reading].forEach(function (k) {
      if (k && grp.search.indexOf(k) < 0) grp.search.push(k);
    });
  });
}

// Alias groups a run of query words belongs to. `raw` is the text as typed.
function aliasLookup(folded, raw) {
  var keys = [folded, looseLatin(folded), readHanja(folded), folded.replace(/ /g, "")];
  var found = [];
  keys.forEach(function (k) {
    (aliasKeys[k] || []).forEach(function (e) {
      if (e.exact && e.exact !== raw) return;
      if (found.indexOf(e.g) < 0) found.push(e.g);
    });
  });
  return found;
}

function fillFilters() {
  folderEl = document.getElementById("folder");
  kindEl = document.getElementById("kind");
  var fill = function (el, key, label) {
    if (!el) return;
    var counts = {};
    docs.forEach(function (d) { counts[d[key]] = (counts[d[key]] || 0) + 1; });
    Object.keys(counts).sort(function (a, b) { return counts[b] - counts[a]; }).forEach(function (v) {
      var o = document.createElement("option");
      o.value = v;
      o.textContent = label(v) + " (" + counts[v].toLocaleString() + ")";
      el.appendChild(o);
    });
    el.addEventListener("change", runSearch);
  };
  fill(folderEl, "folder", function (v) { return v; });
  fill(kindEl, "kind", function (v) { return KIND_LABELS[v] || v; });
  document.getElementById("filters").classList.remove("hidden");
}

// ---- Query syntax ----
//   word word        every word must match
//   "exact phrase"   words next to each other
//   -word            must not match
//   저자:kano  연도:1990  연도:1990-1999  폴더:真言  (author: year: folder: also work)

const FIELD_NAMES = {
  "저자": "author", "author": "author", "연도": "year", "year": "year",
  "폴더": "folder", "folder": "folder"
};
const QUERY_RE = /(-?)(?:([A-Za-z가-힣]+):)?(?:"([^"]*)"|(\S+))/g;

function termForms(t) {
  var forms = [t], l = looseLatin(t), h = readHanja(t);
  if (l !== t) forms.push(l);
  if (h) forms.push(h);
  return forms;
}

// terms: [{ parts: [forms, …], alias: [search forms], groups: [alias grp], label: text typed }]
// A term matches when every part matches, or when any alias form does, or
// (last) when the document's body mentions one of its alias groups often.
function parseQuery(q, noAlias) {
  var out = { terms: [], not: [], author: [], folder: [], years: null, aliased: [] };
  var plain = [];          // unquoted words in order; null marks a break
  var m;
  QUERY_RE.lastIndex = 0;
  while ((m = QUERY_RE.exec(q))) {
    var field = m[2] ? FIELD_NAMES[m[2].toLowerCase()] : null;
    var raw = m[3] != null ? m[3] : m[4];
    if (m[2] && !field) raw = m[2] + ":" + raw;           // not a field, e.g. "Vol:2"
    if (field === "year") {
      var ym = /^(\d{4})(?:\s*[-~]\s*(\d{4}))?$/.exec(raw);
      if (ym) { out.years = [parseInt(ym[1], 10), parseInt(ym[2] || ym[1], 10)]; continue; }
      field = null;
    }
    var folded = foldText(raw);
    if (!folded) continue;
    // A quoted phrase stays one term; loose words are matched one by one.
    var parts = m[3] != null ? [folded] : folded.split(" ");
    if (!m[1] && !field) {
      if (m[3] != null) {        // a quoted phrase is searched exactly as written
        out.terms.push({ parts: [termForms(folded)], alias: [], groups: [], label: raw });
        plain.push(null);
      } else {
        parts.forEach(function (p) {
          plain.push({ k: p, raw: parts.length === 1 ? raw.normalize("NFC") : p });
        });
      }
      continue;
    }
    var bucket = m[1] ? out.not : field === "author" ? out.author : out.folder;
    parts.forEach(function (p) { bucket.push(termForms(p)); });
    plain.push(null);
  }
  // Longest run of words that is a known spelling becomes one term.
  for (var i = 0; i < plain.length;) {
    if (!plain[i]) { i++; continue; }
    var taken = 1, groups = [];
    if (!noAlias) {
      for (var n = Math.min(ALIAS_MAX_WORDS, plain.length - i); n >= 1 && !groups.length; n--) {
        var run = plain.slice(i, i + n);
        if (run.indexOf(null) >= 0) continue;
        groups = aliasLookup(run.map(function (x) { return x.k; }).join(" "),
                             run.map(function (x) { return x.raw; }).join(" "));
        if (groups.length) taken = n;
      }
    }
    var words = plain.slice(i, i + taken);
    var term = {
      parts: words.map(function (x) { return termForms(x.k); }),
      alias: [], groups: groups, label: words.map(function (x) { return x.raw; }).join(" ")
    };
    if (groups.length) {
      var own = {}, shown = [];
      term.parts.forEach(function (f) { f.forEach(function (x) { own[x] = true; }); });
      var typed = foldText(term.label);
      groups.forEach(function (g) {
        aliasGroups[g].search.forEach(function (f) {
          if (!own[f] && term.alias.indexOf(f) < 0) term.alias.push(f);
        });
        aliasGroups[g].shown.forEach(function (f) {
          if (foldText(f) !== typed && shown.indexOf(f) < 0) shown.push(f);
        });
      });
      if (term.alias.length) out.aliased.push({ label: term.label, forms: shown });
    }
    out.terms.push(term);
    i += taken;
  }
  return out;
}

let lastAliased = [];    // alias expansions used by the latest full search
let lastTopic = new Map();   // document → "용수 132회": found only by what its body mentions
let lastNamed = null;        // { key, hits }: the latest search's hits by name, for autocomplete

function hasAny(hay, forms) {
  for (var i = 0; i < forms.length; i++) if (hay.indexOf(forms[i]) >= 0) return true;
  return false;
}

// Any of the forms anywhere in the document's keys.
function inDoc(d, forms, nameOnly) {
  return hasAny(d.kName, forms) ||
    (!nameOnly && (hasAny(d.kPath, forms) || hasAny(d.kRest, forms)));
}

// Ranking: a word found in the filename outweighs one found in the folder
// path, which outweighs one found only through an alternate spelling or the
// extracted metadata. Among equals, shorter names first, then alphabetical.
// A document none of whose names match can still be found by its body: the
// indexer counted how often each alias group occurs in the OCR text and kept
// the frequent ones (documents.topics). Those rank below every name match:
// the fewer terms a document owes to its body, the higher it stands.
function searchDocs(q, folder, kind, nameOnly, noAlias, noTopic) {
  var pq = parseQuery(q, nameOnly || noAlias);
  var byTopic = new Map();
  if (!nameOnly) { lastAliased = pq.aliased; lastTopic = byTopic; lastNamed = null; }
  if (!pq.terms.length && !pq.author.length && !pq.folder.length && !pq.years) return [];
  var hits = [];
  for (var i = 0; i < docs.length; i++) {
    var d = docs[i];
    if (folder && d.folder !== folder) continue;
    if (kind && d.kind !== kind) continue;
    if (pq.years && !(d.shownYear >= pq.years[0] && d.shownYear <= pq.years[1])) continue;
    var ok = true, score = 0, inName = 0, t, told = "", byBody = 0;
    var padded = " " + d.kName;
    for (t = 0; t < pq.terms.length && ok; t++) {
      var term = pq.terms[t], ts = 0, named = 0, all = true;
      for (var p = 0; p < term.parts.length && all; p++) {
        var forms = term.parts[p], strict = forms[0];
        if (d.kName.indexOf(strict) >= 0) {
          named++;
          ts += padded.indexOf(" " + strict) >= 0 ? 35 : 30;
        } else if (d.kPath.indexOf(strict) >= 0) ts += 12;
        else if (inDoc(d, forms, nameOnly)) ts += 4;
        else all = false;
      }
      if (all && named === term.parts.length) { inName++; score += ts; continue; }
      // Another spelling of the same name: just below the spelling as typed.
      var as = 0;
      if (term.alias.length) {
        if (hasAny(d.kName, term.alias)) as = 28 * term.parts.length;
        else if (!nameOnly && hasAny(d.kPath, term.alias)) as = 10 * term.parts.length;
        else if (!nameOnly && hasAny(d.kRest, term.alias)) as = 4 * term.parts.length;
      }
      if (!all && !as) {
        var tn = 0, tp = d.topics;
        if (tp && !nameOnly && !noTopic) {
          for (var k = 0; k < tp.length; k += 2) {
            if (term.groups.indexOf(tp[k]) >= 0 && tp[k + 1] > tn) tn = tp[k + 1];
          }
        }
        if (!tn) { ok = false; break; }
        score += Math.min(tn, 999) / 1000;
        byBody++;
        told += (told ? ", " : "") + term.label + " " + tn.toLocaleString() + "회";
        continue;
      }
      if (as >= 28 && (!all || as > ts)) inName++;
      score += all ? Math.max(ts, as) : as;
    }
    for (t = 0; t < pq.not.length && ok; t++) if (inDoc(d, pq.not[t], false)) ok = false;
    for (t = 0; t < pq.author.length && ok; t++) {
      if (!hasAny(d.kAuthor + " " + d.kName, pq.author[t])) ok = false;
    }
    for (t = 0; t < pq.folder.length && ok; t++) if (!hasAny(d.kPath, pq.folder[t])) ok = false;
    if (!ok) continue;
    if (pq.terms.length && inName === pq.terms.length) score += 1000;
    hits.push({ d: d, s: score, told: told, body: byBody, named: pq.terms.length > 0 && inName === pq.terms.length });
  }
  hits.sort(function (a, b) {
    // Every term found in the names or metadata comes before any document
    // that needed its body for one of them, however well its other terms match.
    return a.body - b.body || b.s - a.s || a.d.name.length - b.d.name.length || a.d.name.localeCompare(b.d.name);
  });
  // Collapse copies of the same file, keeping the best-ranked one.
  var seen = new Set(), out = [];
  for (var h = 0; h < hits.length; h++) {
    var g = hits[h].d.group;
    if (seen.has(g)) continue;
    seen.add(g);
    out.push(hits[h].d);
    if (hits[h].told) byTopic.set(hits[h].d, hits[h].told);
  }
  // Autocomplete lists the names that matched; it reuses this pass instead
  // of scanning every document a second time for the same keystroke.
  if (!nameOnly && !folder && !kind) {
    lastNamed = { key: q, hits: hits.filter(function (x) { return x.named; }).map(function (x) { return x.d; }) };
  }
  return out;
}

// ---- "Did you mean" for a query with no results ----

function editDistanceWithin(a, b, max) {
  if (Math.abs(a.length - b.length) > max) return false;
  var prev = [], cur = [], i, j;
  for (j = 0; j <= b.length; j++) prev[j] = j;
  for (i = 1; i <= a.length; i++) {
    cur = [i];
    var best = cur[0];
    for (j = 1; j <= b.length; j++) {
      cur[j] = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
      if (cur[j] < best) best = cur[j];
    }
    if (best > max) return false;
    prev = cur;
  }
  return prev[b.length] <= max;
}

function suggestQuery(q) {
  if (!vocab) {
    vocab = {};
    docs.forEach(function (d) {
      (d.kName + " " + d.kPath).split(" ").forEach(function (w) {
        if (w.length >= 4) vocab[w] = (vocab[w] || 0) + 1;
      });
    });
  }
  if (!vocabText) vocabText = Object.keys(vocab).join(" ");
  var words = foldText(q).split(" ").filter(Boolean), changed = false;
  // Words written apart that the library writes together: "maha bhasya".
  if (words.length > 1 && vocab[words.join("")]) return words.join("");
  var fixed = words.map(function (w) {
    if (w.length < 4 || vocab[w] || vocabText.indexOf(w) >= 0) return w;
    var max = w.length >= 8 ? 2 : 1, best = null, bestN = 0;
    for (var v in vocab) {
      if (vocab[v] > bestN && editDistanceWithin(w, v, max)) { best = v; bestN = vocab[v]; }
    }
    if (best) { changed = true; return best; }
    return w;
  });
  return changed ? fixed.join(" ") : "";
}

// ---- Search ----

function runSearch() {
  if (mode === "body") {
    runBodySearch();
    return;
  }
  if (!ready) return;
  var q = qEl.value.trim();

  if (!q) {
    showWelcome();
    return;
  }

  var plainOnly = aliasOffFor === q;
  if (!plainOnly) aliasOffFor = null;
  var noTopic = topicOffFor === q;
  if (!noTopic) topicOffFor = null;
  renderResults(searchDocs(q, folderEl ? folderEl.value : "", kindEl ? kindEl.value : "", false, plainOnly, noTopic), q);
}

let aliasOffFor = null;  // the query the reader asked to search without aliases
let topicOffFor = null;  // the query the reader asked to search without body mentions

// "이름·폴더 64건 + 본문에서 자주 언급 196건" with a way to leave the latter out.
function renderTopicNote(q, total) {
  var old = document.getElementById("topic-note");
  if (old) old.remove();
  var off = topicOffFor === q;
  if (!lastTopic.size && !off) return;
  var note = document.createElement("div");
  note.id = "topic-note";
  note.className = "alias-note";
  var link = document.createElement("a");
  link.href = "#";
  if (off) {
    note.appendChild(document.createTextNode("본문에서만 언급한 자료는 뺐습니다. "));
    link.textContent = "본문에서 자주 언급한 자료도 보기";
  } else {
    note.appendChild(document.createTextNode(
      "이름·폴더로 찾은 " + (total - lastTopic.size).toLocaleString() + "건 아래에, 본문에서 자주 언급한 자료 " +
      lastTopic.size.toLocaleString() + "건을 더했습니다. "));
    link.textContent = "본문 언급 자료 빼기";
  }
  link.addEventListener("click", function (e) {
    e.preventDefault();
    topicOffFor = off ? null : q;
    runSearch();
  });
  note.appendChild(link);
  resultsEl.parentNode.insertBefore(note, resultsEl);
}

// "함께 검색: 龍樹, Nāgārjuna …" under the result count, with a way to turn it off.
function renderAliasNote(q) {
  var old = document.getElementById("alias-note");
  if (old) old.remove();
  var off = aliasOffFor === q;
  if (!lastAliased.length && !off) return;
  var note = document.createElement("div");
  note.id = "alias-note";
  note.className = "alias-note";
  var link = document.createElement("a");
  link.href = "#";
  if (off) {
    note.appendChild(document.createTextNode("입력한 표기로만 찾았습니다. "));
    link.textContent = "다른 표기도 함께 찾기";
  } else {
    lastAliased.forEach(function (a) {
      var line = document.createElement("span");
      var forms = a.forms.slice(0, 8).join(", ") + (a.forms.length > 8 ? " …" : "");
      line.textContent = "함께 검색 — " + a.label + ": " + forms + " ";
      note.appendChild(line);
    });
    link.textContent = "입력한 표기로만 찾기";
  }
  link.addEventListener("click", function (e) {
    e.preventDefault();
    aliasOffFor = off ? null : q;
    runSearch();
  });
  note.appendChild(link);
  resultsEl.parentNode.insertBefore(note, resultsEl);
}

// ---- Body search via external API (search_server.py) ----

let bodySearchAbort = null;  // AbortController for in-flight body request

async function runBodySearch() {
  if (!BODY_SEARCH_ENABLED) {
    showBodyDisabledNotice();
    return;
  }
  var q = qEl.value.trim();
  if (!q) {
    showWelcome();
    return;
  }

  // Cancel any in-flight request to avoid out-of-order results
  if (bodySearchAbort) bodySearchAbort.abort();
  bodySearchAbort = new AbortController();
  var signal = bodySearchAbort.signal;

  setStatus("\uBCF8\uBB38 \uAC80\uC0C9 \uC911\u2026", true);
  resultsEl.innerHTML = "";

  var url = getSearchApiUrl() + "/api/search?q=" + encodeURIComponent(q) + "&limit=50";
  try {
    var info = await getApiInfo();
    if (signal.aborted) return;
    var headers = {};
    if (info.auth === "google") {
      if (!hasValidToken()) {
        clearToken();
        renderAuthBar();
        showSignIn();
        return;
      }
      headers["Authorization"] = "Bearer " + idToken;
    }
    var resp = await fetch(url, { signal: signal, headers: headers });
    if (resp.status === 401 && info.auth === "google") {
      clearToken();
      renderAuthBar();
      showSignIn();
      return;
    }
    if (resp.status === 403 && info.auth === "google") {
      var deniedEmail = userEmail;
      clearToken();
      renderAuthBar();
      showSignIn(deniedEmail || "\uC774");
      return;
    }
    if (resp.status === 503) {
      setStatus("\uBCF8\uBB38 \uAC80\uC0C9 \uC11C\uBC84\uC758 \uB85C\uADF8\uC778 \uC124\uC815\uC774 \uC544\uC9C1 \uB05D\uB098\uC9C0 \uC54A\uC558\uC2B5\uB2C8\uB2E4. \uAD00\uB9AC\uC790\uC5D0\uAC8C \uBB38\uC758\uD574 \uC8FC\uC138\uC694.", false);
      return;
    }
    if (!resp.ok) {
      var errText = await resp.text().catch(function () { return ""; });
      throw new Error("HTTP " + resp.status + (errText ? " \u2014 " + errText : ""));
    }
    var data = await resp.json();
    renderBodyResults(data, q);
  } catch (e) {
    if (e.name === "AbortError") return;
    console.error("Body search error:", e);
    setStatus("", false);
    var msg = document.createElement("div");
    msg.className = "status-hint";
    msg.appendChild(document.createTextNode(
      "\uBCF8\uBB38 \uAC80\uC0C9 \uC11C\uBC84\uC5D0 \uC5F0\uACB0\uD560 \uC218 \uC5C6\uC2B5\uB2C8\uB2E4. "
    ));
    var small = document.createElement("small");
    small.textContent = "(" + url + ")";
    msg.appendChild(small);
    statusEl.appendChild(msg);
  }
}

// Render an FTS5 snippet that contains <mark>\u2026</mark> tags.
// Server returns plain text + literal <mark>/</mark> wrappers. To avoid XSS,
// we split on those wrappers and build DOM nodes manually (textContent for
// the body, <mark> element for highlights).
function renderSnippet(el, snippetText) {
  if (!snippetText) return;
  var parts = snippetText.split(/(<mark>|<\/mark>)/);
  var inMark = false;
  for (var i = 0; i < parts.length; i++) {
    var p = parts[i];
    if (p === "<mark>") { inMark = true; continue; }
    if (p === "</mark>") { inMark = false; continue; }
    if (!p) continue;
    if (inMark) {
      var m = document.createElement("mark");
      m.textContent = p;
      el.appendChild(m);
    } else {
      el.appendChild(document.createTextNode(p));
    }
  }
}

function renderBodyResults(data, q) {
  resultsEl.innerHTML = "";

  if (!data.hits || !data.hits.length) {
    showBodyEmptyState(q);
    return;
  }

  setStatus(
    "\uBCF8\uBB38 \uAC80\uC0C9 \uACB0\uACFC " + data.hits.length + "\uAC74 \u00B7 " + data.took_ms + "ms",
    false
  );

  for (var i = 0; i < data.hits.length; i++) {
    var h = data.hits[i];
    var card = document.createElement("article");
    card.className = "card";

    // Header (title + year)
    var header = document.createElement("div");
    header.className = "card-header";
    var titleEl = document.createElement("h3");
    titleEl.className = "card-title";
    titleEl.textContent = h.title || h.filename || "(\uC81C\uBAA9 \uC5C6\uC74C)";
    header.appendChild(titleEl);
    if (h.year) {
      var yearEl = document.createElement("span");
      yearEl.className = "card-year";
      yearEl.textContent = h.year;
      header.appendChild(yearEl);
    }
    card.appendChild(header);

    // Authors / folder line
    if (h.authors) {
      var au = document.createElement("div");
      au.className = "card-authors";
      au.textContent = h.authors;
      card.appendChild(au);
    }
    var meta = document.createElement("div");
    meta.className = "card-meta";
    var folderSpan = document.createElement("span");
    folderSpan.className = "card-journal";
    folderSpan.textContent = h.folder || "";
    meta.appendChild(folderSpan);
    card.appendChild(meta);

    // Body snippet
    if (h.snippets && h.snippets.body) {
      var snip = document.createElement("div");
      snip.className = "card-snippet";
      renderSnippet(snip, h.snippets.body);
      card.appendChild(snip);
    }

    // Actions
    var actions = document.createElement("div");
    actions.className = "card-actions";
    var btns = document.createElement("div");
    btns.className = "card-buttons";
    if (h.view_url) {
      var a = document.createElement("a");
      a.className = "btn-primary";
      a.href = h.view_url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.textContent = "Drive\uC5D0\uC11C \uC5F4\uAE30 \u2197";
      btns.appendChild(a);
    } else {
      var ns = document.createElement("span");
      ns.className = "no-drive";
      ns.textContent = "Drive ID \uC5C6\uC74C";
      btns.appendChild(ns);
    }
    actions.appendChild(btns);

    var score = document.createElement("span");
    score.className = "card-size";
    score.textContent = "score " + h.score.toFixed(2) + " \u00B7 " + (h.source || "uni");
    actions.appendChild(score);

    card.appendChild(actions);
    resultsEl.appendChild(card);
  }
}

// ---- Render ----

function driveFolderUrl(id) {
  if (!/^[A-Za-z0-9_-]+$/.test(id || "")) return null;
  return "https://drive.google.com/drive/folders/" + id;
}

function openLink(d, label) {
  var url = /-folder$/.test(d.kind) ? driveFolderUrl(d.drive_id) : driveViewUrl(d.drive_id);
  if (!url) return '<span class="no-drive">Drive ID 없음</span>';
  return '<a class="btn-primary" href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' +
    escapeHtml(label) + ' ↗</a>';
}

function cardHtml(r) {
  var isFolder = /-folder$/.test(r.kind);
  var unit = { "audio-folder": ["음원 ", "개"], "web-folder": ["웹페이지 ", "쪽"] }[r.kind] || ["이미지 ", "장"];
  var sizeText = isFolder ? unit[0] + r.items.toLocaleString() + unit[1]
    : (r.size ? (r.size / 1e6).toFixed(1) + " MB" : "");
  var heading = r.nameTitle || r.name;
  var badge = r.kind !== "pdf"
    ? '<span class="kind-badge">' + escapeHtml(KIND_LABELS[r.kind] || r.kind) + '</span> ' : "";

  // Machine-extracted metadata, shown as a secondary line and labelled as such.
  var extra = "";
  if (r.title) {
    var parts = [r.title, r.authors, r.journal, r.publisher].filter(Boolean);
    extra = '<div class="card-extracted" title="PDF에서 자동 추출한 정보입니다. 정확하지 않을 수 있습니다.">' +
      '<span class="card-extracted-label">자동 추출</span> ' + parts.map(escapeHtml).join(" · ") + '</div>';
  }

  var places = r.group.length > 1
    ? '<details class="card-copies"><summary>같은 파일이 ' + r.group.length + '곳에 있습니다</summary><ul>' +
      r.group.map(function (g) {
        var u = driveViewUrl(g.drive_id);
        var p = escapeHtml(g.dir.split("/").join(" › "));
        return '<li>' + (u ? '<a href="' + escapeHtml(u) + '" target="_blank" rel="noopener noreferrer">' + p + ' ↗</a>' : p) + '</li>';
      }).join("") + '</ul></details>'
    : "";

  return '<div class="card-header">' +
      '<h3 class="card-title" title="' + escapeHtml(r.name) + '">' + badge + escapeHtml(heading) + '</h3>' +
      (r.shownYear ? '<span class="card-year">' + r.shownYear + '</span>' : "") +
    '</div>' +
    (r.nameAuthor ? '<div class="card-authors">' + escapeHtml(r.nameAuthor) + '</div>' : "") +
    extra +
    (lastTopic.has(r) ? '<div class="card-topic" title="파일 이름이 아니라 OCR 본문에 자주 나옵니다.">' +
      '<span class="card-extracted-label">본문에서 자주 언급</span> ' + escapeHtml(lastTopic.get(r)) + '</div>' : "") +
    (r.verified ? '<div class="card-verified" title="' + escapeHtml(r.name) + '">' +
      '<span class="card-verified-label">확인된 서지</span> ' + escapeHtml(r.note || r.name) + '</div>' : "") +
    (r.dir ? '<div class="card-path"><a href="' + escapeHtml(browseHash(r.dir)) +
      '" title="이 폴더 훑어보기">' + escapeHtml(r.dir.split("/").join(" › ")) + '</a></div>' : "") +
    places +
    '<div class="card-actions">' +
      '<div class="card-buttons">' + openLink(r, isFolder ? "Drive 폴더 열기" : "Drive에서 열기") + '</div>' +
      '<span class="card-size">' + sizeText + '</span>' +
    '</div>';
}

function renderMore() {
  var more = document.getElementById("more");
  if (more) more.remove();
  var end = Math.min(shownCount + PAGE_SIZE, lastHits.length);
  for (var i = shownCount; i < end; i++) {
    // One line where the name matches end and the body-only matches begin.
    if (lastTopic.has(lastHits[i]) && (i === 0 || !lastTopic.has(lastHits[i - 1]))) {
      var rule = document.createElement("div");
      rule.className = "results-divider";
      rule.setAttribute("role", "separator");
      rule.innerHTML = '<span class="results-divider-text">여기부터는 본문에서 자주 언급한 자료 <b>' +
        lastTopic.size.toLocaleString() + '건</b><small>파일 이름에는 없지만 OCR 본문에 자주 나옵니다</small></span>';
      resultsEl.appendChild(rule);
    }
    var card = document.createElement("article");
    card.className = "card";
    card.innerHTML = cardHtml(lastHits[i]);
    resultsEl.appendChild(card);
  }
  shownCount = end;
  if (shownCount < lastHits.length) {
    var btn = document.createElement("button");
    btn.id = "more";
    btn.className = "btn-more";
    btn.textContent = "더 보기 (" + (lastHits.length - shownCount).toLocaleString() + "건 남음)";
    btn.addEventListener("click", renderMore);
    resultsEl.appendChild(btn);
  }
}

function renderResults(hits, q) {
  resultsEl.innerHTML = "";
  lastHits = hits;
  shownCount = 0;
  var told = lastTopic;        // the "did you mean" probe below runs another search
  renderAliasNote(q);
  renderTopicNote(q, hits.length);

  if (!hits.length) {
    statusEl.textContent = "“" + q + "”에 대한 검색 결과가 없습니다.";
    var alt = suggestQuery(q);
    var found = alt && searchDocs(alt, "", "", false).length;
    lastTopic = told; lastNamed = null;
    if (found) {
      statusEl.appendChild(document.createTextNode(" 혹시 "));
      var a = document.createElement("a");
      a.href = "#";
      a.textContent = alt;
      a.addEventListener("click", function (e) {
        e.preventDefault();
        qEl.value = alt;
        runSearch();
      });
      statusEl.appendChild(a);
      statusEl.appendChild(document.createTextNode(" 을(를) 찾으셨나요?"));
    }
    return;
  }

  setStatus("검색 결과 " + hits.length.toLocaleString() + "건", false);
  renderMore();
}

// ---- Browse: walk the folder tree without a query ----
// The address keeps the place (#browse=<folder path>), so a folder can be
// bookmarked or shared and the browser's back button works.

let tree = null;         // folder path → { subs: { name: documents beneath }, docs: [] }

function browseHash(path) {
  return "#browse=" + encodeURIComponent(path || "");
}

function browsePathFromHash() {
  var m = /^#browse=(.*)$/.exec(location.hash);
  if (!m) return null;
  try { return decodeURIComponent(m[1]); } catch (e) { return ""; }
}

function buildTree() {
  tree = { "": { subs: {}, docs: [] } };
  docs.forEach(function (d) {
    var parts = d.dir ? d.dir.split("/") : [], at = "";
    for (var i = 0; i < parts.length; i++) {
      var node = tree[at];
      node.subs[parts[i]] = (node.subs[parts[i]] || 0) + 1;
      at = at ? at + "/" + parts[i] : parts[i];
      if (!tree[at]) tree[at] = { subs: {}, docs: [] };
    }
    tree[at].docs.push(d);
  });
}

function nameOrder(a, b) {
  return a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" });
}

function renderBrowse() {
  if (!tree) buildTree();
  var path = browsePathFromHash() || "";
  var node = tree[path];
  if (!node) { path = ""; node = tree[""]; }
  clearNotes();

  // Breadcrumb in the status line.
  statusEl.textContent = "";
  var crumbs = document.createElement("nav");
  crumbs.className = "crumbs";
  crumbs.setAttribute("aria-label", "현재 폴더");
  var parts = path ? path.split("/") : [], at = "";
  var add = function (label, target, current) {
    var el = document.createElement(current ? "span" : "a");
    el.textContent = label;
    if (current) el.className = "crumb-current"; else el.href = browseHash(target);
    crumbs.appendChild(el);
  };
  add("도서관", "", !parts.length);
  parts.forEach(function (p, i) {
    crumbs.appendChild(document.createTextNode(" › "));
    at = at ? at + "/" + p : p;
    add(p, at, i === parts.length - 1);
  });
  statusEl.appendChild(crumbs);

  resultsEl.innerHTML = "";
  var names = Object.keys(node.subs).sort(nameOrder);
  if (names.length) {
    var list = document.createElement("ul");
    list.className = "folder-list";
    names.forEach(function (n) {
      var li = document.createElement("li"), a = document.createElement("a");
      a.href = browseHash(path ? path + "/" + n : n);
      a.className = "folder-link";
      var label = document.createElement("span");
      label.className = "folder-name";
      label.textContent = n;
      var count = document.createElement("span");
      count.className = "folder-count";
      count.textContent = node.subs[n].toLocaleString() + "건";
      a.appendChild(label);
      a.appendChild(count);
      li.appendChild(a);
      list.appendChild(li);
    });
    resultsEl.appendChild(list);
  }
  var summary = document.createElement("p");
  summary.className = "browse-summary";
  summary.textContent = (names.length ? "하위 폴더 " + names.length.toLocaleString() + "개 · " : "") +
    "이 폴더의 자료 " + node.docs.length.toLocaleString() + "건";
  resultsEl.appendChild(summary);

  lastHits = node.docs.slice().sort(function (a, b) { return nameOrder(a.name, b.name); });
  shownCount = 0;
  renderMore();
  window.scrollTo(0, 0);
}

function setMode(next) {
  mode = next;
  document.body.classList.toggle("mode-browse", mode === "browse");
  document.querySelectorAll(".mode-tab").forEach(function (b) {
    var on = b.dataset.mode === mode;
    b.classList.toggle("active", on);
    b.setAttribute("aria-selected", on ? "true" : "false");
  });
  if (MODE_PLACEHOLDER[mode]) qEl.placeholder = MODE_PLACEHOLDER[mode];
  renderAuthBar();
  if (mode === "browse") {
    if (browsePathFromHash() == null) history.replaceState(null, "", browseHash(""));
    renderBrowse();
    return;
  }
  if (browsePathFromHash() != null) history.replaceState(null, "", location.pathname + location.search);
  if (qEl.value.trim()) runSearch(); else showWelcome();
}

// ---- Init ----

async function init() {
  // Cache frequently used elements
  qEl = $("#q");
  acListEl = $("#ac-list");

  // Theme click handler (theme itself already applied above, before DOM ready)
  document.getElementById("theme-toggle").addEventListener("click", cycleTheme);

  try {
    await loadDb();
  } catch (e) {
    console.error("DB init failed:", e);
    setStatus("DB \uCD08\uAE30\uD654 \uC2E4\uD328. \uD398\uC774\uC9C0\uB97C \uC0C8\uB85C\uACE0\uCE68\uD574\uC8FC\uC138\uC694.", false);
    return;
  }

  // Mode tabs
  document.querySelectorAll(".mode-tab").forEach(function (btn) {
    btn.addEventListener("click", function () {
      if (btn.classList.contains("disabled")) return;
      setMode(btn.dataset.mode);
    });
  });

  // A folder link (card path, breadcrumb, folder list) or a bookmarked address.
  window.addEventListener("hashchange", function () {
    if (browsePathFromHash() == null) return;
    if (mode === "browse") renderBrowse(); else setMode("browse");
  });
  if (browsePathFromHash() != null) setMode("browse");

  // Search button
  $("#go").addEventListener("click", runSearch);

  // Keyboard navigation for autocomplete + search
  qEl.addEventListener("keydown", function (e) {
    var isOpen = !acListEl.hidden;

    if (e.key === "ArrowDown" && isOpen) {
      e.preventDefault();
      navigateAc(1);
    } else if (e.key === "ArrowUp" && isOpen) {
      e.preventDefault();
      navigateAc(-1);
    } else if (e.key === "Escape" && isOpen) {
      e.preventDefault();
      closeAc();
    } else if (e.key === "Enter") {
      clearTimeout(debounceTimer);
      clearTimeout(acTimer);
      if (isOpen && acIndex >= 0) {
        e.preventDefault();
        var items = acListEl.querySelectorAll(".ac-item");
        if (items[acIndex]) selectAcItem(items[acIndex]);
      } else {
        closeAc();
        runSearch();
      }
    }
  });

  // Debounced auto-search + autocomplete on typing
  qEl.addEventListener("input", function () {
    clearTimeout(debounceTimer);
    clearTimeout(acTimer);
    // One letter matches most of the library: search it only on Enter.
    if (qEl.value.trim().length === 1) { closeAc(); return; }
    // One pass serves both: the search runs, then autocomplete reuses its hits.
    debounceTimer = setTimeout(function () { runSearch(); runAutocomplete(); }, 200);
  });

  // Close autocomplete on outside click
  document.addEventListener("click", function (e) {
    if (!e.target.closest(".ac-wrapper")) closeAc();
  });

}

// DOMContentLoaded may have already fired (e.g. scripts loaded with SRI after DOM ready)
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}

})();
