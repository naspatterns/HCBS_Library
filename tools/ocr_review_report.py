#!/usr/bin/env python3
"""읽고 판정한 결과(verdicts.tsv)를 층 크기로 가중해 전체 사이드카의 추정치로 바꾼다.

    python tools/ocr_review_report.py            # 요약을 출력하고 TEXT_REVIEW_REPORT.md 를 쓴다

입력은 tools/ocr_review_sample.py 가 만든 data/quality/text_review/ 의 파일들:
    population.tsv   전체 사이드카의 층
    sample_key.tsv   일련번호 ↔ 문서
    verdicts.tsv     serial, part, grade(A~D), err(1~4), fail, tag, search, read(y/p/n), unsure, note

문서 등급은 두 발췌 가운데 낮은 쪽. 표본 문서 한 건은 (층의 문서 수 ÷ 그 층에서 본 건수)만큼의
문서를 대표한다. 오차는 가중 표본의 유효 크기로 어림한 95% 범위다.
"""
from __future__ import annotations

import argparse
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ocr_review_sample import OUT, read_tsv  # noqa: E402

GRADES = "ABCD"
YPN = {"y": 1.0, "p": 0.5, "n": 0.0}
ENGINE = {"tess": "Tesseract", "vision": "Apple Vision", "pdf": "PDF 내장 글자"}
SCRIPT = {"latin": "로마자", "kana": "일본어", "deva": "데바나가리", "han": "한자",
          "hangul": "한글", "other": "티벳·기타"}
FAIL = {"dia": "발음부호 손실·치환", "indic": "데바나가리·티벳 깨짐", "cjk": "가나·한자·한글 오인식",
        "order": "세로쓰기·단 뒤섞임", "space": "글자 사이 공백", "script": "다른 문자로 오인식",
        "noise": "구두점·조판 잡음", "empty": "빈 본문"}


def judge(vs: list[dict]) -> dict:
    """발췌별 판정 줄들 → 문서 판정 (등급·쓰임은 낮은 쪽, 깨진 방식은 합침)."""
    d = {"grade": max((v["grade"] for v in vs), key=GRADES.index),
         "fails": {f for v in vs for f in v["fail"].split(",") if f},
         "unsure": any(v["unsure"] for v in vs)}
    for use in ("tag", "search", "read"):
        d[use] = min(YPN[v[use]] for v in vs)
    return d


def rejudged(out: Path) -> list[tuple[dict, dict]]:
    """가린 채 다시 판정한 문서(X…)와 처음 판정(R…)의 짝."""
    key = read_tsv(out / "sample_key.tsv")
    first = {r["drive_id"]: r["serial"] for r in key if r["serial"].startswith("R")}
    parts = defaultdict(list)
    for v in read_tsv(out / "verdicts.tsv"):
        parts[v["serial"]].append(v)
    return [(judge(parts[first[r["drive_id"]]]), judge(parts[r["serial"]]))
            for r in key if r["serial"].startswith("X")
            and r["serial"] in parts and first.get(r["drive_id"]) in parts]


def load(out: Path) -> tuple[list[dict], Counter]:
    """→ (판정된 문서들, 층 크기). 문서: 열쇠의 값 + grade, usable 3종, fails, weight."""
    sizes = Counter((r["engine"], r["script"], r["band"]) for r in read_tsv(out / "population.tsv"))
    key = {r["serial"]: r for r in read_tsv(out / "sample_key.tsv")}
    parts = defaultdict(list)
    for v in read_tsv(out / "verdicts.tsv"):
        if v["serial"].startswith("R"):
            parts[v["serial"]].append(v)
    docs = [dict(key[serial], score=int(key[serial]["score"]), **judge(vs))
            for serial, vs in sorted(parts.items())]
    seen = Counter((d["engine"], d["script"], d["band"]) for d in docs)
    for d in docs:
        s = (d["engine"], d["script"], d["band"])
        d["weight"] = sizes[s] / seen[s]
    return docs, sizes


def share(docs: list[dict], test) -> tuple[float, float]:
    """가중 비율과 95% 오차(±). 유효 표본 크기 = (Σw)² / Σw²."""
    w = sum(d["weight"] for d in docs)
    if not w:
        return 0.0, 0.0
    p = sum(d["weight"] for d in docs if test(d)) / w
    n_eff = w * w / sum(d["weight"] ** 2 for d in docs)
    return p, 1.96 * math.sqrt(max(p * (1 - p), 0.25 / (n_eff + 1)) / n_eff)


def pct(p: float, e: float | None = None) -> str:
    return f"{p * 100:.0f}%" + (f" ±{e * 100:.0f}" if e is not None else "")


