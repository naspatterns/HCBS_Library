#!/usr/bin/env python3
"""본문 기반 주제 태그: 별칭 사전(data/authority/aliases.tsv) × OCR 사이드카.

사이드카(data/ocr_text/)를 **읽기만** 하면서 별칭 줄마다 본문에 몇 번 나오는지 센다.

  data/doc_topic_counts.tsv   문서 × 별칭 줄의 출현 횟수 (FLOOR 회 이상, git 제외)
                              + 문서의 OCR 엔진·기계 점수
  data/doc_topics.tsv         문턱을 넘긴 주제만 (git 포함 — Drive 없이도
                              `build_index.py --derived-only` 로 카탈로그에 반영)

    python indexer/build_topics.py                 # 전체 훑기 (몇 분)
    python indexer/build_topics.py --limit 300     # 표본으로 시간 재기
    python indexer/build_topics.py --select-only   # 훑지 않고 문턱만 다시 적용

OCR 이 나쁜 문서도 기본으로는 태그 대상이다. 2026-12 에 300건을 읽고 판정한 결과와 맞춰 보니
본문이 잡음인 문서에서도 괄호·각주의 로마자 인명·서명은 살아남아, 태그가 틀리기보다 빠질 뿐이었다.
`--quality-filter` 를 주면 SKIP_STRATA 구간의 문서를 뺀다 (비교용).

별칭 줄은 번호가 아니라 **대표 표기(줄의 첫 표기)** 로 적는다: 줄을 끼워 넣어도 안 깨진다.
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from collections import Counter
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quality_metrics as qm  # noqa: E402
import search_keys  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TEXT_ROOT = ROOT / "data" / "ocr_text"
ALIASES = ROOT / "data" / "authority" / "aliases.tsv"
COUNTS_OUT = ROOT / "data" / "doc_topic_counts.tsv"
TOPICS_OUT = ROOT / "data" / "doc_topics.tsv"

FLOOR = 3            # 이보다 적게 나온 것은 적어 두지도 않는다
MIN_COUNT = 20       # 주제로 삼는 문턱: 이만큼 나오거나,
MIN_PER_PAGE = 0.3   # 쪽당 이만큼 (짧은 논문), 단 MIN_SHORT 회 이상
MIN_SHORT = 6
BROAD_FACTOR = 3     # 학파·개념 줄은 문턱을 이만큼 높인다
MAX_TOPICS = 12      # 문서당
BROAD_SHARE = 0.25   # 안전망: 전체 문서의 이 비율 넘게 주제로 붙는 줄은 쓰지 않는다
# (엔진, 점수대): --quality-filter 를 줬을 때 태그를 붙이지 않는 구간.
#   Tesseract 60~79점 — 세로쓰기 일본어가 로마자 잡음으로 바뀐 문서가 대부분
#   PDF 내장 글자 80점 미만 — 한 줄 한 글자로 풀린 세로쓰기, 글꼴 대응이 깨진 티벳·데바나가리
SKIP_STRATA = frozenset({("tess", "mid"), ("pdf", "lo"), ("pdf", "mid")})

_WORD_RE = re.compile(r"[a-z0-9]+")
_ASCII_FORM_RE = re.compile(r"[a-z0-9 ]+")
_SPACE_RE = re.compile(r"\s+")


def compile_groups(aliases):
    """[(kind, forms)] → 줄마다 (대표 표기, kind, 한 낱말 표기들, 여러 낱말 표기들, CJK 표기들).

    로마자는 느슨한 표기(`loose_latin`)로 맞춘다 — shankara = śaṅkara = sankara.
    한 글자 한자·3글자 이하 약어(`is_trigger_only`)와 한글 독음 자동 생성분은 세지 않는다
    (용수 = 用水 같은 동음이의어가 본문에는 흔하다).
    """
    out = []
    for kind, forms in aliases:
        single, multi, cjk = set(), set(), set()
        for form in forms:
            f = search_keys.fold_text(form)
            if not f or search_keys.is_trigger_only(f):
                continue
            if _ASCII_FORM_RE.fullmatch(f):
                loose = search_keys.loose_latin(f)
                (multi if " " in loose else single).add(loose)
            else:
                cjk.add(f.replace(" ", ""))
        # 다른 표기에 통째로 들어 있는 표기는 두 번 세지 않게 뺀다 (中論 ⊂ 中論頌).
        cjk = {c for c in cjk if len(c) >= 2}
        out.append((forms[0], kind, sorted(single), sorted(multi), sorted(cjk, key=len)))
    return out


def count_topics(text: str, groups) -> dict[int, int]:
    """본문 한 건 → {줄 번호(0부터): 출현 횟수}."""
    folded = search_keys.fold_text(text)
    words = _WORD_RE.findall(folded)
    strict = Counter(words)
    loose: Counter = Counter()
    loose_of = {}
    for w, n in strict.items():
        lw = search_keys.loose_latin(w) if w.isalpha() else w
        loose_of[w] = lw
        loose[lw] += n
    joined = None            # 여러 낱말 표기를 찾을 때만 만든다
    packed = None            # 공백을 없앤 본문 (CJK 표기용)
    chars = None
    out: dict[int, int] = {}
    for gi, (_rep, _kind, single, multi, cjk) in enumerate(groups):
        n = 0
        for f in single:
            n += loose.get(f, 0)
        for f in multi:
            parts = f.split(" ")
            if all(p in loose for p in parts):
                if joined is None:
                    joined = " " + " ".join(loose_of[w] for w in words) + " "
                n += joined.count(" " + f + " ")
        if cjk:
            if chars is None:
                packed = _SPACE_RE.sub("", folded)
                chars = set(packed)
            counted: list[str] = []
            for f in cjk:
                if not all(ch in chars for ch in f):
                    continue
                c = packed.count(f)
                if c:
                    # 짧은 표기가 이미 센 긴 표기 안에 든 만큼은 빼지 않는다:
                    # 짧은 것을 먼저 세고, 그것을 품은 긴 표기는 건너뛴다.
                    if any(s in f for s in counted):
                        continue
                    counted.append(f)
                    n += c
        if n >= FLOOR:
            out[gi] = n
    return out


def low_quality(engine: str, score: int) -> bool:
    return (engine, qm.band_of(score)) in SKIP_STRATA


def read_sidecar(path: Path) -> tuple[int, str, str, int]:
    """→ (쪽수, 머리말을 뗀 본문, 엔진 tess/vision/pdf, 기계 점수)."""
    header, body = qm.split_sidecar(path.read_text(encoding="utf-8", errors="replace"))
    try:
        pages = int(header.get("pages") or 0)
    except ValueError:
        pages = 0
    score = qm.quality_score(qm.compute_metrics(body, pages))
    return pages, body, qm.engine_class(header.get("engine", "")), score


_GROUPS = None


def _init(groups):
    global _GROUPS
    _GROUPS = groups


def _work(path_str: str):
    p = Path(path_str)
    try:
        pages, body, engine, score = read_sidecar(p)
    except OSError as e:
        return p.stem, 0, None, str(e), "", 0
    return p.stem, pages, count_topics(body, _GROUPS), "", engine, score


def select_topics(rows, groups, total_docs: int, skip=frozenset()):
    """rows: [(drive_id, pages, {gi: n})] → [(drive_id, 대표 표기, n)] 문턱 적용.

    skip 에 든 문서(OCR 이 나쁜 구간)는 없는 셈 친다: 태그도 없고 넓은 줄 계산에도 안 든다.
    total_docs 는 skip 을 뺀 문서 수여야 한다.
    """
    rows = [r for r in rows if r[0] not in skip]
    def passes(gi, n, pages):
        k = BROAD_FACTOR if groups[gi][1] == "학파·개념" else 1
        dense = pages > 0 and n >= MIN_SHORT * k and n / pages >= MIN_PER_PAGE * k
        return n >= MIN_COUNT * k or dense

    # 문턱을 넘긴 문서가 전체의 BROAD_SHARE 를 넘는 줄(Yoga, Tibetan …)은 가려내는 힘이 없다.
    reach = Counter(gi for _d, pages, counts in rows
                    for gi, n in counts.items() if passes(gi, n, pages))
    broad = {gi for gi, n in reach.items() if n > total_docs * BROAD_SHARE}
    out = []
    for drive_id, pages, counts in rows:
        picked = sorted(((n, gi) for gi, n in counts.items()
                         if gi not in broad and passes(gi, n, pages)), reverse=True)
        for n, gi in picked[:MAX_TOPICS]:
            out.append((drive_id, groups[gi][0], n))
    return out, broad


def write_tsv(path: Path, header: str, rows) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(header + "\n")
        for r in rows:
            f.write("\t".join(str(c) for c in r) + "\n")
    tmp.replace(path)


def load_counts(path: Path, groups):
    """→ (rows, {drive_id: (엔진, 점수)}). 엔진·점수 열이 없는 옛 파일이면 품질은 빈 dict."""
    idx = {g[0]: i for i, g in enumerate(groups)}
    by_doc: dict[str, tuple[int, dict]] = {}
    quality: dict[str, tuple[str, int]] = {}
    with open(path, encoding="utf-8") as f:
        next(f)
        for line in f:
            d, pages, rep, n, *rest = line.rstrip("\n").split("\t")
            gi = idx.get(rep)
            ent = by_doc.setdefault(d, (int(pages), {}))
            if gi is not None:
                ent[1][gi] = int(n)
            if len(rest) >= 2:
                quality[d] = (rest[0], int(rest[1]))
    return [(d, p, c) for d, (p, c) in by_doc.items()], quality


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--limit", type=int, help="앞에서 N건만 (시간 재기)")
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--select-only", action="store_true",
                    help="doc_topic_counts.tsv 에서 문턱만 다시 적용")
    ap.add_argument("--no-write", action="store_true", help="파일을 쓰지 않고 요약만")
    ap.add_argument("--quality-filter", action="store_true",
                    help="OCR 이 나쁜 구간(SKIP_STRATA)의 문서를 태그 대상에서 뺀다 (비교용)")
    args = ap.parse_args()

    aliases = search_keys.load_aliases(ALIASES)
    for head in search_keys.duplicate_heads(aliases):
        print(f"[warn] aliases.tsv: 첫 표기 '{head}' 가 두 줄에 있다 — 태그는 뒤의 줄에만 붙는다",
              file=sys.stderr)
    groups = compile_groups(aliases)
    t0 = time.time()
    if args.select_only:
        rows, quality = load_counts(COUNTS_OUT, groups)
        if not quality and args.quality_filter:
            sys.exit("doc_topic_counts.tsv 에 엔진·점수 열이 없다 (옛 파일). 전체 훑기를 다시 돌릴 것.")
    else:
        files = sorted(str(p) for p in TEXT_ROOT.glob("*/*.txt"))
        if args.limit:
            step = max(1, len(files) // args.limit)
            files = files[::step][:args.limit]
        rows, quality, errors = [], {}, 0
        with Pool(args.jobs, initializer=_init, initargs=(groups,)) as pool:
            for i, (d, pages, counts, err, engine, score) in enumerate(
                    pool.imap_unordered(_work, files, chunksize=16), 1):
                if counts is None:
                    errors += 1
                    print(f"[error] {d}: {err}", file=sys.stderr)
                    continue
                rows.append((d, pages, counts))
                quality[d] = (engine, score)
                if i % 2000 == 0:
                    print(f"  {i:,}/{len(files):,}  {time.time() - t0:.0f}s", file=sys.stderr)
        rows.sort()
        print(f"훑음 {len(rows):,}건, 오류 {errors}, {time.time() - t0:.1f}s")
        if not args.no_write:
            write_tsv(COUNTS_OUT, "drive_id\tpages\ttopic\tcount\tengine\tscore",
                      # 아무 줄도 FLOOR 를 못 넘긴 문서도 한 줄 남긴다 (--select-only 의 분모가 같도록).
                      ((d, p, rep, n, *quality[d]) for d, p, c in rows
                       for rep, n in ([(groups[gi][0], n) for gi, n in
                                       sorted(c.items(), key=lambda x: -x[1])] or [("", 0)])))

    skip = frozenset() if not args.quality_filter else frozenset(
        d for d, (engine, score) in quality.items() if low_quality(engine, score))
    total = len(rows) - sum(1 for r in rows if r[0] in skip)
    print(f"OCR 품질 구간으로 제외 {len(rows) - total:,}건, 태그 대상 {total:,}건")
    topics, broad = select_topics(rows, groups, total, skip)
    docs = len({t[0] for t in topics})
    print(f"주제 태그 {len(topics):,}개, 문서 {docs:,}건 (문서당 평균 "
          f"{len(topics) / max(docs, 1):.1f}개)")
    print("너무 넓어 제외한 줄:", ", ".join(groups[gi][0] for gi in sorted(broad)) or "없음")
    per = Counter(t[1] for t in topics)
    print("많이 붙은 주제:", ", ".join(f"{k} {v}" for k, v in per.most_common(15)))
    if not args.no_write:
        write_tsv(TOPICS_OUT, "drive_id\ttopic\tcount", topics)
        print(f"→ {TOPICS_OUT.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
