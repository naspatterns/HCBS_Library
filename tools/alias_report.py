#!/usr/bin/env python3
"""alias_report.py — 별칭 사전(data/authority/aliases.tsv) 검토표 (읽기 전용).

줄마다 각 표기가 카탈로그에서 몇 건에 걸리는지, 줄 전체로는 몇 건이 되는지 센다.
사이트의 별칭 검색과 같은 방식(부분 일치, 표기 접기)으로 센다.

  python tools/alias_report.py              # 요약 + data/alias_report.tsv 기록
  python tools/alias_report.py --db X.sqlite

검토할 때 볼 것:
  - "넓음" 표시: 한 표기가 혼자 500건 넘게 걸린다. 일반 단어이거나 다른 말의
    일부로 걸리는 것일 수 있다 (예: yoga 는 yogacara 에도 걸린다).
  - "숨은 독음": 한자 표기에서 자동으로 만든 한글 독음. 동음이의어(지장=智藏/地藏)면
    그 한자 표기를 빼거나 줄을 나눈다.
  - 합계 0건인 줄은 지금 자료에는 영향이 없다(자료가 늘면 쓰인다).
"""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "indexer"))

import search_keys as sk  # noqa: E402

WIDE = 500


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", default=str(REPO / "data" / "catalog.sqlite"))
    ap.add_argument("--aliases", default=str(REPO / "data" / "authority" / "aliases.tsv"))
    ap.add_argument("--out", default=str(REPO / "data" / "alias_report.tsv"))
    args = ap.parse_args(argv)

    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    keys = [
        " ".join((sk.fold_text(sk.strip_ext(fn or "")), sp or "", sk.fold_text(title),
                  sk.fold_text(authors), se or ""))
        for fn, sp, title, authors, se in conn.execute(
            "SELECT filename, search_path, title, authors, search_extra "
            "FROM documents WHERE is_deleted = 0")
    ]
    conn.close()
    table = sk._hanja_table()
    groups = sk.load_aliases(args.aliases)

    def hits(forms: list[str]) -> set[int]:
        return {i for i, k in enumerate(keys) if any(f in k for f in forms)}

    rows, zero, wide = [], 0, 0
    for kind, forms in groups:
        hidden = sk.alias_hidden_forms(forms)
        total: set[int] = set()
        per, flags = [], []
        for f in forms + hidden:
            sf = sk.alias_search_forms(f, table)
            if not sf:
                per.append(f"{f}: (약호)")
                continue
            h = hits(sf)
            total |= h
            per.append(f"{f}: {len(h)}")
            if len(h) > WIDE:
                flags.append(f"넓음 {f}")
        if not total:
            zero += 1
        if flags:
            wide += 1
        rows.append([kind, forms[0], len(total), " | ".join(per),
                     ", ".join(hidden), "; ".join(flags)])

    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        w.writerow(["종류", "대표 표기", "합계(건)", "표기별 건수", "숨은 독음", "확인 필요"])
        w.writerows(rows)

    print(f"별칭 {len(groups)}줄, 자료 {len(keys):,}건")
    print(f"  합계 0건인 줄  {zero}")
    print(f"  '넓음' 표기가 있는 줄  {wide}")
    for r in sorted(rows, key=lambda r: -r[2])[:15]:
        print(f"  {r[2]:>6,}  {r[1]}" + (f"   ← {r[5]}" if r[5] else ""))
    print(f"→ {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