def table(header: list[str], rows: list[list]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return out + ["| " + " | ".join(str(c) for c in r) + " |" for r in rows] + [""]


def grade_row(label: str, docs: list[dict], population: int) -> list:
    cells = [label, f"{population:,}", len(docs)]
    for g in GRADES:
        cells.append(pct(share(docs, lambda d, g=g: d["grade"] == g)[0]))
    cells.append(pct(*share(docs, lambda d: d["grade"] in "AB")))
    return cells


def report(out: Path) -> str:
    docs, sizes = load(out)
    total = sum(sizes.values())
    covered = sum(n for s, n in sizes.items() if any((d["engine"], d["script"], d["band"]) == s for d in docs))
    L = ["# OCR 사이드카 품질 — 읽고 판정한 결과", "",
         f"- 판정한 문서 {len(docs)}건 (문서마다 발췌 2곳 × 약 800자), 사이드카 전체 {total:,}건.",
         f"- 표본이 닿은 층이 전체의 {covered / total * 100:.1f}%를 덮는다. 수치는 층 크기로 가중한 추정이고 ±는 95% 범위(%p)다.",
         "- 등급: A 거의 정확 · B 오류가 있지만 낱말 대부분 식별 · C 절반쯤 깨짐 · D 쓸 수 없음. 문서 등급은 두 발췌 중 낮은 쪽.",
         "- **한계**: 글자만 읽었다. 그럴듯하게 틀린 글자, 빠진 줄·쪽은 잡지 못하므로 실제보다 후할 수 있다.", ""]

    L += ["## 전체 추정", ""]
    L += table(["쓰임", "쓸 만한 문서 비율", "부분적으로만", "못 씀"], [
        [name, pct(*share(docs, lambda d, u=u: d[u] == 1.0)),
         pct(share(docs, lambda d, u=u: d[u] == 0.5)[0]),
         pct(share(docs, lambda d, u=u: d[u] == 0.0)[0])]
        for name, u in (("읽기·인용", "read"), ("본문 검색", "search"), ("이름 세기(주제 태그)", "tag"))])
    L += table(["", "모집단", "표본", "A", "B", "C", "D", "B 이상"], [grade_row("전체", docs, total)])

    for title, field, names in (("엔진별", "engine", ENGINE), ("주된 문자별", "script", SCRIPT)):
        L += [f"## {title}", ""]
        rows = []
        for k, name in names.items():
            sub = [d for d in docs if d[field] == k]
            if sub:
                rows.append(grade_row(name, sub, sum(n for s, n in sizes.items()
                                                     if s[("engine", "script").index(field)] == k)))
        L += table([title[:-1], "모집단", "표본", "A", "B", "C", "D", "B 이상"], rows)

    L += ["## 엔진 × 문자 (표본 2건 이상인 칸)", ""]
    rows = []
    cells = defaultdict(list)
    for d in docs:
        cells[(d["engine"], d["script"])].append(d)
    for (e, s), sub in sorted(cells.items(), key=lambda kv: -sum(d["weight"] for d in kv[1])):
        if len(sub) >= 2:
            pop = sum(n for st, n in sizes.items() if st[:2] == (e, s))
            rows.append([f"{ENGINE[e]} · {SCRIPT[s]}", f"{pop:,}", len(sub),
                         " ".join(sorted(d["grade"] for d in sub)),
                         pct(share(sub, lambda d: d["grade"] in "AB")[0])])
    L += table(["층", "모집단", "표본", "등급들", "B 이상"], rows)

    L += ["## 기계 점수는 실제 품질을 맞히는가", ""]
    rows = []
    for name, lo, hi in (("60 미만", 0, 60), ("60~79", 60, 80), ("80 이상", 80, 101)):
        sub = [d for d in docs if lo <= d["score"] < hi]
        if sub:
            rows.append(grade_row(name, sub, sum(n for s, n in sizes.items() if s[2] == ("lo", "mid", "hi")[
                (0, 60, 80).index(lo)])))
    L += table(["기계 점수", "모집단", "표본", "A", "B", "C", "D", "B 이상"], rows)
    rows = []
    for cut in (50, 60, 70, 80, 90):
        above = [d for d in docs if d["score"] >= cut]
        below = [d for d in docs if d["score"] < cut]
        if above and below:
            ok = lambda d: d["grade"] in "AB"                                    # noqa: E731
            w = sum(d["weight"] for d in docs)
            agree = (sum(d["weight"] for d in above if ok(d)) +
                     sum(d["weight"] for d in below if not ok(d))) / w
            rows.append([f"{cut}점", pct(share(above, ok)[0]), pct(share(below, ok)[0]),
                         pct(sum(d["weight"] for d in above) / w), pct(agree)])
    L += table(["문턱", "문턱 이상 중 B 이상", "문턱 미만 중 B 이상", "문턱 이상의 비중", "판정과 일치"], rows)

    L += ["## 깨지는 방식 (문서 비율, 여러 개 해당 가능)", ""]
    L += table(["방식", "전체"] + list(ENGINE.values()), [
        [name, pct(share(docs, lambda d, f=f: f in d["fails"])[0])] +
        [pct(share([d for d in docs if d["engine"] == e], lambda d, f=f: f in d["fails"])[0])
         for e in ENGINE]
        for f, name in FAIL.items()])
    unsure = sum(1 for d in docs if d["unsure"])
    L += [f"원문 대조 없이는 판단이 불확실하다고 표시한 문서: {unsure}건 (주로 데바나가리).", ""]

    pairs = rejudged(out)
    if pairs:
        n = len(pairs)
        step = [abs(GRADES.index(a["grade"]) - GRADES.index(b["grade"])) for a, b in pairs]
        L += ["## 다시 판정했을 때의 일치 (번호를 바꿔 가린 채 다시 읽음)", ""]
        L += table(["항목", f"같은 판정 ({n}건 중)"], [
            ["등급이 똑같음", sum(1 for x in step if x == 0)],
            ["등급이 한 칸 이내", sum(1 for x in step if x <= 1)],
            ["B 이상 여부가 같음", sum(1 for a, b in pairs if (a["grade"] in "AB") == (b["grade"] in "AB"))],
        ] + [[f"{name} 쓰임이 같음", sum(1 for a, b in pairs if a[u] == b[u])]
             for name, u in (("읽기", "read"), ("검색", "search"), ("주제 태그", "tag"))])
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()
    text = report(args.out)
    (args.out / "TEXT_REVIEW_REPORT.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
