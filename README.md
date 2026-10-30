# HCBS Online Library

호남불교문화연구소(HCBS) 공동 자료 검색 시스템.

Google Drive에 보관된 PDF 자료(현재 1TB+ 규모)를 다운로드 없이 메타데이터·전문(全文) 인덱싱하여, GitHub Pages 위의 정적 웹사이트에서 검색하고 Drive에서 바로 열거나 다운로드할 수 있게 한다.

## 핵심 원칙

1. **파일은 절대 복제하지 않는다.** 인덱서는 Drive for Desktop의 스트리밍 마운트를 그대로 읽어 메타데이터와 본문 텍스트만 추출한다. 1TB가 GitHub에 올라가는 일은 없다.
2. **검색 결과는 Drive 링크로 연결된다.** 각 결과 카드의 [Drive에서 열기]/[다운로드] 버튼은 `https://drive.google.com/file/d/{ID}/view` 형식의 정상 Drive URL이다. 권한 관리는 Drive에 위임 — 폴더 공유 권한이 있는 사람만 열 수 있다.
3. **정적 사이트만 사용한다.** 서버나 DB 운영비가 없다. 검색은 브라우저에서 sql.js로 SQLite를 직접 쿼리한다.
4. **증분 인덱싱.** 관리자가 명령 한 번으로 변경된 파일만 재처리한다.

## 디렉토리 구조

```
HCBS_Library/
├── indexer/
│   ├── build_index.py     # 인덱서 (PDF 텍스트/메타 추출, 증분 빌드)
│   ├── config.yaml        # 인덱싱 대상 폴더 화이트리스트
│   └── requirements.txt
├── data/
│   └── catalog.sqlite     # 빌드 산출물 (커밋되어 GitHub Pages로 배포됨)
├── web/                   # GitHub Pages 루트
│   ├── index.html
│   ├── app.js
│   ├── style.css
│   └── lib/sql-wasm.{js,wasm}
└── README.md
```

## 인덱싱 대상 폴더 (`indexer/config.yaml`)

기본적으로 다음 세 폴더를 인덱싱한다 (Drive for Desktop의 `내 드라이브` 기준):

- `九大 Śiva ONLINE`
- `_Library/_東京大学DB`
- `_Library/[DB] 인도고전철학연구회`

폴더를 추가하려면 `indexer/config.yaml`의 `include_folders` 리스트를 편집한다.

## 관리자 사용법

### 최초 설정 (한 번만)

```bash
cd "HCBS_Library"
python3 -m venv .venv
source .venv/bin/activate
pip install -r indexer/requirements.txt
```

### 인덱싱 실행 (자료 업데이트 시)

```bash
source .venv/bin/activate
python indexer/build_index.py            # 증분 인덱싱 (변경분만)
python indexer/build_index.py --full     # 강제 전체 재인덱싱
python indexer/build_index.py --limit 20 -v  # 디버그용 (20개만)
```

빌드 결과 요약이 JSON으로 출력된다:

```json
{
  "duration_sec": 540.97,
  "new": 10,
  "updated": 0,
  "skipped": 0,
  "errors": 0,
  "too_large": 2,
  "deleted": 0
}
```

- `new`: 신규 파일
- `updated`: 수정된 파일 (mtime/size 변화)
- `skipped`: 변경 없어서 건너뛴 파일
- `too_large`: `max_extract_mb`를 초과해 본문 추출은 안 됐지만 카탈로그엔 등록된 파일
- `deleted`: Drive에서 사라진 파일 (soft-delete 처리)

### 변경사항 게시 (GitHub Pages 배포)

```bash
git add data/catalog.sqlite
git commit -m "reindex: $(date +%Y-%m-%d)"
git push
```

GitHub Pages가 자동으로 새 catalog를 배포한다.

## 사용자 사용법

1. GitHub Pages URL에 접속한다.
2. 검색창에 키워드(제목/저자/본문/파일명, 한국어/영문/산스크리트 모두 지원).
3. 폴더, 년도로 필터링.
4. [Drive에서 열기]를 누르면 본인 Google 계정으로 Drive 뷰어가 열린다 (해당 폴더에 공유 권한이 있어야 함).
5. [다운로드]를 누르면 Drive가 직접 파일을 보낸다.

## 배포 (GitHub Pages)

1. 이 디렉토리를 GitHub repo에 push한다 (권장: **private**, 메타데이터에 미공개 자료 정보가 들어있을 수 있음).
2. GitHub repo → Settings → Pages → Source: Deploy from a branch, Branch: `main`, Folder: `/web`
3. 단, `data/catalog.sqlite`는 `web/`의 상위 디렉토리에 있으므로 Pages 루트를 `/` (root)로 설정하고, `web/index.html`을 기본 페이지로 안내하거나, 또는 다음 한 줄짜리 redirect `index.html`을 repo 루트에 두면 된다:

   ```html
   <!doctype html><meta http-equiv="refresh" content="0; url=web/">
   ```

4. private repo에서 Pages를 쓰려면 GitHub Pro 이상이 필요하다. 무료 계정이라면 public repo로 두되, 본문에 민감 정보가 있는 PDF는 인덱싱 대상에서 제외할 것.

## OCR 에이전트 (Phase 2)

스캔본 PDF의 본문 검색을 위해, 백그라운드에서 OCR을 수행하고 그 결과를 카탈로그에 합치는 별도 에이전트가 있다 (`indexer/ocr_agent.py`). 한 번 OCR된 파일은 다시 처리하지 않으므로 며칠~몇 주 동안 자유롭게 멈췄다 다시 시작해도 된다.

