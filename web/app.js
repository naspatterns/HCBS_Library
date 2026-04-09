// HCBS Library — static search UI backed by sql.js
//
// Loads ../data/catalog.sqlite into the browser. Search uses LIKE on
// title/authors/filename/body_lower (Unicode-safe, no FTS5 needed since
// sql.js doesn't ship with FTS5 enabled). For libraries up to ~10k docs
// this is fast enough in-browser.

const DB_URL = "../data/catalog.sqlite";

const $ = (sel) => document.querySelector(sel);
const statusEl = $("#status");
const resultsEl = $("#results");

let db = null;
let mode = "meta"; // "meta" | "body"

const MODE_HINT = {
  meta: "제목, 저자, 파일명에서 검색합니다.",
  body: "OCR된 본문 텍스트에서 검색합니다 (스니펫 표시).",
};
const MODE_PLACEHOLDER = {
  meta: "제목 · 저자 · 파일명…",
  body: "본문 키워드…",
};

function setStatus(msg) { statusEl.textContent = msg; }

function escapeHtml(s) {
  return (s || "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;",
    '"': "&quot;", "'": "&#39;",
  }[c]));
}

function driveViewUrl(driveId) {
  return `https://drive.google.com/file/d/${driveId}/view`;
}
function driveDownloadUrl(driveId) {
  return `https://drive.google.com/uc?export=download&id=${driveId}`;
}

function escapeLike(s) {
  return s.replace(/[\\%_]/g, (c) => "\\" + c);
}

function buildSnippet(body, term, ctx = 80) {
  if (!body || !term) return "";
  const lower = body.toLowerCase();
  const i = lower.indexOf(term.toLowerCase());
  if (i < 0) return "";
  const start = Math.max(0, i - ctx);
  const end = Math.min(body.length, i + term.length + ctx);
  let snip = (start > 0 ? "…" : "") + body.slice(start, end) +
             (end < body.length ? "…" : "");
  // Highlight all occurrences of term in the snippet
  const re = new RegExp(term.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "gi");
  return escapeHtml(snip).replace(re, (m) => `<mark>${m}</mark>`);
}

async function loadDb() {
  setStatus("DB 로딩 중…");
  const SQL = await initSqlJs({
    locateFile: (f) => `lib/${f}`,
  });
  const resp = await fetch(DB_URL);
  if (!resp.ok) {
    setStatus(`DB 로드 실패: ${resp.status}`);
    return;
  }
  const buf = await resp.arrayBuffer();
  db = new SQL.Database(new Uint8Array(buf));

  const total = db.exec(
    "SELECT count(*) FROM documents WHERE is_deleted=0"
  )[0].values[0][0];
  setStatus(`${total}건의 자료가 인덱싱되어 있습니다.`);

  const folders = db.exec(
    "SELECT DISTINCT folder FROM documents WHERE is_deleted=0 ORDER BY folder"
  );
  const sel = $("#folder");
  if (folders.length) {
    for (const row of folders[0].values) {
      const opt = document.createElement("option");
      opt.value = row[0];
      opt.textContent = row[0];
      sel.appendChild(opt);
    }
  }
}

