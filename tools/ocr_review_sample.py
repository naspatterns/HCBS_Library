#!/usr/bin/env python3
"""OCR 사이드카를 읽고 판정하기 위한 층별 표본과 발췌를 만든다 (사이드카는 읽기만).

    python tools/ocr_review_sample.py --n 60            # 시범: 60건
    python tools/ocr_review_sample.py --n 300           # 본조사: 앞의 60건을 포함해 300건
    python tools/ocr_review_sample.py --rejudge 20      # 이미 본 것 20건을 새 번호로 다시

층: 엔진(tess / vision / pdf) × 주된 문자(latin / kana / deva / han / hangul / other)
    × 기계 점수대(lo <60 / mid 60~79 / hi ≥80).
판정이 기존 점수에 끌려가지 않도록 발췌 묶음에는 일련번호와 글만 넣는다.
점수·엔진·경로는 열쇠 파일(sample_key.tsv)에만 있다.

산출물은 모두 data/quality/text_review/ (git 제외):
    population.tsv        전체 사이드카의 층 (다시 돌릴 때 재사용)
    sample_key.tsv        일련번호 ↔ 문서
    excerpts/batch_NN.md  20건씩, 문서마다 발췌 2곳 × 약 800자
"""
from __future__ import annotations

import argparse
import hashlib
import sys
import time
from collections import Counter, defaultdict
from multiprocessing import Pool
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "indexer"))
import quality_metrics as qm  # noqa: E402

TEXT_ROOT = ROOT / "data" / "ocr_text"
OUT = ROOT / "data" / "quality" / "text_review"
SEED = "hcbs-ocr-review-1"
EXCERPT_CHARS = 800
BATCH = 20
SCRIPTS = ("latin", "kana", "deva", "han", "hangul")
POP_COLS = ["drive_id", "engine", "script", "band", "score", "pages", "chars", "dup_key", "relpath"]
KEY_COLS = ["serial", "stage", "batch", "drive_id", "engine", "script", "band", "score",
            "pages", "chars", "where_a", "where_b", "relpath"]


def engine_class(engine: str) -> str:
    e = (engine or "").lower()
    if "vision" in e:
        return "vision"
    if "pdfminer" in e:
        return "pdf"
    return "tess"


def band_of(score: int) -> str:
    return "lo" if score < 60 else "mid" if score < 80 else "hi"


def describe(path_str: str) -> dict:
    """사이드카 한 건 → 층을 정하는 값들."""
    p = Path(path_str)
    header, body = qm.split_sidecar(p.read_text(encoding="utf-8", errors="replace"))
    try:
        pages = int(header.get("pages") or 0)
    except ValueError:
        pages = 0
    m = qm.compute_metrics(body, pages)
    script = m["dominant"] if m["dominant"] in SCRIPTS else "other"
    score = qm.quality_score(m)
    return {
        "drive_id": p.stem, "engine": engine_class(header.get("engine", "")),
        "script": script, "band": band_of(score), "score": score, "pages": pages,
        "chars": len(body.strip()),
        # 여러 폴더에 있는 같은 파일은 한 번만 뽑는다.
        "dup_key": (header.get("filename", "") + "|" + header.get("size_bytes", "")) or p.stem,
        "relpath": header.get("relpath", ""),
    }


def rank(drive_id: str, salt: str = "") -> str:
    """고정된 씨앗으로 정한 무작위 순서 — 같은 입력이면 늘 같은 표본."""
    return hashlib.sha1((SEED + salt + drive_id).encode()).hexdigest()


def allocate(sizes: dict, n: int, floor: int) -> dict:
    """층 크기 → 층마다 뽑을 건수. 층마다 floor 건을 먼저 주고 나머지는 크기에 비례."""
    out = {s: 0 for s in sizes}
    left = n
    for s in sorted(sizes, key=lambda s: -sizes[s]):       # 모자라면 큰 층부터
        k = min(floor, sizes[s], left)
        out[s] = k
        left -= k
    while left > 0:
        room = {s: sizes[s] - out[s] for s in sizes if sizes[s] > out[s]}
        if not room:
            break
        total = sum(room.values())
        shares = {s: left * room[s] / total for s in room}
        given = 0
        for s in room:
            k = min(room[s], int(shares[s]))
            out[s] += k
            given += k
        left -= given
        if given == 0:                                        # 남은 것은 큰 나머지 순으로 하나씩
            for s in sorted(room, key=lambda s: -(shares[s] - int(shares[s]))):
                if left == 0:
                    break
                if sizes[s] > out[s]:
                    out[s] += 1
                    left -= 1
    return out


