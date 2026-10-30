#!/usr/bin/env python3
"""quality_audit.py — 전체 sidecar 품질 전수 채점 (Phase 1, 완전 read-only).

사용법:
  python indexer/quality_audit.py                     # 전수 채점
  python indexer/quality_audit.py --limit 500         # 시험
  python indexer/quality_audit.py --workers 4         # 병렬
  python indexer/quality_audit.py --make-validation-sample   # 검증 시트 생성

출력:
  data/quality/quality_audit.tsv        # 파일당 1행 (ocr_index.tsv와 분리!)
  data/quality/quality_summary.json     # 분포 요약
  data/quality/QUALITY_AUDIT_REPORT.md  # 사람용 보고서
  data/quality/validation_sample.tsv    # (--make-validation-sample 시)

sidecar는 절대 수정하지 않는다.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from quality_metrics import compute_metrics, classify, quality_score, split_sidecar  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEXT_ROOT = os.path.join(REPO, "data", "ocr_text")
OUT_DIR = os.path.join(REPO, "data", "quality")
SCORER_VERSION = "qa-v1"

KST = timezone(timedelta(hours=9))

TSV_COLS = [
    "drive_id", "relpath", "folder", "status", "engine", "pages", "chars", "cpp",
    "share_latin", "share_kana", "share_han", "share_hangul", "share_deva",
    "share_tibt", "dominant", "dominant_share", "noise_ratio", "alt_rate",
    "frag_ratio", "latin_dict_hit", "latin_vowel_ok", "cjk_space_ratio",
    "score", "category", "route", "scorer_version", "scored_at",
]

_WS_RE = re.compile(r"[\t\n\r]+")


def _clean_field(v) -> str:
    return _WS_RE.sub(" ", str(v))


def score_one(path: str) -> dict:
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except Exception as e:
        return {"drive_id": os.path.splitext(os.path.basename(path))[0],
                "category": "READ_ERROR", "route": "", "score": 0,
                "relpath": "", "folder": "", "status": "", "engine": "",
                "pages": 0, "error": str(e)}

    header, body = split_sidecar(raw)
    drive_id = header.get("drive_id") or os.path.splitext(os.path.basename(path))[0]
    relpath = header.get("relpath", "")
    pages = int(header.get("pages") or 0)

    m = compute_metrics(body, pages=pages)
    category, route = classify(m, relpath=relpath,
                               status=header.get("status", ""),
                               lang_detected=header.get("lang_detected", ""))
    score = quality_score(m)

    row = {
        "drive_id": drive_id,
        "relpath": relpath,
        "folder": header.get("folder", ""),
        "status": header.get("status", ""),
        "engine": header.get("engine", ""),
        "pages": pages,
        "score": score,
        "category": category,
        "route": route,
        "scorer_version": SCORER_VERSION,
        "scored_at": datetime.now(KST).isoformat(timespec="seconds"),
    }
    row.update(m)
    row.pop("n_latin_tokens", None)
    return row


def iter_sidecar_paths():
    for dp, _dn, fn in os.walk(TEXT_ROOT):
        for f in fn:
            if f.endswith(".txt"):
                yield os.path.join(dp, f)


def write_report(rows, out_md):
    cats = Counter(r["category"] for r in rows)
    routes = Counter(r["route"] for r in rows if r["route"])
    folder_cat = defaultdict(Counter)
    for r in rows:
        top = r["folder"] or (r["relpath"].split("/")[0] if r["relpath"] else "?")
        folder_cat[top][r["category"]] += 1

    scores = sorted(r["score"] for r in rows)
    n = len(scores)
    med = scores[n // 2] if n else 0

    lines = [
        "# OCR 품질 전수 채점 보고서",
        "",
        f"- 생성: {datetime.now(KST).isoformat(timespec='seconds')} (scorer {SCORER_VERSION})",
        f"- 채점 파일: {n:,}건, 점수 중앙값 {med}",
        "",
        "## 카테고리 분포",
        "",
        "| 카테고리 | 건수 | 비율 |",
        "|---|---|---|",
    ]
    for c, cnt in cats.most_common():
        lines.append(f"| {c} | {cnt:,} | {100*cnt/n:.1f}% |")
    lines += ["", "## 재OCR 라우트", "", "| 라우트 | 건수 |", "|---|---|"]
    for rt, cnt in routes.most_common():
        lines.append(f"| {rt} | {cnt:,} |")
    lines += ["", "## 폴더별 분포", "",
              "| 폴더 | OK | FIXABLE | REOCR | REVIEW | 계 |", "|---|---|---|---|---|---|"]
    for top, c in sorted(folder_cat.items(), key=lambda x: -sum(x[1].values())):
        tot = sum(c.values())
        lines.append(f"| {top[:50]} | {c.get('OK',0):,} | {c.get('FIXABLE_POSTPROC',0):,} "
                     f"| {c.get('REOCR_NEEDED',0):,} | {c.get('REVIEW',0):,} | {tot:,} |")

    # 최악 사례 20건
    worst = sorted(rows, key=lambda r: r["score"])[:20]
    lines += ["", "## 최저 점수 20건", ""]
    for r in worst:
        lines.append(f"- [{r['score']:3d}] {r['category']:16s} {r['relpath'][:90]}")

    with open(out_md, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def make_validation_sample(rows, out_tsv, per_cat=50):
    random.seed(7)
    by_cat = defaultdict(list)
    for r in rows:
        by_cat[r["category"]].append(r)
    sample_rows = []
    for cat, lst in by_cat.items():
        for r in random.sample(lst, min(per_cat, len(lst))):
            bb = r["drive_id"][:2]
            path = os.path.join(TEXT_ROOT, bb, r["drive_id"] + ".txt")
            excerpt = ""
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    _h, body = split_sidecar(fh.read())
                mid = max(0, len(body) // 3)
                excerpt = _clean_field(body[mid:mid + 400])
            except Exception:
                pass
            sample_rows.append({
                "category": cat, "score": r["score"], "route": r["route"],
                "drive_id": r["drive_id"], "relpath": r["relpath"],
                "excerpt": excerpt, "human_verdict": "",
            })
    cols = ["category", "score", "route", "drive_id", "relpath", "excerpt", "human_verdict"]
    with open(out_tsv, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, delimiter="\t",
                           extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for r in sample_rows:
            w.writerow({k: _clean_field(r.get(k, "")) for k in cols})
    return len(sample_rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--make-validation-sample", action="store_true")
    args = ap.parse_args()

    os.makedirs(OUT_DIR, exist_ok=True)
    t0 = time.time()

    paths = list(iter_sidecar_paths())
    if args.limit:
        paths = paths[:args.limit]
    print(f"채점 대상: {len(paths):,}개 sidecar")

    rows = []
    done = 0
    if args.workers > 1:
        with ProcessPoolExecutor(max_workers=args.workers) as ex:
            futs = {ex.submit(score_one, p): p for p in paths}
            for fut in as_completed(futs):
                rows.append(fut.result())
                done += 1
                if done % 2000 == 0:
                    print(f"  {done:,}/{len(paths):,} ({time.time()-t0:.0f}s)")
    else:
        for p in paths:
            rows.append(score_one(p))
            done += 1
            if done % 2000 == 0:
                print(f"  {done:,}/{len(paths):,} ({time.time()-t0:.0f}s)")

    out_tsv = os.path.join(OUT_DIR, "quality_audit.tsv")
    with open(out_tsv, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=TSV_COLS, delimiter="\t",
                           extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for r in sorted(rows, key=lambda r: r.get("relpath", "")):
            w.writerow({k: _clean_field(r.get(k, "")) for k in TSV_COLS})

    cats = Counter(r["category"] for r in rows)
    summary = {
        "scored": len(rows),
        "duration_sec": round(time.time() - t0, 1),
        "categories": dict(cats),
        "routes": dict(Counter(r["route"] for r in rows if r["route"])),
        "scorer_version": SCORER_VERSION,
        "at": datetime.now(KST).isoformat(timespec="seconds"),
    }
    with open(os.path.join(OUT_DIR, "quality_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, ensure_ascii=False, indent=2)

    write_report(rows, os.path.join(OUT_DIR, "QUALITY_AUDIT_REPORT.md"))

    if args.make_validation_sample:
        n = make_validation_sample(rows, os.path.join(OUT_DIR, "validation_sample.tsv"))
        print(f"검증 샘플 {n}건 생성")

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
