"""OCR 품질 검사 도구: 표본 뽑기(tools/ocr_review_sample.py)와 집계(tools/ocr_review_report.py)."""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools"))

import ocr_review_report as report  # noqa: E402
import ocr_review_sample as sample  # noqa: E402


def _population():
    rows = []
    for engine, script, band, n in (("tess", "latin", "hi", 600), ("tess", "latin", "mid", 300),
                                    ("vision", "kana", "lo", 80), ("pdf", "deva", "lo", 2),
                                    ("pdf", "other", "hi", 1)):
        for i in range(n):
            rows.append({"drive_id": f"{engine}-{script}-{band}-{i}", "engine": engine, "script": script,
                         "band": band, "score": 70, "pages": 10, "chars": 5000,
                         "dup_key": f"{engine}{script}{band}{i}.pdf|1", "relpath": "x"})
    # 같은 파일이 다른 폴더에 한 번 더 있다.
    rows.append(dict(rows[0], drive_id="copy-of-first"))
    return rows


def test_allocation_gives_every_stratum_a_floor_then_follows_size():
    sizes = {"big": 600, "mid": 300, "small": 80, "tiny": 2, "one": 1}
    got = sample.allocate(sizes, 60, 2)
    assert sum(got.values()) == 60
    assert got["tiny"] == 2 and got["one"] == 1            # 층보다 많이 뽑지 않는다
    assert got["big"] > got["mid"] > got["small"] >= 2
    # 층이 표본보다 많으면 큰 층부터.
    assert sample.allocate({"a": 9, "b": 5, "c": 1}, 2, 1) == {"a": 1, "b": 1, "c": 0}
    # 모집단보다 큰 표본은 전부.
    assert sample.allocate({"a": 3, "b": 1}, 10, 1) == {"a": 3, "b": 1}


def test_sample_is_reproducible_nested_and_skips_copies():
    pop = _population()
    small = {r["drive_id"] for r in sample.pick(pop, 20, 1)}
    again = {r["drive_id"] for r in sample.pick(list(reversed(pop)), 20, 1)}
    large = {r["drive_id"] for r in sample.pick(pop, 100, 4)}
    assert small == again and len(small) == 20
    assert small <= large and len(large) == 100            # 시범 표본은 본조사에 그대로 들어 있다
    everything = sample.pick(pop, 10 ** 6, 1)
    assert len(everything) == len(pop) - 1                 # 복사본은 하나만
    assert len({r["dup_key"] for r in everything}) == len(everything)


def test_excerpts_start_on_a_page_and_skip_blank_pages():
    pages = [f"쪽{i} " + ("가나다라 " * 200) for i in range(1, 9)]
    pages[2] = "(도판)"                                     # 8쪽의 1/4 지점 = 3쪽: 글이 없어 다음 쪽으로
    got = sample.excerpts("\f".join(pages))
    assert [w for w, _ in got] == ["page 4/8", "page 7/8"]
    assert got[0][1].startswith("쪽4 ") and got[1][1].startswith("쪽7 ")
    assert all(len(t) <= sample.EXCERPT_CHARS for _, t in got)
    assert sample.excerpts("  \n\f ") == [("empty", "")]
    assert sample.excerpts("짧은 글") == [("all", "짧은 글")]
    one_page = "\n".join(f"줄 {i} " + "x" * 60 for i in range(100))
    got = sample.excerpts(one_page)
    assert len(got) == 2 and all(t.startswith("줄 ") for _, t in got)   # 쪽 구분이 없으면 줄 첫머리에서


def _sidecar(root: Path, drive_id: str, engine: str, body: str) -> None:
    d = root / drive_id[:2]
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{drive_id}.txt").write_text(
        f"# drive_id: {drive_id}\n# relpath: Lib/secret-folder/{drive_id}.pdf\n# filename: {drive_id}.pdf\n"
        f"# size_bytes: {len(body)}\n# pages: 4\n# engine: {engine}\n# quality_score: 77\n#\n{body}",
        encoding="utf-8")