def pick(population: list[dict], n: int, floor: int) -> list[dict]:
    """층별 표본. n 을 늘려 다시 불러도 앞서 뽑힌 문서는 그대로 들어 있다."""
    firsts: dict[str, dict] = {}
    for row in sorted(population, key=lambda r: rank(r["drive_id"])):
        firsts.setdefault(row["dup_key"], row)
    strata = defaultdict(list)
    for row in firsts.values():
        strata[(row["engine"], row["script"], row["band"])].append(row)
    for rows in strata.values():
        rows.sort(key=lambda r: rank(r["drive_id"]))
    alloc = allocate({s: len(v) for s, v in strata.items()}, n, floor)
    return [r for s, rows in strata.items() for r in rows[:alloc[s]]]


def excerpts(body: str) -> list[tuple[str, str]]:
    """본문 → [(어디서, 글)] 최대 2곳. 앞쪽 1/4, 뒤쪽 3/4 지점의 쪽 첫머리부터 EXCERPT_CHARS 자."""
    body = body.strip("\n\f ")
    if not body:
        return [("empty", "")]
    if len(body) <= EXCERPT_CHARS * 2:
        if len(body) <= EXCERPT_CHARS:
            return [("all", body)]
        return [("chars 0", body[:EXCERPT_CHARS]), (f"chars {EXCERPT_CHARS}", body[EXCERPT_CHARS:])]
    pages = body.split("\f")
    out = []
    if len(pages) >= 4:
        starts, pos = [], 0
        for pg in pages:
            starts.append(pos)
            pos += len(pg) + 1
        for frac in (0.25, 0.75):
            i = min(len(pages) - 1, int(len(pages) * frac))
            # 글이 거의 없는 쪽(도판·백지)은 다음 쪽으로 넘어간다.
            while i < len(pages) - 1 and len(pages[i].strip()) < 200:
                i += 1
            text = body[starts[i]:starts[i] + EXCERPT_CHARS * 2].lstrip("\n\f ")
            out.append((f"page {i + 1}/{len(pages)}", text[:EXCERPT_CHARS]))
    else:
        for frac in (0.25, 0.75):
            at = int(len(body) * frac)
            nl = body.find("\n", at)                           # 줄 첫머리에서 시작
            at = nl + 1 if 0 <= nl < at + 200 else at
            out.append((f"chars {at}", body[at:at + EXCERPT_CHARS]))
    return out


def clean(text: str) -> str:
    """묶음 파일에 넣을 수 있게: 폼피드는 줄바꿈으로, '## ' 로 시작하는 줄은 제목과 헷갈리지 않게."""
    text = text.replace("\f", "\n").replace("\r", "")
    return "\n".join(("  " + ln) if ln.startswith("## ") else ln for ln in text.split("\n"))


def read_tsv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    # splitlines() 는 경로에 든 U+2028 같은 글자에서도 줄을 끊는다.
    lines = path.read_text(encoding="utf-8").split("\n")
    cols = lines[0].split("\t")
    return [dict(zip(cols, ln.split("\t"))) for ln in lines[1:] if ln]


def write_tsv(path: Path, cols: list[str], rows: list[dict]) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\t".join(cols) + "\n")
        for r in rows:
            f.write("\t".join(" ".join(str(r.get(c, "")).split()) for c in cols) + "\n")
    tmp.replace(path)


def load_population(out: Path, text_root: Path, jobs: int, rescan: bool) -> list[dict]:
    cache = out / "population.tsv"
    if cache.exists() and not rescan:
        rows = read_tsv(cache)
        for r in rows:
            r["score"], r["pages"], r["chars"] = int(r["score"]), int(r["pages"]), int(r["chars"])
        return rows
    files = sorted(str(p) for p in text_root.glob("*/*.txt"))
    t0 = time.time()
    with Pool(jobs) as pool:
        rows = pool.map(describe, files, chunksize=32)
    print(f"사이드카 {len(rows):,}건 훑음 ({time.time() - t0:.0f}s)", file=sys.stderr)
    write_tsv(cache, POP_COLS, rows)
    return rows


