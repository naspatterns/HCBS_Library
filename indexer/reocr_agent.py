#!/usr/bin/env python3
"""reocr_agent.py — 품질 불량 sidecar 재OCR (Phase 3, Vision 라우트).

파이프라인: 큐 로드 → PDF 경로 해석 → pdftoppm 렌더(청크) → visionocr 일괄 인식
→ 품질 재채점 → best-of 교체 (개악 불가) → 큐 상태 갱신.

사용법:
  python indexer/reocr_agent.py --build-queue        # 큐 생성 (기존 큐 보존)
  python indexer/reocr_agent.py --status             # 큐 현황
  python indexer/reocr_agent.py                      # 큐 소비 (중단 안전)
  python indexer/reocr_agent.py --limit 5            # 시험

아이덤포턴시: 큐 state + sidecar 헤더 ocr_version=2 이중 확인.
ocr_index.tsv는 건드리지 않는다 (Phase 4에서 --rebuild-tsv로 일괄 반영).
"""

from __future__ import annotations

import argparse
import csv
import glob
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from quality_metrics import (  # noqa: E402
    compute_metrics, quality_score, clean_body, fix_cjk_spacing, split_sidecar,
    path_prior,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_YAML = os.path.join(REPO, "indexer", "config.yaml")
CATALOG_DB = os.path.join(REPO, "data", "catalog.sqlite")
TEXT_ROOT = os.path.join(REPO, "data", "ocr_text")
RAW_ROOT = os.path.join(REPO, "data", "ocr_text_raw")
AUDIT_TSV = os.path.join(REPO, "data", "quality", "quality_audit.tsv")
INDEX_TSV = os.path.join(REPO, "data", "ocr_index.tsv")
QUEUE_TSV = os.path.join(REPO, "data", "quality", "reocr_queue.tsv")
VISIONOCR = os.path.join(REPO, "tools", "visionocr", "visionocr")

ENGINE_TAG = "vision-macos26 (RecognizeDocumentsRequest)"
# 교체 조건: 새 점수 >= 기존 점수.
# 지표는 구조적 결함(스크립트 잡탕·파편화)에는 민감하지만 자잘한 쓰레기 토큰
# ("EN, DOR, LDL, ०683")과 오자 수준 차이에는 포화된다. 실측 결과 동점 문서도
# Vision 출력이 인간 기준으로 명백히 우수 → 동점이면 Vision 채택.
# 단, 분량 가드(기존의 50% 미만이면 부분 실패로 간주)로 잘린 출력 방어.
SCORE_MARGIN = 0
MIN_CHARS_RATIO = 0.5
RENDER_DPI = 200
CHUNK_PAGES = 40
DOC_TIMEOUT_SEC = 2400        # 렌더+인식 합산 상한 (40분)
MAX_BODY_CHARS = 1000000
FLUSH_EVERY = 5

KST = timezone(timedelta(hours=9))

QUEUE_COLS = ["drive_id", "relpath", "route", "priority", "size_mb", "old_score",
              "state", "new_score", "attempted_at", "note"]


def now_iso():
    return datetime.now(KST).isoformat(timespec="seconds")


def load_drive_root():
    """config.yaml의 drive_root (build_index.py·ocr_agent.py와 같은 설정)."""
    import yaml
    with open(CONFIG_YAML, "r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    root = cfg.get("drive_root") or ""
    if not root or not os.path.isdir(root):
        sys.exit(f"[FATAL] drive_root를 찾을 수 없음: {root!r} "
                 f"({CONFIG_YAML} 확인, Drive 마운트 확인)")
    return root


def current_relpaths():
    """drive_id → 현재 relpath (catalog.sqlite 기준).

    큐·sidecar의 relpath는 OCR 당시 경로라 Drive 폴더를 정리하면 낡는다.
    카탈로그는 재색인 때마다 갱신되므로 그쪽을 우선한다.
    """
    if not os.path.exists(CATALOG_DB):
        return {}
    con = sqlite3.connect(f"file:{CATALOG_DB}?mode=ro", uri=True)
    try:
        return {
            did: rel for did, rel in con.execute(
                "SELECT drive_id, relpath FROM documents "
                "WHERE is_deleted = 0 AND drive_id IS NOT NULL AND drive_id != ''")
        }
    finally:
        con.close()


# ---------------------------------------------------------------- 큐 관리

def build_queue(force=False):
    if os.path.exists(QUEUE_TSV) and not force:
        print(f"큐가 이미 존재: {QUEUE_TSV} (강제 재생성은 --rebuild-queue)")
        return

    sizes = {}
    with open(INDEX_TSV, encoding="utf-8") as fh:
        rd = csv.DictReader(fh, delimiter="\t")
        for r in rd:
            try:
                sizes[r["drive_id"]] = float(r.get("size_mb") or 0)
            except (ValueError, KeyError):
                pass

    def size_of(drive_id):
        # TSV 조인 실패 시 sidecar 헤더의 size_bytes 폴백 (실패하면 미상=중간 우선)
        s = sizes.get(drive_id, 0)
        if s:
            return s
        sc = os.path.join(TEXT_ROOT, drive_id[:2], drive_id + ".txt")
        try:
            with open(sc, encoding="utf-8", errors="replace") as fh:
                head = fh.read(1500)
            for line in head.split("\n"):
                if line.startswith("# size_bytes: "):
                    return int(line[len("# size_bytes: "):]) / 1048576.0
        except (OSError, ValueError):
            pass
        return 50.0  # 미상 → 중간 크기로 간주

    rows = []
    with open(AUDIT_TSV, encoding="utf-8") as fh:
        for r in csv.DictReader(fh, delimiter="\t"):
            cat, route = r["category"], r["route"]
            if cat == "REOCR_NEEDED" and route == "vision":
                cjk = float(r["share_han"] or 0) + float(r["share_kana"] or 0)
                ja_prior = path_prior(r["relpath"]) == "ja" or cjk > 0.10
                priority = 1 if ja_prior else 2
            elif cat == "REOCR_NEEDED" and route in ("tess_san", "tess_bod"):
                priority = 9  # 후순위 (사용자 지시: 이번 라운드 제외)
            elif cat == "REVIEW":
                priority = 3
            else:
                continue
            rows.append({
                "drive_id": r["drive_id"], "relpath": r["relpath"],
                "route": route or "vision", "priority": priority,
                "size_mb": round(size_of(r["drive_id"]), 2),
                "old_score": r["score"],
                "state": "PENDING" if priority < 9 else "UNSUPPORTED",
                "new_score": "", "attempted_at": "", "note": "",
            })

    rows.sort(key=lambda r: (r["priority"], r["size_mb"]))
    _flush_queue(rows)
    print(f"큐 생성: {len(rows):,}건 "
          f"(P1 일본어 {sum(1 for r in rows if r['priority']==1):,} / "
          f"P2 기타 {sum(1 for r in rows if r['priority']==2):,} / "
          f"P3 REVIEW {sum(1 for r in rows if r['priority']==3):,} / "
          f"후순위 {sum(1 for r in rows if r['priority']==9):,})")


def load_queue():
    with open(QUEUE_TSV, encoding="utf-8") as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


def _flush_queue(rows):
    tmp = QUEUE_TSV + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=QUEUE_COLS, delimiter="\t",
                           extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, QUEUE_TSV)


# ---------------------------------------------------------------- OCR 실행

def render_and_ocr(pdf_path: str, pages: int, deadline: float):
    """PDF → 텍스트. 청크 렌더 + visionocr 일괄. 시간 초과 시 TimeoutError."""
    texts = []
    tmpdir = tempfile.mkdtemp(prefix="hcbs_reocr_")
    try:
        first = 1
        while pages == 0 or first <= pages:
            if time.time() > deadline:
                raise TimeoutError("doc timeout")
            last = first + CHUNK_PAGES - 1 if pages else 0
            if pages:
                last = min(last, pages)
            prefix = os.path.join(tmpdir, f"c{first:05d}")
            cmd = ["pdftoppm", "-gray", "-r", str(RENDER_DPI), "-png",
                   "-f", str(first)]
            if last:
                cmd += ["-l", str(last)]
            cmd += [pdf_path, prefix]
            r = subprocess.run(cmd, capture_output=True,
                               timeout=max(30, deadline - time.time()))
            pngs = sorted(glob.glob(prefix + "*.png"))
            if not pngs:
                if first == 1 and r.returncode != 0:
                    raise RuntimeError(f"pdftoppm 실패: {r.stderr.decode()[:200]}")
                break  # 페이지 소진
            v = subprocess.run([VISIONOCR] + pngs, capture_output=True,
                               timeout=max(60, deadline - time.time()))
            texts.append(v.stdout.decode("utf-8", errors="replace"))
            for p in pngs:
                os.unlink(p)
            if pages == 0 and len(pngs) < CHUNK_PAGES:
                break
            first += CHUNK_PAGES
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return "\f".join(texts)


# ---------------------------------------------------------------- sidecar 갱신

def _title_quality(t: str) -> float:
    if not t:
        return 0.0
    letters = sum(1 for c in t if c.isalpha() or ord(c) > 0x3000)
    frag = sum(1 for tok in t.split() if len(tok) == 1)
    return letters / max(1, len(t)) - 0.3 * (frag / max(1, len(t.split())))


def choose_title(old_title: str, body: str) -> str:
    cand = ""
    for line in body.split("\n"):
        line = line.strip()
        if 4 <= len(line) <= 150:
            cand = line
            break
    if _title_quality(cand) > _title_quality(old_title) + 0.15:
        return cand
    return old_title or cand


def detect_lang(m: dict) -> str:
    if m["share_hangul"] > 0.3:
        return "ko"
    if (m["share_han"] + m["share_kana"]) > 0.3:
        return "ja" if m["share_kana"] > 0.05 else "zh"
    if m["share_deva"] > 0.3:
        return "sa"
    return "en"


def write_new_sidecar(path: str, old_header: dict, body: str,
                      new_score: int, old_score, m: dict):
    keep_keys = ["drive_id", "relpath", "folder", "filename", "size_bytes",
                 "pages", "langs", "authors", "year", "doi", "publisher",
                 "place", "journal", "keywords"]
    lines = []
    for k in keep_keys:
        if k in old_header:
            lines.append(f"# {k}: {old_header[k]}")
    lines.append(f"# title: {choose_title(old_header.get('title', ''), body)}")
    lines.append(f"# engine: {ENGINE_TAG}")
    lines.append("# status: OCR_DONE")
    lines.append(f"# completed_at: {now_iso()}")
    lines.append(f"# chars: {len(body)}")
    lines.append(f"# lang_detected: {detect_lang(m)}")
    lines.append("# ocr_version: 2")
    lines.append("# reocr_route: vision")
    lines.append(f"# quality_score: {new_score}")
    lines.append(f"# prev_engine: {old_header.get('engine', '')}")
    lines.append(f"# prev_quality_score: {old_score}")

    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n#\n" + body)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 메인 루프

def process_queue(limit=0):
    rows = load_queue()
    pending = [r for r in rows if r["state"] == "PENDING"]
    print(f"큐: 전체 {len(rows):,} / PENDING {len(pending):,}")
    done_count = 0
    t_start = time.time()
    consecutive_eperm = 0  # Drive 마운트 핸들 붕괴 감지
    drive_root = load_drive_root()
    relpaths = current_relpaths()

    for r in rows:
        if r["state"] != "PENDING":
            continue
        if limit and done_count >= limit:
            break
        did = r["drive_id"]
        sc_path = os.path.join(TEXT_ROOT, did[:2], did + ".txt")
        r["attempted_at"] = now_iso()

        try:
            if not os.path.exists(sc_path):
                r["state"], r["note"] = "PATH_MISSING", "sidecar 없음"
                continue
            with open(sc_path, encoding="utf-8", errors="replace") as fh:
                old_raw = fh.read()
            old_header, old_body = split_sidecar(old_raw)
            if old_header.get("ocr_version") == "2":
                r["state"], r["note"] = "DONE", "이미 v2"
                continue

            pdf_path = os.path.join(drive_root, relpaths.get(did) or r["relpath"])
            if not os.path.exists(pdf_path):
                r["state"], r["note"] = "PATH_MISSING", "PDF 없음"
                continue

            # Drive 캐시 프리웜
            try:
                with open(pdf_path, "rb") as fh:
                    fh.read(1)
            except OSError:
                pass

            pages = int(old_header.get("pages") or 0)
            t0 = time.time()
            body = render_and_ocr(pdf_path, pages, deadline=t0 + DOC_TIMEOUT_SEC)
            body = clean_body(fix_cjk_spacing(body))[:MAX_BODY_CHARS]

            m_new = compute_metrics(body, pages=pages)
            s_new = quality_score(m_new)
            m_old = compute_metrics(old_body, pages=pages)
            s_old = quality_score(m_old)
            r["new_score"] = s_new

            if len(body.strip()) < 100:
                r["state"], r["note"] = "FAILED", "빈 출력"
            elif len(body) < MIN_CHARS_RATIO * len(old_body) and s_new <= s_old:
                r["state"] = "NO_IMPROVEMENT"
                r["note"] = f"{s_old}→{s_new} 분량부족 {len(body)}/{len(old_body)}"
            elif s_new >= s_old + SCORE_MARGIN:
                raw_path = os.path.join(RAW_ROOT, did[:2], did + ".txt")
                if not os.path.exists(raw_path):
                    os.makedirs(os.path.dirname(raw_path), exist_ok=True)
                    shutil.copy2(sc_path, raw_path)
                write_new_sidecar(sc_path, old_header, body, s_new, s_old, m_new)
                r["state"] = "DONE"
                r["note"] = f"{s_old}→{s_new} ({time.time()-t0:.0f}s)"
            else:
                r["state"] = "NO_IMPROVEMENT"
                r["note"] = f"{s_old}→{s_new}"
            consecutive_eperm = 0
            print(f"[{r['state']}] {r['note']} p{pages} {r['relpath'][:60]}",
                  flush=True)

        except TimeoutError:
            r["state"], r["note"] = "FAILED", "timeout"
            print(f"[TIMEOUT] {r['relpath'][:60]}", flush=True)
        except subprocess.TimeoutExpired:
            r["state"], r["note"] = "FAILED", "subprocess timeout"
            print(f"[TIMEOUT] {r['relpath'][:60]}", flush=True)
        except Exception as e:
            # EPERM 연쇄 = 장시간 실행으로 Drive 마운트 핸들이 죽은 것.
            # 큐를 FAILED로 태우지 말고 프로세스를 재시작해 새 핸들을 받는다.
            if isinstance(e, OSError) and e.errno == 1:
                consecutive_eperm += 1
                if consecutive_eperm >= 5:
                    r["state"], r["note"] = "PENDING", ""
                    _flush_queue(rows)
                    print("[FATAL] EPERM 연쇄 감지 — Drive 핸들 붕괴. "
                          "재시작을 위해 종료(exit 2)", flush=True)
                    sys.exit(2)
            r["state"], r["note"] = "FAILED", str(e)[:120]
            print(f"[ERROR] {e} | {r['relpath'][:60]}", flush=True)
        finally:
            done_count += 1
            if done_count % FLUSH_EVERY == 0:
                _flush_queue(rows)

    _flush_queue(rows)
    el = time.time() - t_start
    states = Counter(r["state"] for r in rows)
    print(f"\n종료 ({el:.0f}s, {done_count}건 처리): {dict(states)}")


def show_status():
    rows = load_queue()
    states = Counter(r["state"] for r in rows)
    prio = Counter(f"P{r['priority']}:{r['state']}" for r in rows)
    print(f"큐 {len(rows):,}건: {dict(states)}")
    improved = [r for r in rows if r["state"] == "DONE" and r["new_score"]]
    if improved:
        gains = [int(r["new_score"]) - int(r["old_score"]) for r in improved
                 if r["old_score"] and r["new_score"]]
        if gains:
            print(f"DONE {len(improved):,}건 평균 점수 향상: +{sum(gains)/len(gains):.1f}")
    for k in sorted(prio):
        print(f"  {k}: {prio[k]:,}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build-queue", action="store_true")
    ap.add_argument("--rebuild-queue", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    if args.build_queue or args.rebuild_queue:
        build_queue(force=args.rebuild_queue)
    elif args.status:
        show_status()
    else:
        process_queue(limit=args.limit)


if __name__ == "__main__":
    main()
