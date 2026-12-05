#!/usr/bin/env python3
"""findability_audit.py — 메타데이터 검색으로 찾기 어려운 자료를 센다 (읽기 전용).

문서마다 검색 키에 "정보가 있는 단어"가 몇 개인지, 그 단어 3개 이하로 결과를
한 화면(50건) 안으로 좁힐 수 있는지 계산한다. 두 가지 키를 비교한다:

  이름만      파일명만 검색하던 때 (1단계)
  전체        파일명 + 폴더 경로 + 대체 표기(느슨한 로마자, 한자 독음)

  python tools/findability_audit.py              # 요약
  python tools/findability_audit.py --report     # data/findability_report.tsv 도 기록
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "indexer"))

import search_keys as sk  # noqa: E402

PAGE = 50
MAX_WORDS = 3


def isolatable(tokens: list[str], postings: dict[str, set[int]]) -> bool:
    """Can ≤ MAX_WORDS of this document's words narrow the results to one page?"""
    rare = sorted(set(tokens), key=lambda t: len(postings[t]))[:MAX_WORDS]
    if not rare:
        return False
    hits = set(postings[rare[0]])
    for t in rare[1:]:
        if len(hits) <= PAGE:
            break
        hits &= postings[t]
    return len(hits) <= PAGE


def audit(docs: list[dict], key_fn) -> tuple[Counter, list[tuple[dict, str]]]:
    keys = [sk.info_tokens(key_fn(d)) for d in docs]
    postings: dict[str, set[int]] = defaultdict(set)
    for i, toks in enumerate(keys):
        for t in toks:
            postings[t].add(i)
    stats: Counter = Counter()
    hard: list[tuple[dict, str]] = []
    for d, toks in zip(docs, keys):
        n = len(set(toks))
        if n == 0:
            stats["정보 단어 0개"] += 1
            hard.append((d, "정보 단어 없음"))
        elif n == 1:
            stats["정보 단어 1개"] += 1
        if n and not isolatable(toks, postings):
            stats[f"단어 {MAX_WORDS}개로 {PAGE}건 안에 못 좁힘"] += 1
            hard.append((d, "좁혀지지 않음"))
    return stats, hard


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=str(REPO / "data" / "catalog.sqlite"))
    ap.add_argument("--report", action="store_true",
                    help="찾기 어려운 문서 목록을 data/findability_report.tsv 에 기록")
    args = ap.parse_args(argv)

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    cols = {r[1] for r in conn.execute("PRAGMA table_info(documents)")}
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM documents WHERE is_deleted = 0")]
    # 같은 이름+크기는 한 건으로 본다 (화면에서도 묶여 나온다).
    seen: set[tuple[str, int]] = set()
    docs: list[dict] = []
    for r in rows:
        k = (unicodedata.normalize("NFC", r["filename"] or ""), r["size"] or 0)
        if not (r.get("kind") or "").endswith("-folder") and k in seen:
            continue
        seen.add(k)
        docs.append(r)

    def name_key(d: dict) -> str:
        return sk.fold_text(sk.strip_ext(d["filename"] or ""))

    def full_key(d: dict) -> str:
        name = sk.strip_ext(d["filename"] or "")
        rel, folder = d["relpath"] or "", d["folder"] or ""
        path = d.get("search_path") if "search_path" in cols and d.get("search_path") is not None \
            else sk.path_key(rel, folder)
        extra = d.get("search_extra") if "search_extra" in cols and d.get("search_extra") is not None \
            else sk.extra_key(name, rel, folder)
        return " ".join([sk.fold_text(name), path, extra])

    print(f"활성 문서 {len(rows):,}건 · 중복을 묶으면 {len(docs):,}건")
    kinds = Counter(r.get("kind") or "pdf" for r in rows)
    print("종류: " + ", ".join(f"{k} {n:,}" for k, n in kinds.most_common()))
    hard_full: list[tuple[dict, str]] = []
    for label, fn in (("이름만", name_key), ("전체", full_key)):
        stats, hard = audit(docs, fn)
        print(f"\n[{label}]")
        for k in ("정보 단어 0개", "정보 단어 1개",
                  f"단어 {MAX_WORDS}개로 {PAGE}건 안에 못 좁힘"):
            print(f"  {k:<28} {stats[k]:>7,}")
        if label == "전체":
            hard_full = hard

    if args.report:
        out = REPO / "data" / "findability_report.tsv"
        with out.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f, delimiter="\t")
            w.writerow(["reason", "drive_id", "relpath"])
            for d, why in hard_full:
                w.writerow([why, d["drive_id"] or "", d["relpath"]])
        print(f"\n찾기 어려운 문서 {len(hard_full):,}건 → {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