def test_batches_are_blind_and_the_report_weights_by_stratum(tmp_path, monkeypatch, capsys):
    text_root, out = tmp_path / "ocr_text", tmp_path / "review"
    english = "\f".join("the doctrine of the school is explained in this chapter of the text " * 20
                        for _ in range(4))
    for i in range(6):
        _sidecar(text_root, f"aa-good-{i}", "ocrmypdf-17 / tesseract 5", english)
    _sidecar(text_root, "bb-vision-1", "vision-macos26", "\f".join("これは日本語の本文である。" * 80 for _ in range(4)))
    _sidecar(text_root, "cc-empty-1", "pdfminer-text", "")
    monkeypatch.setattr(sys, "argv", ["x", "--n", "4", "--floor", "1", "--jobs", "1",
                                      "--out", str(out), "--text-root", str(text_root)])
    sample.main()
    key = sample.read_tsv(out / "sample_key.tsv")
    assert len(key) == 4 and {r["engine"] for r in key} == {"tess", "vision", "pdf"}
    batch = (out / "excerpts" / "batch_01.md").read_text(encoding="utf-8")
    for leak in ("secret-folder", "tesseract", "vision", "pdfminer", "quality_score", "aa-good", "77"):
        assert leak not in batch                            # 점수·엔진·경로는 발췌 묶음에 없다
    assert batch.count("## R") == 7                         # 문서 4건 × 2곳, 빈 문서는 1곳

    # 표본을 늘려도 앞서 뽑은 번호는 그대로.
    monkeypatch.setattr(sys, "argv", ["x", "--n", "6", "--floor", "1", "--jobs", "1",
                                      "--out", str(out), "--text-root", str(text_root)])
    sample.main()
    key2 = sample.read_tsv(out / "sample_key.tsv")
    assert [r["serial"] for r in key2] == [f"R{i:03d}" for i in range(1, 7)]
    assert [r["drive_id"] for r in key2[:4]] == [r["drive_id"] for r in key]

    # 판정: Tesseract 문서는 모두 B, Vision 은 C, 빈 문서는 D.
    grade = {"tess": "B", "vision": "C", "pdf": "D"}
    lines = ["serial\tpart\tgrade\terr\tfail\ttag\tsearch\tread\tunsure\tnote"]
    for r in key2:
        g = grade[r["engine"]]
        ok = "y" if g == "B" else "n"
        lines.append(f"{r['serial']}\ta\tA\t1\t\ty\ty\ty\t\t")
        lines.append(f"{r['serial']}\tb\t{g}\t2\t{'order' if g == 'C' else ''}\t{ok}\t{ok}\t{ok}\t\t")
    (out / "verdicts.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    docs, sizes = report.load(out)
    assert sum(sizes.values()) == 8 and len(docs) == 6
    assert {d["grade"] for d in docs if d["engine"] == "tess"} == {"B"}   # 낮은 쪽 발췌가 문서 등급
    assert abs(sum(d["weight"] for d in docs) - 8) < 1e-9                 # 가중치의 합 = 모집단
    p, err = report.share(docs, lambda d: d["grade"] in "AB")
    assert abs(p - 6 / 8) < 1e-9 and 0 < err < 1
    text = report.report(out)
    assert "| 전체 | 8 | 6 |" in text and "세로쓰기·단 뒤섞임" in text

    # 가린 재판정: 새 번호(X…)는 추정치에 들어가지 않고, 처음 판정과의 일치만 센다.
    monkeypatch.setattr(sys, "argv", ["x", "--rejudge", "2", "--out", str(out), "--text-root", str(text_root)])
    sample.main()
    again = [r for r in sample.read_tsv(out / "sample_key.tsv") if r["serial"].startswith("X")]
    assert len(again) == 2 and "## X001-a" in (out / "excerpts" / "batch_X01.md").read_text(encoding="utf-8")
    with open(out / "verdicts.tsv", "a", encoding="utf-8") as f:
        f.write("X001\ta\tA\t1\t\ty\ty\ty\t\t\nX002\ta\tD\t4\tempty\tn\tn\tn\t\t\n")
    assert len(report.load(out)[0]) == 6
    pairs = report.rejudged(out)
    assert len(pairs) == 2 and "다시 판정했을 때의 일치" in report.report(out)
