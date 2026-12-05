#!/usr/bin/env python3
"""migrate_sidecars.py — Drive ID가 바뀐 파일에 기존 OCR 결과를 이어 준다.

파일을 지우고 다시 올렸거나 다른 사본으로 바꾸면 Drive ID가 달라져서, 재색인 때
옛 문서는 `missing`, 새 파일은 `new`로 잡히고 OCR을 처음부터 다시 해야 한다.
이 도구는 둘을 (파일명, 크기)로 짝지어 옛 사이드카를 새 ID로 복사한다.

순서:
  python indexer/build_index.py --dry-run     # data/reindex_plan.tsv 생성
  python tools/migrate_sidecars.py            # 미리 보기 (아무것도 쓰지 않음)
  python tools/migrate_sidecars.py --apply    # 사이드카 복사
  python indexer/build_index.py --no-body     # 실제 재색인

짝짓기는 보수적이다: 파일명(NFC)과 크기가 모두 같고, 그 조합이 옛 쪽과 새 쪽에
각각 하나뿐일 때만 잇는다. 옛 사이드카는 지우지 않는다.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "indexer"))


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")


def read_plan(plan_path: Path) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """→ (missing [(old_id, old_relpath)], new [(new_id, new_relpath)])"""
    missing, new = [], []
    with plan_path.open(encoding="utf-8") as f:
        next(f, None)
        for line in f:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            action, doc_id, old_rel, new_rel = parts[:4]
            if action == "missing":
                missing.append((doc_id, old_rel))
            elif action == "new":
                new.append((doc_id, new_rel))
    return missing, new


def sidecar_path(text_root: Path, drive_id: str) -> Path:
    return text_root / drive_id[:2] / f"{drive_id}.txt"


def rewrite_header(raw: str, new_values: dict[str, str], old_id: str) -> str:
    """Replace the given header fields and note where the text came from.

    Sidecar layout: '# key: value' lines, a bare '#' line, then the body.
    A sidecar without that header is returned unchanged.
    """
    lines = raw.split("\n")
    end = next((i for i, ln in enumerate(lines) if ln.rstrip() == "#"), None)
    if end is None or not all(ln.startswith("# ") for ln in lines[:end]):
        return raw
    header = []
    pending = dict(new_values)
    for ln in lines[:end]:
        key = ln[2:].split(": ", 1)[0].strip() if ": " in ln else None
        if key == "migrated_from":
            continue
        if key in pending:
            header.append(f"# {key}: {pending.pop(key)}")
        else:
            header.append(ln)
    for key, value in pending.items():
        header.append(f"# {key}: {value}")
    header.append(f"# migrated_from: {old_id}")
    return "\n".join(header + lines[end:])


def label_for(relpath: str, folders: list[tuple[str, str]]) -> str:
    rel = nfc(relpath)
    best = ""
    label = rel.split("/", 1)[0]
    for folder, lab in folders:
        f = nfc(folder)
        if (rel == f or rel.startswith(f + "/")) and len(f) > len(best):
            best, label = f, nfc(lab)
    return label


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="실제로 사이드카를 복사한다")
    ap.add_argument("--plan", default=None, help="기본 data/reindex_plan.tsv")
    ap.add_argument("--config", default=None, help="기본 indexer/config.yaml")
    ap.add_argument("--db", default=None, help="기본 data/catalog.sqlite")
    args = ap.parse_args(argv)

    import yaml
    from build_index import resolve_include_folders  # type: ignore

    cfg_path = Path(args.config) if args.config else REPO / "indexer" / "config.yaml"
    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    drive_root = Path(cfg["drive_root"])
    text_root = REPO / (cfg.get("ocr") or {}).get("text_root", "data/ocr_text")
    plan_path = Path(args.plan) if args.plan else REPO / "data" / "reindex_plan.tsv"
    db_path = Path(args.db) if args.db else REPO / "data" / "catalog.sqlite"

    if not plan_path.exists():
        print(f"[error] {plan_path} 없음 — 먼저 python indexer/build_index.py --dry-run",
              file=sys.stderr)
        return 2
    missing, new = read_plan(plan_path)
    folders = resolve_include_folders(cfg)

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    sizes = dict(con.execute("SELECT id, size FROM documents"))
    con.close()

    # Old side: only documents that actually have a sidecar to hand over.
    old_by_key: dict[tuple[str, int], list[str]] = defaultdict(list)
    n_old_without_sidecar = 0
    for old_id, old_rel in missing:
        if old_id.startswith("path:") or not sidecar_path(text_root, old_id).exists():
            n_old_without_sidecar += 1
            continue
        key = (nfc(old_rel.rsplit("/", 1)[-1]), int(sizes.get(old_id) or -1))
        old_by_key[key].append(old_id)

    new_by_key: dict[tuple[str, int], list[tuple[str, str]]] = defaultdict(list)
    n_new_done = n_new_unreadable = 0
    for new_id, new_rel in new:
        if new_id.startswith("path:"):
            n_new_unreadable += 1
            continue
        if sidecar_path(text_root, new_id).exists():
            n_new_done += 1
            continue
        try:
            size = (drive_root / new_rel).stat().st_size
        except OSError:
            n_new_unreadable += 1
            continue
        new_by_key[(nfc(new_rel.rsplit("/", 1)[-1]), size)].append((new_id, new_rel))

    pairs = []          # (old_id, new_id, new_rel)
    ambiguous = 0
    for key, olds in old_by_key.items():
        news = new_by_key.get(key)
        if not news:
            continue
        if len(olds) == 1 and len(news) == 1:
            pairs.append((olds[0], news[0][0], news[0][1]))
        else:
            ambiguous += 1

    n_new_candidates = sum(len(v) for v in new_by_key.values())
    n_old_candidates = sum(len(v) for v in old_by_key.values())
    print(f"계획: missing {len(missing):,}건 / new {len(new):,}건 ({plan_path.name})")
    print(f"  옮길 수 있음        {len(pairs):,}건")
    print(f"  짝이 여러 개라 보류  {ambiguous:,}종")
    print(f"  짝 없는 새 파일     {n_new_candidates - len(pairs):,}건 (OCR 필요)")
    print(f"  짝 없는 옛 문서     {n_old_candidates - len(pairs):,}건")
    print(f"  새 파일에 이미 사이드카 있음 {n_new_done:,} · 읽을 수 없음 {n_new_unreadable:,}"
          f" · 옛 문서에 사이드카 없음 {n_old_without_sidecar:,}")
    for old_id, new_id, new_rel in pairs[:5]:
        print(f"    {old_id[:10]}… → {new_id[:10]}…  {nfc(new_rel)[:80]}")

    if not args.apply:
        print("\n미리 보기입니다. 아무것도 쓰지 않았습니다. 실제 복사: --apply")
        return 0

    copied = 0
    for old_id, new_id, new_rel in pairs:
        src, dst = sidecar_path(text_root, old_id), sidecar_path(text_root, new_id)
        if dst.exists():
            continue
        raw = src.read_text(encoding="utf-8", errors="replace")
        out = rewrite_header(raw, {
            "drive_id": new_id,
            "relpath": nfc(new_rel),
            "folder": label_for(new_rel, folders),
            "filename": nfc(new_rel.rsplit("/", 1)[-1]),
        }, old_id)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(".txt.tmp")
        tmp.write_text(out, encoding="utf-8")
        os.replace(tmp, dst)
        copied += 1
    print(f"\n사이드카 {copied:,}개를 새 ID로 복사했습니다. "
          "다음: python indexer/build_index.py --no-body")
    return 0


if __name__ == "__main__":
    sys.exit(main())