> **📊 1차 패스 완료 (2026-05-16)**: 25,941개 PDF 중 **16,726건 (64.5%)** 본문 추출 완료, 총 **23억 자** 인덱싱. 상세 보고서: [data/OCR_PASS1_REPORT.md](data/OCR_PASS1_REPORT.md), 요약: [data/OCR_PASS1_SUMMARY.json](data/OCR_PASS1_SUMMARY.json).

### 새 옵션 (1차 패스에서 도입)

- `--skip-failed-transient`: TSV의 FAILED_TRANSIENT는 건너뛰고 미처리 파일만 진행. 같은 파일에서 시간 낭비 방지.
- `--sort-by-size`: 작은 파일부터 처리. 시작 며칠 안에 라이브러리의 70%를 빠르게 커버.
- `run_ocr.sh`: 자동 재시작 wrapper. 에이전트가 예기치 못한 이유로 죽어도 30초 후 부활. `nohup bash run_ocr.sh > /dev/null &`로 실행.

### 데이터 3계층

1. **Sidecar (`data/ocr_text/<bb>/<drive_id>.txt`)** — 정본. 헤더 (title/authors/year/doi/lang/pages/engine) + 본문. 한 파일에 sidecar 하나, 존재하면 절대 재처리 안 함.
2. **TSV (`data/ocr_index.tsv`)** — 사람이 읽을 수 있는 상태표. drive_id, status, pages, chars, 메타데이터, 처리 시각, 에러 등.
3. **`data/catalog.sqlite`** — `build_index.py`가 sidecar를 읽어 만든 검색 인덱스 (웹에서 사용).

### 사전 준비

```bash
brew install ocrmypdf tesseract-lang   # ocrmypdf + 다국어 팩
pip install -r indexer/requirements.txt
```

`config.yaml`의 `ocr.languages`에 사용할 Tesseract 언어팩이 모두 설치되어 있는지 확인 (기본: `eng+kor+jpn+chi_tra+chi_sim+deu+san`).

### 실행

```bash
source .venv/bin/activate

# 시험 (5개 파일만)
python -u indexer/ocr_agent.py --max-files 5 -v --workers 2

# 본 운영 — 며칠~몇 주 단위로 실행, 중단해도 안전
python -u indexer/ocr_agent.py 2>&1 | tee -a data/ocr_agent.console.log

# 상태 확인
python indexer/ocr_agent.py --status

# TSV 깨졌을 때 sidecar로부터 재구성
python indexer/ocr_agent.py --rebuild-tsv
```

상태 값:

- `OCR_DONE` — OCR 완료, sidecar 작성됨.
- `TEXT_PDF` — 텍스트 레이어 충분, OCR 생략하고 pdfminer로 직접 추출.
- `ALREADY_DONE` — sidecar 파일이 이미 존재 (스킵).
- `TOO_LARGE` — `ocr.max_ocr_mb` 초과, 카탈로그엔 등록되지만 본문 없음.
- `FAILED_TRANSIENT` / `FAILED_PERMANENT` — 실패. 사이드카 없으므로 다음 실행에서 재시도됨 (transient만).
- `EMPTY` — OCR했는데 본문이 비어있음.

### OCR → 카탈로그 합치기

OCR 에이전트가 sidecar를 새로 만들면, 다음 번 `build_index.py` 실행 시 자동으로 합쳐진다. 카탈로그에 본문이 없는 행이라도 sidecar가 생기면 강제로 다시 읽어 들인다 (`--full` 불필요).

```bash
python indexer/build_index.py        # sidecar 새로 생긴 만큼만 catalog 갱신
git add data/catalog.sqlite && git commit -m "reindex" && git push
```

### 운영 메모

- **재시작 안전**: sidecar 존재 = "이 파일은 끝났다". `Ctrl+C`나 시스템 재부팅 후 그냥 다시 실행하면 된다.
- **Google Books 스캔본**: 본문에 희미한 워터마크 텍스트가 박혀 있어 `--skip-text`로는 OCR이 우회되는 경우가 있다. 에이전트는 pdfminer probe로 임계값 이하 텍스트가 감지되면 자동으로 `--force-ocr`로 전환한다.
- **속도**: 단순 스캔본 기준 1MB당 약 1~5분 (Tesseract + Drive 스트리밍). 24시간 가동 시 하루 ~수백 파일 처리 가능. 22,871개 PDF 전체 OCR은 수 주 단위.
- **Crossref 보강**: 추출된 제목이 충분히 길면 (`crossref_min_title_chars` 이상) Crossref API로 메타데이터를 자동 보강한다. 실패해도 OCR 결과는 유지된다.

## 알려진 제약과 향후 확장

- **`max_extract_mb` 초과 파일**: 본문 검색 안 됨. 카탈로그·다운로드는 정상. (OCR 에이전트가 처리하면 sidecar 통해 본문 들어옴.)
- **`catalog.sqlite` 크기**: 자료가 늘면 수십~수백 MB가 될 수 있다. 100MB 넘으면 Git LFS 또는 GitHub Releases에 별도 업로드하고 fetch URL을 바꾸는 것을 권장.
- **태그/주석 UI**: 현재는 읽기 전용. 사용자 태그가 필요하면 PR 기반(JSON 패치 다운로드 → repo PR) 또는 GitHub Discussions 연동으로 확장 가능.
- **검색 알고리즘**: 현재는 SQLite LIKE (Unicode 안전, ~수천 건 규모까지 충분히 빠름). 더 정교한 랭킹/스니펫이 필요하면 사전 빌드된 trigram 인덱스를 추가하는 방향이 있다.