function runSearch() {
  if (!db) return;
  const q = $("#q").value.trim();
  const folder = $("#folder").value;
  const yFrom = parseInt($("#year-from").value, 10);
  const yTo = parseInt($("#year-to").value, 10);

  const where = ["is_deleted = 0"];
  const params = {};

  if (q) {
    const like = "%" + escapeLike(q.toLowerCase()) + "%";
    if (mode === "body") {
      where.push("body_lower LIKE :q ESCAPE '\\'");
    } else {
      where.push(`(
        lower(title)     LIKE :q ESCAPE '\\' OR
        lower(authors)   LIKE :q ESCAPE '\\' OR
        lower(filename)  LIKE :q ESCAPE '\\' OR
        lower(coalesce(journal,''))   LIKE :q ESCAPE '\\' OR
        lower(coalesce(publisher,'')) LIKE :q ESCAPE '\\' OR
        lower(coalesce(keywords,''))  LIKE :q ESCAPE '\\'
      )`);
    }
    params[":q"] = like;
  }
  if (folder) {
    where.push("folder = :folder");
    params[":folder"] = folder;
  }
  if (!isNaN(yFrom)) {
    where.push("year >= :yf");
    params[":yf"] = yFrom;
  }
  if (!isNaN(yTo)) {
    where.push("year <= :yt");
    params[":yt"] = yTo;
  }

  const sql = `
    SELECT id, drive_id, title, authors, year, folder,
           relpath, size, body,
           publisher, place, journal, keywords
    FROM documents
    WHERE ${where.join(" AND ")}
    ORDER BY year DESC NULLS LAST, title COLLATE NOCASE
    LIMIT 200
  `;

  let rows;
  try {
    const stmt = db.prepare(sql);
    stmt.bind(params);
    rows = [];
    while (stmt.step()) rows.push(stmt.getAsObject());
    stmt.free();
  } catch (e) {
    setStatus("검색 오류: " + e.message);
    return;
  }

  renderResults(rows, q);
}

function renderResults(rows, q) {
  resultsEl.innerHTML = "";
  if (!rows.length) {
    setStatus(q ? `"${q}"에 대한 결과가 없습니다.` : "결과 없음.");
    return;
  }
  setStatus(`${rows.length}건 (최대 200건 표시)`);

  for (const r of rows) {
    const card = document.createElement("article");
    card.className = "card";

    const title = r.title || r.relpath.split("/").pop();
    const sizeMb = r.size ? (r.size / 1e6).toFixed(1) + " MB" : "";
    const linkOpen = r.drive_id
      ? `<a class="primary" href="${driveViewUrl(r.drive_id)}" target="_blank" rel="noopener">Drive에서 열기</a>
         <a href="${driveDownloadUrl(r.drive_id)}">다운로드</a>`
      : `<span style="font-size:.8rem;color:#999;">Drive ID 없음 · ${escapeHtml(r.relpath)}</span>`;

    const snippetHtml = (q && mode === "body") ? buildSnippet(r.body, q) : "";

    const journalLine = [r.journal, r.publisher, r.place]
      .filter(Boolean).map(escapeHtml).join(" · ");
    const kwLine = r.keywords ? escapeHtml(r.keywords) : "";

    card.innerHTML = `
      <h3 class="title">${escapeHtml(title)}</h3>
      <div class="meta">
        <span class="folder">${escapeHtml(r.folder)}</span>
        ${r.authors ? escapeHtml(r.authors) + " · " : ""}
        ${r.year ? r.year + " · " : ""}
        ${sizeMb}
      </div>
      ${journalLine ? `<div class="meta-extra">${journalLine}</div>` : ""}
      ${kwLine ? `<div class="keywords">${kwLine}</div>` : ""}
      ${snippetHtml ? `<div class="snippet">${snippetHtml}</div>` : ""}
      <div class="actions">${linkOpen}</div>
    `;
    resultsEl.appendChild(card);
  }
}

document.addEventListener("DOMContentLoaded", async () => {
  try {
    await loadDb();
  } catch (e) {
    setStatus("DB 초기화 실패: " + e.message);
    return;
  }
  document.querySelectorAll(".mode-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".mode-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      mode = btn.dataset.mode;
      $("#q").placeholder = MODE_PLACEHOLDER[mode];
      $("#mode-hint").textContent = MODE_HINT[mode];
      runSearch();
    });
  });
  $("#go").addEventListener("click", runSearch);
  $("#q").addEventListener("keydown", (e) => {
    if (e.key === "Enter") runSearch();
  });
  $("#folder").addEventListener("change", runSearch);
  $("#year-from").addEventListener("change", runSearch);
  $("#year-to").addEventListener("change", runSearch);
  runSearch();
});
