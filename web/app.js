// HCBS Library — static search UI backed by sql.js
//
// Two search modes:
//   meta: searches title/authors/filename/journal/publisher/keywords
//   body: searches OCR full-text (body_lower), shows snippets

;(function () {
"use strict";

const DB_URL = "../data/catalog.sqlite";
const DB_VERSION = "20261205"; // bump on each catalog rebuild for cache busting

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
const THEME_LABELS = { light: "\u2600\uFE0F \uB77C\uC774\uD2B8", dark: "\uD83C\uDF19 \uB2E4\uD06C", auto: "\uD83D\uDCBB \uC2DC\uC2A4\uD15C" };
const darkMQ = window.matchMedia("(prefers-color-scheme: dark)");

function resolveTheme(pref) {
  return pref === "auto" || !pref ? (darkMQ.matches ? "dark" : "light") : pref;
}

function applyTheme() {
  var pref = localStorage.getItem(THEME_KEY) || "auto";
  document.documentElement.setAttribute("data-theme", resolveTheme(pref));
  var btn = document.getElementById("theme-toggle");
  if (btn) btn.textContent = THEME_LABELS[pref] || THEME_LABELS.auto;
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

let db = null;
let mode = "meta";
let totalDocs = 0;
let bodyDocs = 0;
const BODY_SEARCH_ENABLED = false; // 1단계: 메타데이터 검색만 공개. 본문 검색 서버를 열면 true 로.
let debounceTimer = null;
let acTimer = null;   // autocomplete debounce
let acIndex = -1;     // currently highlighted autocomplete item

const MODE_PLACEHOLDER = {
  meta: "파일명, 저자, 연도로 검색… (예: nagarjuna 1990)",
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

async function loadDb() {
  setStatus("DB \uB85C\uB529 \uC911\u2026", true);
  var SQL = await initSqlJs({ locateFile: function (f) { return "lib/" + f; } });

  var dbUrl = DB_URL + "?v=" + DB_VERSION;
  var data = await fetchWithProgress(dbUrl);
  db = new SQL.Database(data);

  totalDocs = db.exec(
    "SELECT count(*) FROM documents WHERE is_deleted=0"
  )[0].values[0][0];

  var bodyResult = db.exec(
    "SELECT count(*) FROM documents WHERE is_deleted=0 AND length(body)>100"
  );
  bodyDocs = bodyResult.length ? bodyResult[0].values[0][0] : 0;

  buildDocIndex();
  fillFolderFilter();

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

function showWelcome() {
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

  var hits = searchDocs(q, "", true);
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
// search and display are built around the filename, and matching is done in
// memory on a folded key: case-insensitive, Latin diacritics ignored
// (siva = Śiva), punctuation treated as spaces, every query word must match.

const RESULT_LIMIT = 200;
let docs = [];
let folderEl = null;

function foldText(s) {
  return (s || "")
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")   // Latin combining marks only; kana dakuten (U+3099) stay
    .normalize("NFC")
    .toLowerCase()
    .replace(/[\s_\-@.,;:!?()\[\]{}<>'"`\u2018\u2019\u201C\u201D\u00B7\u30FB\/\\+&=~|*#]+/g, " ")
    .trim();
}

const YEAR_RE = /(^|\D)(1[5-9]\d\d|20[0-2]\d)(?=\D|$)/;

// Only a year that is written in the filename is shown.
function yearFromName(name, extracted) {
  if (extracted && name.indexOf(String(extracted)) >= 0) return extracted;
  var m = YEAR_RE.exec(name);
  return m ? parseInt(m[2], 10) : null;
}

function buildDocIndex() {
  docs = [];
  var stmt = db.prepare(
    "SELECT drive_id, filename, title, authors, year, folder, relpath, size," +
    " publisher, place, journal, keywords" +
    " FROM documents WHERE is_deleted = 0"
  );
  while (stmt.step()) {
    var r = stmt.getAsObject();
    var name = (r.filename || "").replace(/\.pdf$/i, "");
    var rel = r.relpath || "";
    var dir = rel.slice(0, Math.max(0, rel.lastIndexOf("/")));
    var at = r.folder ? dir.indexOf(r.folder) : -1;
    if (at > 0) dir = dir.slice(at);
    var kName = foldText(name);
    var kTitle = foldText(r.title);
    // Extracted title/authors (PDF text, Crossref lookup) are often those of
    // a different paper. Show them only when the filename corroborates them:
    // at least two longer words of the extracted title occur in the filename.
    var trusted = false;
    if ((r.authors || r.journal) && kTitle && kTitle !== kName) {
      var shared = 0, words = kTitle.split(" ");
      for (var w = 0; w < words.length && shared < 2; w++) {
        if (words[w].length >= 4 && kName.indexOf(words[w]) >= 0) shared++;
      }
      trusted = shared >= 2;
    }
    docs.push({
      drive_id: r.drive_id, name: name, folder: r.folder || "", dir: dir, size: r.size,
      title: trusted ? r.title : "", authors: trusted ? (r.authors || "") : "",
      journal: r.journal || "", publisher: r.publisher || "", place: r.place || "",
      keywords: r.keywords || "",
      shownYear: yearFromName(name, r.year),
      kName: kName,
      kAll: kName + " " + kTitle + " " +
            foldText([r.authors, r.journal, r.publisher, r.keywords].filter(Boolean).join(" "))
    });
  }
  stmt.free();
}

function fillFolderFilter() {
  folderEl = document.getElementById("folder");
  if (!folderEl) return;
  var counts = {};
  docs.forEach(function (d) { counts[d.folder] = (counts[d.folder] || 0) + 1; });
  Object.keys(counts).sort(function (a, b) { return a.localeCompare(b); }).forEach(function (f) {
    var opt = document.createElement("option");
    opt.value = f;
    opt.textContent = f + " (" + counts[f].toLocaleString() + ")";
    folderEl.appendChild(opt);
  });
  folderEl.addEventListener("change", runSearch);
  document.getElementById("filters").classList.remove("hidden");
}

// Every word of the query must occur. Ranking: all words in the filename
// first, then by how many of them start a word there, then by name.
function searchDocs(q, folder, nameOnly) {
  var tokens = foldText(q).split(" ").filter(Boolean);
  if (!tokens.length) return [];
  var hits = [];
  for (var i = 0; i < docs.length; i++) {
    var d = docs[i];
    if (folder && d.folder !== folder) continue;
    var hay = nameOnly ? d.kName : d.kAll;
    var ok = true, inName = 0, starts = 0;
    var padded = " " + d.kName;
    for (var t = 0; t < tokens.length; t++) {
      if (hay.indexOf(tokens[t]) < 0) { ok = false; break; }
      if (d.kName.indexOf(tokens[t]) >= 0) inName++;
      if (padded.indexOf(" " + tokens[t]) >= 0) starts++;
    }
    if (ok) hits.push({ d: d, s: (inName === tokens.length ? 1000 : 0) + inName * 10 + starts });
  }
  hits.sort(function (a, b) {
    return b.s - a.s || a.d.name.localeCompare(b.d.name);
  });
  return hits.map(function (h) { return h.d; });
}

// ---- Search ----

function runSearch() {
  if (mode === "body") {
    runBodySearch();
    return;
  }
  if (!db) return;
  var q = qEl.value.trim();

  if (!q) {
    showWelcome();
    return;
  }

  var folder = folderEl ? folderEl.value : "";
  var hits = searchDocs(q, folder, false);
  renderResults(hits.slice(0, RESULT_LIMIT), q, hits.length);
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

function renderResults(rows, q, total) {
  resultsEl.innerHTML = "";

  if (!rows.length) {
    setStatus(
      q ? "\u201C" + escapeHtml(q) + "\u201D\uC5D0 \uB300\uD55C \uAC80\uC0C9 \uACB0\uACFC\uAC00 \uC5C6\uC2B5\uB2C8\uB2E4."
        : "\uACB0\uACFC \uC5C6\uC74C.",
      false
    );
    return;
  }

  total = total || rows.length;
  setStatus(
    total > rows.length
      ? "검색 결과 " + total.toLocaleString() + "건 중 상위 " + rows.length + "건 표시 · 단어를 더하면 좁혀집니다"
      : "검색 결과 " + rows.length + "건",
    false
  );

  for (var ri = 0; ri < rows.length; ri++) {
    var r = rows[ri];
    var card = document.createElement("article");
    card.className = "card";

    var sizeMb = r.size ? (r.size / 1e6).toFixed(1) + " MB" : "";

    var viewUrl = r.drive_id ? driveViewUrl(r.drive_id) : null;
    var linkOpen;
    if (viewUrl) {
      linkOpen = '<a class="btn-primary" href="' + escapeHtml(viewUrl) + '" target="_blank" rel="noopener noreferrer">Drive\uC5D0\uC11C \uC5F4\uAE30 \u2197</a>';
    } else {
      linkOpen = '<span class="no-drive">Drive ID \uC5C6\uC74C</span>';
    }

    // Machine-extracted metadata, shown as a secondary line and labelled as such.
    var extra = "";
    if (r.title) {
      var parts = [r.title, r.authors, r.journal, r.publisher].filter(Boolean);
      extra = '<div class="card-extracted" title="PDF에서 자동 추출한 정보입니다. 정확하지 않을 수 있습니다.">' +
        '<span class="card-extracted-label">자동 추출</span> ' + parts.map(escapeHtml).join(" · ") + '</div>';
    }

    card.innerHTML =
      '<div class="card-header">' +
        '<h3 class="card-title">' + escapeHtml(r.name) + '</h3>' +
        (r.shownYear ? '<span class="card-year">' + r.shownYear + '</span>' : "") +
      '</div>' +
      extra +
      (r.dir ? '<div class="card-path">' + escapeHtml(r.dir.split("/").join(" › ")) + '</div>' : "") +
      '<div class="card-actions">' +
        '<div class="card-buttons">' + linkOpen + '</div>' +
        '<span class="card-size">' + sizeMb + '</span>' +
      '</div>';

    resultsEl.appendChild(card);
  }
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
      document.querySelectorAll(".mode-tab").forEach(function (b) {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      mode = btn.dataset.mode;
      qEl.placeholder = MODE_PLACEHOLDER[mode];
      renderAuthBar();
      if (qEl.value.trim()) {
        runSearch();
      } else {
        showWelcome();
      }
    });
  });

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
    acTimer = setTimeout(runAutocomplete, AC_DEBOUNCE);
    debounceTimer = setTimeout(runSearch, 300);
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
