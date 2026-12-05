#!/usr/bin/env python3
"""doctor.py — 재색인 전 점검 (읽기 전용; 아무것도 바꾸지 않는다).

Drive 폴더나 프로젝트 폴더를 정리한 뒤, 색인을 돌리기 전에 Mac에서 실행한다.

  python tools/doctor.py                    # 기본 점검 (빠름)
  python tools/doctor.py --count            # include 폴더별 PDF 수·확장자 분포까지
  python tools/doctor.py --scan "폴더/경로"  # 특정 폴더를 추가로 세어 본다 (drive_root 기준)
  python tools/doctor.py --depth 3          # 폴더 목록을 3단계까지 표시

끝에 ❌(색인 전에 반드시 고칠 것)와 ⚠️(확인할 것)를 모아 보여 준다.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CONFIG = REPO / "indexer" / "config.yaml"
CATALOG = REPO / "data" / "catalog.sqlite"
SEARCH = REPO / "data" / "search.sqlite"
OCR_TEXT = REPO / "data" / "ocr_text"
OCR_TSV = REPO / "data" / "ocr_index.tsv"
REOCR_QUEUE = REPO / "data" / "quality" / "reocr_queue.tsv"
QUALITY_REPORT = REPO / "data" / "quality" / "QUALITY_AUDIT_REPORT.md"

errors: list[str] = []
warnings: list[str] = []


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")


def head(title: str) -> None:
    print(f"\n── {title} " + "─" * max(0, 60 - len(title)))


def err(msg: str) -> None:
    errors.append(msg)
    print(f"  ❌ {msg}")


def warn(msg: str) -> None:
    warnings.append(msg)
    print(f"  ⚠️  {msg}")


def ok(msg: str) -> None:
    print(f"  ✓ {msg}")


def run(cmd: list[str], timeout: int = 10) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return out.stdout.strip()
    except Exception:
        return ""


# ---------------------------------------------------------------- 프로젝트

def check_project() -> None:
    head("프로젝트")
    print(f"  위치: {REPO}")
    branch = run(["git", "-C", str(REPO), "rev-parse", "--abbrev-ref", "HEAD"])
    commit = run(["git", "-C", str(REPO), "log", "-1", "--format=%h %ad %s", "--date=short"])
    print(f"  git: {branch or '?'} @ {commit or '?'}")
    dirty = run(["git", "-C", str(REPO), "status", "--porcelain"])
    if dirty:
        warn(f"커밋되지 않은 변경 {len(dirty.splitlines())}건 (git status 확인)")

    print(f"  python: {sys.version.split()[0]} ({sys.executable})")
    venv_py = REPO / ".venv" / "bin" / "python"
    if not venv_py.exists():
        err(".venv 없음 → python3 -m venv .venv && source .venv/bin/activate && "
            "pip install -r indexer/requirements.txt")
    elif not run([str(venv_py), "-c", "print('ok')"]):
        err(".venv가 깨져 있음 (폴더를 옮기면 절대경로가 어긋난다) → "
            "rm -rf .venv 후 다시 생성")
    elif Path(sys.prefix).resolve() != (REPO / ".venv").resolve():
        warn("지금 .venv 밖의 python으로 실행 중 → source .venv/bin/activate")
    else:
        ok(".venv 정상")

    missing = []
    for mod in ("yaml", "tqdm", "pdfminer", "pypdf", "fastapi", "uvicorn", "google.auth"):
        try:
            __import__(mod)
        except Exception:
            missing.append(mod)
    if missing:
        warn("파이썬 모듈 없음: " + ", ".join(missing) +
             " → pip install -r indexer/requirements.txt")
    else:
        ok("파이썬 모듈 모두 있음")

    tools = {"xattr": "Drive ID 읽기(필수)", "ocrmypdf": "OCR", "tesseract": "OCR",
             "pdftoppm": "재OCR 렌더", "cloudflared": "외부 접속(선택)",
             "tailscale": "외부 접속(선택)"}
    for tool, why in tools.items():
        path = shutil.which(tool)
        if path:
            ok(f"{tool}: {path}")
        elif tool == "xattr":
            err(f"{tool} 없음 — {why}")
        else:
            print(f"  · {tool} 없음 — {why}")
    if not (REPO / "tools" / "visionocr" / "visionocr").exists():
        print("  · tools/visionocr/visionocr 미빌드 — Vision 재OCR에만 필요")


# ---------------------------------------------------------------- 설정·Drive

def load_config():
    head("설정 (indexer/config.yaml)")
    if not CONFIG.exists():
        err("indexer/config.yaml 없음 → cp indexer/config.example.yaml "
            "indexer/config.yaml 후 drive_root·include_folders 수정")
        return None
    try:
        import yaml
        cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    except Exception as e:
        err(f"config.yaml을 읽을 수 없음: {e}")
        return None
    print(f"  drive_root: {cfg.get('drive_root')}")
    return cfg


def list_dirs(root: Path, depth: int, include: set[str], prefix: str = "") -> None:
    try:
        names = sorted(n for n in os.listdir(root)
                       if (root / n).is_dir() and not n.startswith("."))
    except OSError as e:
        print(f"  {prefix}(읽기 실패: {e})")
        return
    for n in names:
        rel = nfc(f"{prefix}{n}")
        mark = "  ← 색인 대상" if rel in include else ""
        print(f"    {'  ' * rel.count('/')}{nfc(n)}/{mark}")
        if depth > 1 and not mark:
            list_dirs(root / n, depth - 1, include, prefix=f"{rel}/")


def count_folder(root: Path) -> tuple[Counter, Counter]:
    """(확장자별 파일 수, 바로 아래 하위 폴더별 PDF 수)"""
    exts: Counter = Counter()
    subs: Counter = Counter()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        rel = Path(dirpath).relative_to(root)
        top = nfc(rel.parts[0]) if rel.parts else "(바로 아래)"
        for fn in filenames:
            if fn.startswith(".") or fn.startswith("~$"):
                continue
            ext = os.path.splitext(fn)[1].lower() or "(없음)"
            exts[ext] += 1
            if ext == ".pdf":
                subs[top] += 1
    return exts, subs


def first_pdf(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            if fn.lower().endswith(".pdf"):
                return Path(dirpath) / fn
    return None


def drive_id_of(path: Path):
    try:
        sys.path.insert(0, str(REPO / "indexer"))
        from build_index import get_drive_file_id  # type: ignore
        return get_drive_file_id(path)
    except Exception:
        return None


def resolved_folders(cfg: dict) -> list:
    """[(drive_root 기준 경로, 화면에 보이는 폴더 이름)] — 인덱서와 같은 규칙."""
    try:
        sys.path.insert(0, str(REPO / "indexer"))
        from build_index import resolve_include_folders  # type: ignore
        return [(nfc(f), nfc(lab)) for f, lab in resolve_include_folders(cfg)]
    except Exception:
        return [(nfc(f), nfc(f)) for f in (cfg.get("include_folders") or [])]


def check_drive(cfg: dict, args) -> None:
    head("Drive 폴더")
    root = Path(cfg.get("drive_root") or "")
    if not cfg.get("drive_root") or not root.is_dir():
        err(f"drive_root가 없음: {root} — Google Drive for Desktop이 실행·마운트됐는지, "
            "경로가 맞는지 확인")
        return
    ok("drive_root 접근 가능")

    lib = str(cfg.get("library_root") or "").strip("/")
    if lib:
        if (root / lib).is_dir():
            ok(f"library_root: {lib}  (바로 아래 폴더를 모두 색인)")
        else:
            err(f"library_root 없음: {lib}  (이름·위치를 바꿨다면 config.yaml 수정)")
    pairs = resolved_folders(cfg)
    include = [f for f, _ in pairs]
    if not include:
        err("색인할 폴더가 없음 — config.yaml에 library_root 또는 include_folders 지정")
    print("\n  색인 대상:")
    for folder in include:
        p = root / folder
        if not p.is_dir():
            err(f"include 폴더 없음: {folder}  (이름·위치를 바꿨다면 config.yaml 수정)")
            continue
        sample = first_pdf(p)
        if sample is None:
            warn(f"{folder}: PDF가 하나도 없음")
            continue
        did = drive_id_of(sample)
        if not did:
            err(f"{folder}: Drive ID(xattr)를 읽지 못함 — 표본 {sample.name}. "
                "ID가 없으면 이동한 파일을 추적할 수 없다")
        else:
            print(f"    ✓ {folder}   (Drive ID 읽기 정상: {did[:8]}…)")

    print(f"\n  drive_root 아래 폴더 ({args.depth}단계):")
    list_dirs(root, args.depth, set(include))

    targets = []
    if args.count:
        targets += [f for f in include if (root / f).is_dir()]
    targets += [nfc(s) for s in (args.scan or [])]
    for folder in targets:
        p = root / folder
        if not p.is_dir():
            err(f"--scan 폴더 없음: {folder}")
            continue
        print(f"\n  [{folder}] 세는 중…", flush=True)
        exts, subs = count_folder(p)
        total = sum(exts.values())
        print(f"    파일 {total:,}개 — " +
              ", ".join(f"{e} {n:,}" for e, n in exts.most_common(8)))
        non_pdf = total - exts.get(".pdf", 0)
        if total and non_pdf / total > 0.2:
            warn(f"{folder}: PDF가 아닌 파일이 {non_pdf:,}개 ({non_pdf * 100 // total}%) — "
                 "config.yaml의 file_extensions에 없는 형식은 묶음 폴더(이미지·음원·웹페이지)로만 색인된다")
        for sub, n in subs.most_common(30):
            print(f"      {n:>6,}  {sub}")


# ---------------------------------------------------------------- 데이터

def check_data(cfg) -> None:
    head("데이터")
    catalog_folders: list[str] = []
    if not CATALOG.exists():
        warn("data/catalog.sqlite 없음 (첫 색인이면 정상)")
    else:
        con = sqlite3.connect(f"file:{CATALOG}?mode=ro", uri=True)
        active, deleted = con.execute(
            "SELECT sum(is_deleted=0), sum(is_deleted=1) FROM documents").fetchone()
        print(f"  catalog.sqlite: 활성 {active or 0:,} / 삭제 표시 {deleted or 0:,}")
        for folder, n in con.execute(
                "SELECT folder, count(*) FROM documents WHERE is_deleted=0 "
                "GROUP BY 1 ORDER BY 2 DESC"):
            catalog_folders.append(nfc(folder))
            print(f"      {n:>6,}  {folder}")
        last = con.execute(
            "SELECT datetime(max(finished_at),'unixepoch','localtime') FROM build_log"
        ).fetchone()[0]
        print(f"  마지막 색인: {last}")
        con.close()

    if cfg:
        include = {lab for _, lab in resolved_folders(cfg)}
        gone = [f for f in catalog_folders if f not in include]
        if gone:
            warn("카탈로그에는 있지만 지금 색인 대상에 없는 폴더 이름: " + ", ".join(gone) +
                 " — 이름을 바꾼 것이면 정상(이동으로 처리됨). "
                 "build_index.py --dry-run 으로 moved/missing 수를 확인")

    if OCR_TEXT.is_dir():
        n = sum(1 for sub in OCR_TEXT.iterdir() if sub.is_dir()
                for f in sub.iterdir() if f.suffix == ".txt")
        ok(f"OCR 사이드카 {n:,}개 (data/ocr_text)")
    else:
        err("data/ocr_text 없음 — OCR 결과가 프로젝트 폴더와 함께 옮겨졌는지 확인. "
            "없으면 본문 검색을 다시 만들 수 없다")

    if OCR_TSV.exists():
        states: Counter = Counter()
        with OCR_TSV.open(encoding="utf-8", errors="replace") as fh:
            cols = fh.readline().rstrip("\n").split("\t")
            idx = cols.index("status") if "status" in cols else -1
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if 0 <= idx < len(parts):
                    states[parts[idx]] += 1
        print("  ocr_index.tsv: " + ", ".join(f"{k} {v:,}" for k, v in states.most_common()))
    else:
        print("  · ocr_index.tsv 없음 (ocr_agent.py --rebuild-tsv 로 재생성 가능)")

    if REOCR_QUEUE.exists():
        states = Counter()
        with REOCR_QUEUE.open(encoding="utf-8", errors="replace") as fh:
            cols = fh.readline().rstrip("\n").split("\t")
            idx = cols.index("state") if "state" in cols else -1
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if 0 <= idx < len(parts):
                    states[parts[idx]] += 1
        print("  재OCR 대기열: " + ", ".join(f"{k} {v:,}" for k, v in states.most_common()))
        if states.get("PENDING"):
            warn(f"재OCR 대기 {states['PENDING']:,}건 남음 (bash run_reocr.sh)")
    else:
        print("  · 재OCR 대기열 없음 (data/quality/reocr_queue.tsv)")
    if QUALITY_REPORT.exists():
        ok(f"품질 보고서 있음: {QUALITY_REPORT.relative_to(REPO)}")

    if SEARCH.exists():
        con = sqlite3.connect(f"file:{SEARCH}?mode=ro", uri=True)
        try:
            n, chars = con.execute(
                "SELECT count(*), coalesce(sum(body_chars),0) FROM docs").fetchone()
            print(f"  search.sqlite: {n:,}건, {chars / 1e8:.1f}억 자, "
                  f"{SEARCH.stat().st_size / 1e9:.1f} GB")
        except sqlite3.Error as e:
            err(f"search.sqlite를 읽을 수 없음: {e}")
        con.close()
    else:
        warn("data/search.sqlite 없음 → python indexer/build_search.py --rebuild")


def check_sqlite() -> None:
    head("SQLite")
    print(f"  버전: {sqlite3.sqlite_version}")
    try:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
        con.execute("CREATE TABLE u (k TEXT PRIMARY KEY, v)")
        con.execute("INSERT INTO u VALUES ('a', 1) ON CONFLICT(k) DO UPDATE SET v = 2")
        ok("FTS5 trigram·UPSERT 지원")
    except sqlite3.Error as e:
        err(f"이 파이썬의 SQLite가 FTS5 trigram을 지원하지 않음 ({e}) — 3.34 이상 필요")


def check_processes() -> None:
    head("실행 중인 프로세스")
    out = run(["pgrep", "-fl", "ocr_agent|reocr_agent|run_ocr|run_reocr|uvicorn|cloudflared"])
    own = {str(os.getpid()), str(os.getppid())}
    lines = [ln for ln in out.splitlines()
             if "doctor.py" not in ln and ln.split(" ", 1)[0] not in own]
    if lines:
        for ln in lines:
            print(f"  {ln[:150]}")
        warn("위 프로세스가 옛 폴더 경로로 떠 있을 수 있음 — 재색인 전에 종료 후 "
             "새 위치에서 다시 시작")
    else:
        print("  (없음)")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--count", action="store_true",
                    help="include 폴더별 PDF 수와 확장자 분포를 센다 (Drive 스트리밍이라 몇 분 걸림)")
    ap.add_argument("--scan", action="append", metavar="FOLDER",
                    help="drive_root 기준 폴더를 추가로 센다 (여러 번 지정 가능)")
    ap.add_argument("--depth", type=int, default=2,
                    help="drive_root 아래 폴더 목록 깊이 (기본 2)")
    args = ap.parse_args()

    print("HCBS Library 점검 — 읽기 전용")
    check_project()
    cfg = load_config()
    if cfg:
        check_drive(cfg, args)
    check_data(cfg)
    check_sqlite()
    check_processes()

    head("요약")
    for e in errors:
        print(f"  ❌ {e}")
    for w in warnings:
        print(f"  ⚠️  {w}")
    if not errors and not warnings:
        print("  문제 없음.")
    if not errors:
        print("\n  다음 단계: python indexer/build_index.py --dry-run")
    else:
        print("\n  ❌ 항목을 먼저 해결한 뒤 다시 실행하세요.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
