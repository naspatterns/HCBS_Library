// HCBS Library — static search UI backed by sql.js
//
// Two search modes:
//   meta: searches title/authors/filename/journal/publisher/keywords
//   body: searches OCR full-text (body_lower), shows snippets

;(function () {
"use strict";

const DB_URL = "../data/catalog.sqlite";
const DB_VERSION = "20260411"; // bump on each catalog rebuild for cache busting

// ---- Theme toggle (light / dark / auto) ----
// JS controls data-theme attribute on <html>. CSS only defines :root (light) + [data-theme="dark"].

var THEME_KEY = "hcbs-theme";
var THEME_LABELS = { light: "\u2600\uFE0F \uB77C\uC774\uD2B8", dark: "\uD83C\uDF19 \uB2E4\uD06C", auto: "\uD83D\uDCBB \uC2DC\uC2A4\uD15C" };
var darkMQ = window.matchMedia("(prefers-color-scheme: dark)");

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

let db = null;
let mode = "meta";
let totalDocs = 0;
let bodyDocs = 0;
const BODY_SEARCH_ENABLED = false; // 본문 검색 비활성화 (서버 구축 전까지)
let debounceTimer = null;
let acTimer = null;   // autocomplete debounce
let acIndex = -1;     // currently highlighted autocomplete item

const MODE_PLACEHOLDER = {
  meta: "제목, 저자, 학술지, 키워드로 검색…",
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

// ---- Drive URL helpers with ID validation ----

const DRIVE_ID_RE = /^[a-zA-Z0-9_-]{10,}$/;

function driveViewUrl(id) {
  if (!DRIVE_ID_RE.test(id)) return null;
  return "https://drive.google.com/file/d/" + id + "/view";
}
function driveDownloadUrl(id) {
  if (!DRIVE_ID_RE.test(id)) return null;
  return "https://drive.google.com/uc?export=download&id=" + id;
}

function escapeLike(s) {
  return s.replace(/[\\%_]/g, function (c) { return "\\" + c; });
}

// ---- Snippet ----

function buildSnippet(body, term, ctx) {
  ctx = ctx || 120;
  if (!body || !term) return "";
  var lower = body.toLowerCase();
  var i = lower.indexOf(term.toLowerCase());
  if (i < 0) return "";
  var start = Math.max(0, i - ctx);
  var end = Math.min(body.length, i + term.length + ctx);
  var snip = (start > 0 ? "\u2026" : "") + body.slice(start, end) +
             (end < body.length ? "\u2026" : "");
  // Collapse OCR line breaks
  snip = snip.replace(/\n+/g, " ").replace(/\s{2,}/g, " ");
  var re = new RegExp(term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "gi");
  return escapeHtml(snip).replace(re, function (m) { return "<mark>" + m + "</mark>"; });
}

// ---- Folder badge CSS class mapping ----

var FOLDER_CLASSES = {
  "\u4E5D\u5927 \u015Aiva ONLINE": "folder-kyudai",
  "_Library/_\u6771\u4EAC\u5927\u5B66DB": "folder-todai",
  "_Library/[DB] \uC778\uB3C4\uACE0\uC804\uCCA0\uD559\uC5F0\uAD6C\uD68C": "folder-indian",
};

function folderClass(folder) {
  return FOLDER_CLASSES[folder] || "";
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

  // Populate folder dropdown
  var folders = db.exec(
    "SELECT DISTINCT folder FROM documents WHERE is_deleted=0 ORDER BY folder"
  );
  var sel = $("#folder");
  if (folders.length) {
    for (var fi = 0; fi < folders[0].values.length; fi++) {
      var opt = document.createElement("option");
      opt.value = folders[0].values[fi][0];
      opt.textContent = folders[0].values[fi][0];
      sel.appendChild(opt);
    }
  }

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
      "\uCD1D " + totalDocs.toLocaleString() + "\uAC74\uC758 \uC790\uB8CC \u00B7 OCR \uC644\uB8CC " + bodyDocs.toLocaleString() + "\uAC74 \u00B7 \uAC80\uC0C9\uC5B4\uB97C \uC785\uB825\uD558\uC138\uC694",
      false
    );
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

var AC_FIELDS = [
  { column: "title",    label: "제목",   display: function (r) { return r.title; } },
  { column: "authors",  label: "저자",   display: function (r) { return r.authors; } },
  { column: "journal",  label: "학술지", display: function (r) { return r.journal; } },
  { column: "keywords", label: "키워드", display: function (r) { return r.keywords; } }
];

var AC_LIMIT = 8;
var AC_MIN_CHARS = 2;
var AC_DEBOUNCE = 150;

function runAutocomplete() {
  var qEl = $("#q");
  var listEl = $("#ac-list");
  var q = qEl.value.trim();

  if (!db || q.length < AC_MIN_CHARS) {
    closeAc();
    return;
  }

  var like = "%" + escapeLike(q.toLowerCase()) + "%";
  var prefix = escapeLike(q.toLowerCase()) + "%";
  var results = [];

  for (var fi = 0; fi < AC_FIELDS.length; fi++) {
    var f = AC_FIELDS[fi];
    var col = f.column;
    try {
      var sql =
        "SELECT DISTINCT " + col + " AS val, title, year" +
        " FROM documents" +
        " WHERE is_deleted = 0" +
        "   AND " + col + " IS NOT NULL AND " + col + " != ''" +
        "   AND lower(" + col + ") LIKE :q ESCAPE '\\'" +
        " ORDER BY" +
        "   CASE WHEN lower(" + col + ") LIKE :prefix ESCAPE '\\' THEN 0 ELSE 1 END," +
        "   year DESC NULLS LAST," +
        "   " + col + " COLLATE NOCASE" +
        " LIMIT :lim";
      var stmt = db.prepare(sql);
      stmt.bind({ ":q": like, ":prefix": prefix, ":lim": AC_LIMIT });
      while (stmt.step()) {
        var row = stmt.getAsObject();
        results.push({
          text: row.val,
          year: row.year,
          field: f.label,
          column: col
        });
      }
      stmt.free();
    } catch (e) {
      // skip field on error (e.g. column doesn't exist yet)
    }
    if (results.length >= AC_LIMIT) break;
  }

  // Deduplicate by text and limit
  var seen = {};
  var unique = [];
  for (var ri = 0; ri < results.length && unique.length < AC_LIMIT; ri++) {
    var key = results[ri].text.toLowerCase();
    if (!seen[key]) {
      seen[key] = true;
      unique.push(results[ri]);
    }
  }

  if (!unique.length) {
    closeAc();
    return;
  }

  renderAcList(unique, q);
}

function renderAcList(items, q) {
  var listEl = $("#ac-list");
  var qEl = $("#q");
  listEl.innerHTML = "";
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
    listEl.appendChild(li);
  }

  listEl.hidden = false;
  qEl.setAttribute("aria-expanded", "true");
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
  var qEl = $("#q");
  qEl.value = li.dataset.text;
  closeAc();
  clearTimeout(debounceTimer);
  runSearch();
}

function closeAc() {
  var listEl = $("#ac-list");
  var qEl = $("#q");
  listEl.hidden = true;
  listEl.innerHTML = "";
  acIndex = -1;
  qEl.setAttribute("aria-expanded", "false");
  qEl.removeAttribute("aria-activedescendant");
}

function navigateAc(delta) {
  var items = $("#ac-list").querySelectorAll(".ac-item");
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
  $("#q").setAttribute("aria-activedescendant", items[acIndex].id);
}

// ---- Search ----

function runSearch() {
  if (!db) return;
  if (mode === "body" && !BODY_SEARCH_ENABLED) {
    showBodyDisabledNotice();
    return;
  }
  var q = $("#q").value.trim();
  var folder = $("#folder").value;

  if (!q && !folder) {
    showWelcome();
    return;
  }

  var where = ["is_deleted = 0"];
  var params = {};

  if (q) {
    var like = "%" + escapeLike(q.toLowerCase()) + "%";
    if (mode === "body") {
      where.push("body_lower LIKE :q ESCAPE '\\'");
    } else {
      where.push(
        "(lower(title) LIKE :q ESCAPE '\\' OR" +
        " lower(authors) LIKE :q ESCAPE '\\' OR" +
        " lower(filename) LIKE :q ESCAPE '\\' OR" +
        " lower(coalesce(journal,'')) LIKE :q ESCAPE '\\' OR" +
        " lower(coalesce(publisher,'')) LIKE :q ESCAPE '\\' OR" +
        " lower(coalesce(keywords,'')) LIKE :q ESCAPE '\\')"
      );
    }
    params[":q"] = like;
  }
  if (folder) {
    where.push("folder = :folder");
    params[":folder"] = folder;
  }

  var sql = "SELECT id, drive_id, title, authors, year, folder," +
    " relpath, size, body," +
    " publisher, place, journal, keywords" +
    " FROM documents" +
    " WHERE " + where.join(" AND ") +
    " ORDER BY year DESC NULLS LAST, title COLLATE NOCASE" +
    " LIMIT 200";

  var rows;
  try {
    var stmt = db.prepare(sql);
    stmt.bind(params);
    rows = [];
    while (stmt.step()) rows.push(stmt.getAsObject());
    stmt.free();
  } catch (e) {
    console.error("Search error:", e);
    setStatus("\uAC80\uC0C9 \uC624\uB958\uAC00 \uBC1C\uC0DD\uD588\uC2B5\uB2C8\uB2E4. \uB2E4\uC2DC \uC2DC\uB3C4\uD574\uC8FC\uC138\uC694.", false);
    return;
  }

  renderResults(rows, q);
}

// ---- Render ----

function renderResults(rows, q) {
  resultsEl.innerHTML = "";

  if (!rows.length) {
    if (mode === "body") {
      showBodyEmptyState(q);
    } else {
      setStatus(
        q ? "\u201C" + escapeHtml(q) + "\u201D\uC5D0 \uB300\uD55C \uAC80\uC0C9 \uACB0\uACFC\uAC00 \uC5C6\uC2B5\uB2C8\uB2E4."
          : "\uACB0\uACFC \uC5C6\uC74C.",
        false
      );
    }
    return;
  }

  var countText = rows.length >= 200
    ? "200\uAC74+ (\uC0C1\uC704 200\uAC74 \uD45C\uC2DC)"
    : "\uAC80\uC0C9 \uACB0\uACFC " + rows.length + "\uAC74";
  setStatus(countText, false);

  for (var ri = 0; ri < rows.length; ri++) {
    var r = rows[ri];
    var card = document.createElement("article");
    card.className = "card";

    var title = r.title || r.relpath.split("/").pop();
    var sizeMb = r.size ? (r.size / 1e6).toFixed(1) + " MB" : "";

    // Drive links with validation
    var viewUrl = r.drive_id ? driveViewUrl(r.drive_id) : null;
    var dlUrl = r.drive_id ? driveDownloadUrl(r.drive_id) : null;
    var linkOpen;
    if (viewUrl && dlUrl) {
      linkOpen = '<a class="btn-primary" href="' + escapeHtml(viewUrl) + '" target="_blank" rel="noopener noreferrer">Drive\uC5D0\uC11C \uC5F4\uAE30 \u2197</a>' +
                 ' <a class="btn-secondary" href="' + escapeHtml(dlUrl) + '">\uB2E4\uC6B4\uB85C\uB4DC</a>';
    } else {
      linkOpen = '<span class="no-drive">Drive ID \uC5C6\uC74C</span>';
    }

    // Snippet (body mode only)
    var snippetHtml = (q && mode === "body") ? buildSnippet(r.body, q) : "";

    // Journal / publisher line
    var journalParts = [r.journal, r.publisher, r.place].filter(Boolean);
    var journalLine = journalParts.map(escapeHtml).join(" \u00B7 ");

    // Keywords as pills
    var kwHtml = "";
    if (r.keywords) {
      kwHtml = r.keywords.split(";").map(function (k) { return k.trim(); }).filter(Boolean)
          .map(function (k) { return '<span class="kw-pill">' + escapeHtml(k) + '</span>'; }).join("");
    }

    card.innerHTML =
      '<div class="card-header">' +
        '<h3 class="card-title">' + escapeHtml(title) + '</h3>' +
        (r.year ? '<span class="card-year">' + r.year + '</span>' : "") +
      '</div>' +
      (r.authors ? '<div class="card-authors">' + escapeHtml(r.authors) + '</div>' : "") +
      (journalLine ? '<div class="card-meta"><span class="card-journal">' + journalLine + '</span></div>' : "") +
      (kwHtml ? '<div class="card-keywords">' + kwHtml + '</div>' : "") +
      (snippetHtml ? '<div class="card-snippet">' + snippetHtml + '</div>' : "") +
      '<div class="card-actions">' +
        '<div class="card-buttons">' + linkOpen + '</div>' +
        '<span class="card-size">' + sizeMb + '</span>' +
      '</div>';

    resultsEl.appendChild(card);
  }
}

// ---- Init ----

async function init() {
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
      document.querySelectorAll(".mode-tab").forEach(function (b) {
        b.classList.remove("active");
        b.setAttribute("aria-selected", "false");
      });
      btn.classList.add("active");
      btn.setAttribute("aria-selected", "true");
      mode = btn.dataset.mode;
      $("#q").placeholder = MODE_PLACEHOLDER[mode];
      var q = $("#q").value.trim();
      if (q) {
        runSearch();
      } else {
        showWelcome();
      }
    });
  });

  // Search button
  $("#go").addEventListener("click", runSearch);

  // Keyboard navigation for autocomplete + search
  $("#q").addEventListener("keydown", function (e) {
    var listEl = $("#ac-list");
    var isOpen = !listEl.hidden;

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
        var items = listEl.querySelectorAll(".ac-item");
        if (items[acIndex]) selectAcItem(items[acIndex]);
      } else {
        closeAc();
        runSearch();
      }
    }
  });

  // Debounced auto-search + autocomplete on typing
  $("#q").addEventListener("input", function () {
    clearTimeout(debounceTimer);
    clearTimeout(acTimer);
    debounceTimer = setTimeout(runSearch, 300);
    acTimer = setTimeout(runAutocomplete, AC_DEBOUNCE);
  });

  // Close autocomplete on outside click
  document.addEventListener("click", function (e) {
    if (!e.target.closest(".ac-wrapper")) closeAc();
  });

  // Folder filter
  $("#folder").addEventListener("change", runSearch);
}

// DOMContentLoaded may have already fired (e.g. scripts loaded with SRI after DOM ready)
if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}

})();