def write_batches(out: Path, text_root: Path, key_rows: list[dict], new_rows: list[dict]) -> None:
    """새로 뽑힌 문서의 발췌를 묶음 파일로 쓰고, 열쇠에 발췌 위치를 적는다."""
    (out / "excerpts").mkdir(parents=True, exist_ok=True)
    by_batch = defaultdict(list)
    for r in new_rows:
        by_batch[r["batch"]].append(r)
    for batch, rows in by_batch.items():
        parts = [f"# 묶음 {batch} — 일련번호와 글만. 점수·엔진·경로는 sample_key.tsv 에.\n"]
        for r in rows:
            p = text_root / r["drive_id"][:2] / f"{r['drive_id']}.txt"
            _h, body = qm.split_sidecar(p.read_text(encoding="utf-8", errors="replace"))
            ex = excerpts(body)
            r["where_a"] = ex[0][0]
            r["where_b"] = ex[1][0] if len(ex) > 1 else ""
            for tag, (_where, text) in zip("ab", ex):
                parts.append(f"## {r['serial']}-{tag}\n{clean(text)}\n")
        (out / "excerpts" / f"batch_{batch}.md").write_text("\n".join(parts), encoding="utf-8")
    write_tsv(out / "sample_key.tsv", KEY_COLS, key_rows)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--n", type=int, help="표본 크기 (누적)")
    ap.add_argument("--floor", type=int, help="층마다 먼저 주는 건수 (기본: n<100 이면 1, 아니면 4)")
    ap.add_argument("--rejudge", type=int, help="이미 뽑은 문서 N건을 새 번호(X…)로 다시 낸다")
    ap.add_argument("--jobs", type=int, default=8)
    ap.add_argument("--rescan", action="store_true", help="population.tsv 를 다시 만든다")
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--text-root", type=Path, default=TEXT_ROOT)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    key_rows = read_tsv(args.out / "sample_key.tsv")
    if args.rejudge:
        seen = [r for r in key_rows if r["serial"].startswith("R")]
        again = sorted(seen, key=lambda r: rank(r["drive_id"], "again"))[:args.rejudge]
        batch = f"X{1 + sum(1 for r in key_rows if r['serial'].startswith('X')) // BATCH:02d}"
        new = [dict(r, serial=f"X{i:03d}", stage="rejudge", batch=batch)
               for i, r in enumerate(again, 1 + sum(1 for r in key_rows if r["serial"].startswith("X")))]
        write_batches(args.out, args.text_root, key_rows + new, new)
        print(f"다시 볼 {len(new)}건 → excerpts/batch_{batch}.md")
        return

    population = load_population(args.out, args.text_root, args.jobs, args.rescan)
    n = args.n or 60
    chosen = pick(population, n, args.floor or (1 if n < 100 else 4))
    have = {r["drive_id"] for r in key_rows}
    fresh = sorted((r for r in chosen if r["drive_id"] not in have),
                   key=lambda r: rank(r["drive_id"], "order"))      # 층이 순서로 드러나지 않게 섞는다
    start = len([r for r in key_rows if r["serial"].startswith("R")])
    stage = "pilot" if not key_rows else f"main{n}"
    new = []
    for i, r in enumerate(fresh):
        k = start + i
        new.append(dict(r, serial=f"R{k + 1:03d}", stage=stage, batch=f"{k // BATCH + 1:02d}"))
    write_batches(args.out, args.text_root, key_rows + new, new)

    sizes = Counter((r["engine"], r["script"], r["band"]) for r in population)
    got = Counter((r["engine"], r["script"], r["band"]) for r in key_rows + new)
    print(f"모집단 {len(population):,}건, 표본 누적 {len(key_rows) + len(new)}건 (이번에 {len(new)}건)")
    print("층(엔진·문자·점수대)        모집단   표본")
    for s in sorted(sizes, key=lambda s: -sizes[s]):
        print(f"  {'·'.join(s):<24} {sizes[s]:>7,} {got.get(s, 0):>5}")


if __name__ == "__main__":
    main()
