#!/usr/bin/env node
// perf_check.mjs — 브라우저가 하는 일을 node 에서 그대로 돌려 시간을 잰다.
//
//   node tools/perf_check.mjs [data/catalog.sqlite]
//
// web/app.js 의 색인 생성(buildDocIndex)과 검색(searchDocs)을 꺼내 실제 카탈로그로
// 실행하고, 아래 예산을 넘으면 실패(exit 1)한다. 검색 기능을 더할 때마다 돌린다.
// 예산은 개발용 컴퓨터 기준이다. 휴대폰은 4~6배 느리다고 보고 잡았다.
import { readFileSync, statSync } from "node:fs";
import { gzipSync } from "node:zlib";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import path from "node:path";

const BUDGET = { gzipMB: 5.8, buildMs: 1000, queryMs: 50, heapMB: 40 };
const QUERIES = ["a", "siva", "용수", "nagarjuna 1990", "중관 불교 연구", "madhyamaka yogacara pramana",
  '"middle way" -tantra', "中論", "짠드라끼르띠", "xyzqwv"];

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const dbPath = path.resolve(process.argv[2] || path.join(root, "data/catalog.sqlite"));
const js = readFileSync(path.join(root, "web/app.js"), "utf8");

function block(re) {
  const m = js.match(re);
  if (!m) throw new Error("app.js 에서 찾지 못함: " + re);
  return m[0];
}
const consts = ["PAGE_SIZE", "LOOSE_RULES", "YEAR_RE", "KIND_LABELS", "DOC_EXT_RE", "ALIAS_MAX_WORDS",
  "FIELD_NAMES", "QUERY_RE"].map((n) => block(new RegExp(`^const ${n} = [\\s\\S]*?;\\n`, "m")));
const fns = ["foldText", "looseLatin", "readHanja", "yearFromName", "buildDocIndex", "aliasTriggerOnly",
  "loadAliases", "aliasLookup", "termForms", "parseQuery", "hasAny", "inDoc", "searchDocs"]
  .map((n) => block(new RegExp(`^function ${n}\\([\\s\\S]*?^}\\n`, "m")));

const require = createRequire(import.meta.url);
const initSqlJs = require(path.join(root, "web/lib/sql-wasm.js"));
const SQL = await initSqlJs({ locateFile: (f) => path.join(root, "web/lib", f) });
const file = readFileSync(dbPath);

const run = new Function("SQL", "file", "QUERIES", `
  let docs = [], hanjaReading = {}, aliasGroups = {}, aliasKeys = {}, lastAliased = [], lastTopic = new Map(), lastNamed = null;
  let db = new SQL.Database(file);
  ${consts.join("\n")}
  ${fns.join("\n")}
  const t0 = performance.now();
  buildDocIndex();
  const buildMs = performance.now() - t0;
  db.close(); db = null;
  const queries = QUERIES.map((q) => {
    let best = Infinity, n = 0;
    for (let i = 0; i < 5; i++) {
      const t = performance.now();
      n = searchDocs(q, "", "", false).length;
      best = Math.min(best, performance.now() - t);
    }
    // 화면은 본문 언급 자료가 처음 나오는 곳에 구분선을 한 번 긋는다: 그 뒤에 이름으로 찾은 자료가 오면 안 된다.
    const hits = searchDocs(q, "", "", false);
    let topic = false, mixed = false;
    for (const d of hits) { if (lastTopic.has(d)) topic = true; else if (topic) mixed = true; }
    return { q, n, ms: best, byTopic: lastTopic.size, mixed };
  });
  return { buildMs, queries, docs: docs.length, keep: docs };
`);

if (global.gc) global.gc();
const before = process.memoryUsage().heapUsed;
const out = run(SQL, file, QUERIES);
if (global.gc) global.gc();
const heapMB = (process.memoryUsage().heapUsed - before) / 1e6;
const rawMB = statSync(dbPath).size / 1e6;
const gzipMB = gzipSync(file).length / 1e6;
const worst = out.queries.reduce((a, b) => (b.ms > a.ms ? b : a));

console.log(`카탈로그  ${rawMB.toFixed(1)} MB (gzip ${gzipMB.toFixed(2)} MB), 문서 ${out.docs.toLocaleString()}건`);
console.log(`색인 생성 ${out.buildMs.toFixed(0)} ms`);
console.log(`색인 메모리 ${global.gc ? heapMB.toFixed(0) + " MB" : "(node --expose-gc 로 실행하면 측정)"}`);
for (const r of out.queries) console.log(`  ${r.ms.toFixed(1).padStart(6)} ms  ${String(r.n).padStart(6)}건 (본문 언급 ${String(r.byTopic).padStart(5)})  ${r.q}`);

const over = [];
if (gzipMB > BUDGET.gzipMB) over.push(`내려받기 ${gzipMB.toFixed(2)} MB > ${BUDGET.gzipMB}`);
if (out.buildMs > BUDGET.buildMs) over.push(`색인 생성 ${out.buildMs.toFixed(0)} ms > ${BUDGET.buildMs}`);
if (worst.ms > BUDGET.queryMs) over.push(`검색 "${worst.q}" ${worst.ms.toFixed(0)} ms > ${BUDGET.queryMs}`);
if (global.gc && heapMB > BUDGET.heapMB) over.push(`색인 메모리 ${heapMB.toFixed(0)} MB > ${BUDGET.heapMB}`);
for (const r of out.queries) if (r.mixed) over.push(`검색 "${r.q}": 본문 언급 자료 뒤에 이름으로 찾은 자료가 있다`);
if (over.length) { console.error("예산 초과: " + over.join("; ")); process.exit(1); }
console.log("예산 안, 정렬 순서 맞음");
