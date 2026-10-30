#!/usr/bin/env python3
"""postproc_clean.py — CJK 공백 수리 후처리 (Phase 2).

quality_audit.tsv에서 cjk_space_ratio > 0.10 이고 CJK 비중 > 0.05인 sidecar를 골라
본문·제목의 CJK 글자 간 공백을 제거한다 (한글 제외, Latin/숫자 경계 보존).

사용법:
  python indexer/postproc_clean.py --dry-run           # 대상·diff 리포트만
  python indexer/postproc_clean.py --apply --limit 100 # 표본 적용
  python indexer/postproc_clean.py --apply             # 전체 적용

안전장치:
- 원본은 data/ocr_text_raw/<bb>/<id>.txt 로 먼저 복사 (이미 있으면 덮어쓰지 않음)
- tmp 파일 작성 후 os.replace 원자 교체
- 수리 후 재채점해서 점수 하락 시 적용하지 않음 (개악 불가)
- 헤더에 postproc/postproc_at/quality_score 기록 → 재실행 시 스킵 (아이덤포턴시)
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import shutil
import sys
import time
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from quality_metrics import (  # noqa: E402
    compute_metrics, quality_score, fix_cjk_spacing, clean_body, split_sidecar,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEXT_ROOT = os.path.join(REPO, "data", "ocr_text")
RAW_ROOT = os.path.join(REPO, "data", "ocr_text_raw")
AUDIT_TSV = os.path.join(REPO, "data", "quality", "quality_audit.tsv")
OUT_DIR = os.path.join(REPO, "data", "quality")
POSTPROC_TAG = "cjk-space-v1"

KST = timezone(timedelta(hours=9))


def load_targets():
    rows = list(csv.DictReader(open(AUDIT_TSV, encoding="utf-8"), delimiter="\t"))
    targets = []
    for r in rows:
        try:
            ratio = float(r["cjk_space_ratio"] or 0)
            cjk = float(r["share_han"] or 0) + float(r["share_kana"] or 0)
        except ValueError:
            continue
        if ratio > 0.10 and cjk > 0.05 and r["category"] != "READ_ERROR":
            targets.append(r)
    return targets


def sidecar_path(drive_id: str) -> str:
    return os.path.join(TEXT_ROOT, drive_id[:2], drive_id + ".txt")


def rebuild_sidecar(header_lines, body: str) -> str:
    return "\n".join(header_lines) + "\n#\n" + body


def process_one(drive_id: str, apply: bool):
    """반환: (status, old_score, new_score, removed_spaces)"""
    path = sidecar_path(drive_id)
    if not os.path.exists(path):
        return "MISSING", 0, 0, 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        raw = fh.read()

    header, body = split_sidecar(raw)
    if header.get("postproc") == POSTPROC_TAG:
        return "ALREADY", 0, 0, 0

    pages = int(header.get("pages") or 0)
    m_old = compute_metrics(body, pages=pages)
    s_old = quality_score(m_old)

    new_body = clean_body(fix_cjk_spacing(body))
    removed = len(body) - len(new_body)
    m_new = compute_metrics(new_body, pages=pages)
    s_new = quality_score(m_new)

    if s_new < s_old:
        return "WORSE_SKIP", s_old, s_new, removed

    if not apply:
        return "WOULD_FIX", s_old, s_new, removed

    # 원본 아카이브 (최초 1회만)
    raw_path = os.path.join(RAW_ROOT, drive_id[:2], drive_id + ".txt")
    if not os.path.exists(raw_path):
        os.makedirs(os.path.dirname(raw_path), exist_ok=True)
        shutil.copy2(path, raw_path)

    # 헤더 재구성: 기존 라인 유지 + title 수리 + postproc 필드 추가
    lines = raw.split("\n")
    hdr_lines = []
    for line in lines:
        if line.rstrip() == "#":
            break
        if line.startswith("# title: "):
            fixed_title = fix_cjk_spacing(line[len("# title: "):])
            hdr_lines.append("# title: " + fixed_title)
        elif line.startswith("# postproc") or line.startswith("# quality_score"):
            continue
        elif line.startswith("#"):
            hdr_lines.append(line)
    hdr_lines.append(f"# postproc: {POSTPROC_TAG}")
    hdr_lines.append(f"# postproc_at: {datetime.now(KST).isoformat(timespec='seconds')}")
    hdr_lines.append(f"# quality_score: {s_new}")

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(rebuild_sidecar(hdr_lines, new_body))
    os.replace(tmp, path)
    return "FIXED", s_old, s_new, removed


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    targets = load_targets()
    print(f"공백 수리 대상: {len(targets):,}건")
    if args.limit:
        targets = targets[:args.limit]

    t0 = time.time()
    stats = {}
    applied_ids = []
    diffs = []
    random.seed(3)
    diff_sample = set(r["drive_id"] for r in random.sample(targets, min(30, len(targets))))

    for i, r in enumerate(targets):
        did = r["drive_id"]
        status, s_old, s_new, removed = process_one(did, apply=args.apply)
        stats[status] = stats.get(status, 0) + 1
        if status in ("FIXED", "WOULD_FIX"):
            applied_ids.append(did)
            if did in diff_sample:
                diffs.append((did, r["relpath"], s_old, s_new, removed))
        if (i + 1) % 1000 == 0:
            print(f"  {i+1:,}/{len(targets):,} ({time.time()-t0:.0f}s) {stats}")

    print(f"\n완료 ({time.time()-t0:.1f}s): {stats}")

    mode = "apply" if args.apply else "dryrun"
    with open(os.path.join(OUT_DIR, f"postproc_{mode}_report.json"), "w", encoding="utf-8") as fh:
        json.dump({"stats": stats, "n_targets": len(targets),
                   "at": datetime.now(KST).isoformat(timespec="seconds")}, fh,
                  ensure_ascii=False, indent=2)
    if args.apply and applied_ids:
        with open(os.path.join(OUT_DIR, "postproc_applied_ids.txt"), "a", encoding="utf-8") as fh:
            fh.write("\n".join(applied_ids) + "\n")

    if diffs:
        print("\n=== 표본 diff (점수 변화) ===")
        for did, rel, s_old, s_new, removed in diffs[:15]:
            print(f"  [{s_old}→{s_new}] -{removed:,}자 공백 | {rel[:70]}")


if __name__ == "__main__":
    main()
