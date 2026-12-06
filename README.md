# HCBS Online Library

호남불교문화연구소(HCBS) 공동 자료 검색 시스템.

Google Drive에 보관된 자료(현재 1TB+ 규모; PDF와 DjVu·EPUB·한글·압축 파일 등 `file_extensions`에 적은 14가지 형식)를 다운로드 없이 메타데이터·전문(全文) 인덱싱하여, GitHub Pages 위의 정적 웹사이트에서 검색하고 Drive에서 바로 열거나 다운로드할 수 있게 한다.

## 핵심 원칙

1. **파일은 절대 복제하지 않는다.** 인덱서는 Drive for Desktop의 스트리밍 마운트를 그대로 읽어 메타데이터와 본문 텍스트만 추출한다. 1TB가 GitHub에 올라가는 일은 없다.
2. **검색 결과는 Drive 링크로 연결된다.** 각 결과 카드의 [Drive에서 열기] 버튼은 `https://drive.google.com/file/d/{ID}/view` 형식의 정상 Drive URL이다. 권한 관리는 Drive에 위임 — 폴더 공유 권한이 있는 사람만 열 수 있다.
3. **검색은 두 가지다.** 메타데이터 검색(제목·저자·폴더, 그리고 본문 기반 주제 태그)은 정적 사이트에서 sql.js로 `catalog.sqlite`를 직접 쿼리하며 로그인이 필요 없다. 본문 검색은 **아직 열지 않았다**(화면에 "준비 중"; OCR 품질을 개선한 뒤 연다). 열면 관리자 Mac의 검색 서버(`server/search_server.py`, SQLite FTS5)가 처리하고, **Drive 도서관 폴더를 공유받은 Google 계정으로 로그인한 사람만** 쓸 수 있다 → [deploy/README.md](deploy/README.md), 설계는 [SEARCH_DESIGN.md](SEARCH_DESIGN.md).
4. **증분 인덱싱.** 관리자가 명령 한 번으로 변경된 파일만 재처리한다.

## 디렉토리 구조

```
HCBS_Library/
├── indexer/
│   ├── build_index.py     # 카탈로그 색인 (증분, 이동 감지, --dry-run)
│   ├── build_search.py    # 본문 검색 인덱스 (FTS5)
│   ├── ocr_agent.py       # OCR 에이전트 → data/ocr_text 사이드카
│   ├── quality_*.py, postproc_clean.py, reocr_agent.py   # OCR 품질 채점·수리·재OCR
│   ├── config.yaml        # 로컬 설정 (git 제외; config.example.yaml 참고)
│   └── requirements.txt
├── server/search_server.py   # 본문 검색 API (Google 로그인 필요)
├── tools/doctor.py        # 재색인 전 점검 (읽기 전용)
├── tools/migrate_sidecars.py  # Drive ID가 바뀐 파일에 기존 OCR 결과 잇기
├── deploy/                # 외부 접속 설정 안내, launchd 템플릿
├── tests/                 # python -m pytest tests
├── data/
│   └── catalog.sqlite     # 빌드 산출물 (커밋되어 GitHub Pages로 배포됨, 본문 제외)
├── web/                   # 화면 (index.html, app.js, config.js, style.css, lib/)
├── README.md
└── HANDOFF.md             # 다른 컴퓨터·다음 단계로 넘길 때 읽는 문서 (상태, 결정, 남은 일)
```

## 인덱싱 대상 폴더 (`indexer/config.yaml`)

`drive_root`(Drive for Desktop의 `내 드라이브`) 아래 `library_root`에 적은 도서관 폴더(`호불연도서관[HCBS_LIBRARY]`)의 **바로 아래 폴더를 모두** 색인한다. 도서관 폴더에 폴더를 추가하면 다음 재색인 때 자동으로 포함되므로 설정을 고칠 필요가 없다 (도서관 폴더 바로 아래에 낱개로 둔 파일은 색인하지 않는다). 도서관 밖의 폴더를 더하려면 `include_folders`에 적는다. 현재 구성과 폴더별 건수는 `python tools/doctor.py --count`로 본다.

색인 대상 형식은 `file_extensions`에 적는다. PDF만 OCR·본문 대상이고, 나머지(DjVu, EPUB, Word, 한글, 압축 파일 등)는 파일 이름·폴더로만 찾는다.

문서는 **Drive 파일 ID**로 식별하므로, Drive 안에서 옮기거나 이름을 바꾼 파일은 OCR 결과를 그대로 유지한 채 경로만 갱신된다. 지우고 다시 올리거나 사본으로 바꾼 파일은 ID가 바뀌어 새 문서로 잡힌다. 이때는 `tools/migrate_sidecars.py`가 파일명과 크기가 같은 것끼리 짝지어 기존 OCR 결과를 새 ID로 옮겨 준다.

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
python tools/doctor.py                        # 1. 점검 (읽기 전용)
python indexer/build_index.py --dry-run       # 2. 무엇이 바뀌는지 미리 보기
python tools/migrate_sidecars.py --apply      # 2-1. (missing·new가 함께 나왔을 때) OCR 결과 옮기기
python indexer/build_index.py --no-body       # 3. 카탈로그 갱신 (배포용: 본문 제외)
python indexer/build_search.py                # 4. 본문 검색 인덱스 갱신
```

2번은 아무것도 바꾸지 않고 요약과 `data/reindex_plan.tsv`(moved / new / missing 목록)를 남긴다. `missing`이 예상보다 많으면 `include_folders`가 틀렸거나 파일이 재업로드된 것이므로 3번으로 넘어가지 않는다.

안전장치 (3·4번 공통):

- `drive_root`, 도서관 폴더, include 폴더 중 하나라도 없으면 시작하지 않는다 (Drive 미마운트, 폴더 이름 변경). 의도한 경우 `--allow-missing`.
- 한 번에 5%(최소 50건) 넘게 사라지면 삭제 처리를 하지 않고 멈춘다. 의도한 경우 `--allow-mass-delete`.

그 밖의 옵션: `--full`(전부 다시 읽기), `--limit 20 -v`(디버그), `build_search.py --rebuild`(인덱스를 처음부터), `--status`, `--query "…"`.

빌드 결과 요약이 JSON으로 출력된다:

- `new`: 신규 파일
- `moved`: 경로가 바뀐 파일 (Drive ID는 그대로)
- `updated`: 내용을 다시 읽은 파일 (mtime/size 변화, 새 OCR 결과)
- `skipped`: 변경 없어서 건너뛴 파일
- `deleted`: Drive에서 사라진 파일 (soft-delete 처리)

### 메타데이터 검색이 찾는 것

`build_index.py`는 문서마다 검색용 열을 함께 만든다 (`indexer/search_keys.py`):

- `search_path` — 폴더 경로. `…/真言宗全書/第21巻.pdf`를 `真言宗全書 21`로 찾는다.
- `search_extra` — 대체 표기. 느슨한 로마자(`natyasastra` = `naaTyazaastra`), 한자의 한글 독음(`中観` → `중관`, 자형이 달라도 같은 독음).
- `name_author / name_year / name_title` — 파일명 규칙(`저자_漢字名_연도@제목` 등)을 해석한 값.
- `kind` — PDF가 아닌 문서(`file_extensions`에 적은 확장자)와 **이미지 묶음**(이미지 20장 이상이고 문서 파일이 없는 폴더, 한 건으로 등록). 음원(`.mp3` 등 5개 이상)과 저장된 웹페이지(`.htm` 5쪽 이상)도 낱개가 아니라 **음원 묶음**·**웹페이지 묶음** 한 건으로 등록한다. 묶음은 그런 파일을 직접 담은 가장 위 폴더이고 건수는 하위 폴더까지 센다. 나란히 있는 묶음(CD1, CD2…)은 윗폴더 하나로 합치되, `config.yaml`의 `bundle_category_folders`에 적은 분류 폴더(Audio, Casual 등)로는 합치지 않는다. 합쳐진 하위 폴더 이름도 검색된다.

브라우저 쪽 규칙(`web/app.js`의 `foldText`, `looseLatin`)은 색인기와 같아야 하며 `tests/fixtures/fold_vectors.json`이 양쪽을 검증한다.

### 사람이 관리하는 파일 (`data/authority/`)

재색인해도 지워지지 않는다. 고친 뒤에는 Drive를 다시 훑지 않고 `python indexer/build_index.py --derived-only`만 돌리면 카탈로그에 반영된다.

- `aliases.tsv` — **별칭 사전**. 한 줄이 한 인물·문헌·학파이고 표기를 `|`로 나열한다(`Nāgārjuna | 龍樹 | 나가르주나 | klu sgrub`). 검색어가 그중 하나면 나머지 표기로도 찾고, 화면에 "함께 검색"으로 알려 준다. 로마자 3자 이하 약호(`PV`, `MMK`)는 검색어로 인식만 한다. `python tools/alias_report.py`가 표기별 적중 건수 검토표(`data/alias_report.tsv`)를 만든다. 산스크리트·팔리 표기의 한글 된소리 음사(`Candrakīrti` → `짠드라끼르띠`)는 `python tools/alias_tense.py --write`가 줄 끝에 더한다.
- `overrides.tsv` — **수동 보정**. Drive 파일 ID별로 제목·저자·연도·메모를 적으면 파일명처럼 검색되고 카드에 "확인된 서지"로 표시된다.

사이트의 **폴더 훑어보기** 탭은 검색어 없이 폴더를 따라 내려가며 본다. 주소(`#browse=폴더 경로`)를 그대로 공유할 수 있다.

### 본문 기반 주제 태그

파일 이름에는 없어도 본문에서 어떤 인물·문헌을 자주 언급하는 자료를 찾을 수 있다. `python indexer/build_topics.py`가 OCR 사이드카(`data/ocr_text/`, 읽기만 함)를 훑어 별칭 사전의 줄마다 출현 횟수를 세고, 문턱(20회 이상, 또는 쪽당 0.3회 이상이면서 6회 이상; 학파·개념 줄은 3배)을 넘긴 것만 `data/doc_topics.tsv`에 적는다. 이 파일은 git에 올리므로 Drive 없이도 `build_index.py --derived-only`로 카탈로그(`documents.topics`, 별칭 줄 번호와 횟수)에 반영된다. 별칭 사전을 고친 뒤에는 다시 훑는다(몇 분). 문턱만 바꿀 때는 `--select-only`. OCR이 나쁜 문서도 태그 대상이다: 2026-12에 300건을 읽고 판정한 결과와 맞춰 보니, 본문이 잡음인 문서에서도 괄호·각주의 로마자 인명·서명은 살아남아 태그가 틀리기보다 빠질 뿐이었다. 품질이 낮은 구간(Tesseract 60~79점, PDF 내장 글자 80점 미만)을 빼고 비교해 보려면 `--quality-filter`.

화면에서는 별칭 사전에 있는 이름으로 검색했을 때만, 이름·폴더로 찾은 결과 아래에 "본문에서 자주 언급 — 용수 132회"로 더해 보여 주고, 빼는 링크를 둔다.

### OCR 품질을 읽어서 확인하기

기계 점수(`indexer/quality_metrics.py`)가 실제 품질을 맞히는지는 읽어 봐야 안다. `python tools/ocr_review_sample.py --n 60`이 사이드카를 엔진 × 주된 문자 × 점수대로 층을 나눠 뽑고, 문서마다 두 곳의 발췌를 `data/quality/text_review/excerpts/`에 묶음으로 쓴다. 발췌 묶음에는 일련번호와 글만 있고 점수·엔진·경로는 `sample_key.tsv`에만 있어서, 판정이 기존 점수에 끌려가지 않는다. 읽은 결과를 `verdicts.tsv`(등급 A~D, 깨진 방식, 쓰임새)에 적은 뒤 `python tools/ocr_review_report.py`를 돌리면 층 크기로 가중한 전체 추정과 기계 점수와의 대조표가 나온다. 표본을 늘릴 때는 `--n`만 키우면 앞서 본 문서는 그대로 남는다. 이 폴더는 git에 올리지 않는다.

### 브라우저 부담 (예산)

검색은 전부 방문자의 브라우저에서 돈다. 기능을 더할 때마다 `node --expose-gc tools/perf_check.mjs`로 재고, 예산(전송량 gzip 5.8MB, 색인 생성 1초, 검색 한 번 50ms, 색인 메모리 40MB)을 넘기지 않는다. 공개 카탈로그에는 보조 색인과 로컬 경로를 싣지 않고, 화면은 색인을 만든 뒤 데이터베이스 메모리를 반납하며, 카탈로그는 버전별로 브라우저 캐시에 저장해 재방문 때 다시 받지 않는다. 새 데이터는 문서당 긴 문자열이 아니라 작은 숫자로 싣는다.

찾기 어려운 자료가 얼마나 남았는지는 `python tools/findability_audit.py [--report]`로 확인한다.

### 변경사항 게시 (GitHub Pages 배포)

1. 카탈로그를 다시 만들었으면 `web/app.js`의 `DB_VERSION`을 올린다(브라우저가 새 카탈로그를 받게 한다).
2. `web/style.css`를 고쳤으면 `web/index.html`의 `style.css?v=…`를 올린다.
3. `web/app.js`가 바뀌었으면 `web/index.html`의 integrity 해시를 갱신한다:

   ```bash
   openssl dgst -sha384 -binary web/app.js | openssl base64 -A
   ```

4. 확인한다. 테스트는 해시, 그리고 공개 카탈로그에 본문·로컬 경로가 없는지를 본다. 성능 점검은 예산과 결과 정렬 순서를 본다.

   ```bash
   python -m pytest tests
   ```

   ```bash
   node --expose-gc tools/perf_check.mjs
   ```

5. 올린다. 주제 태그를 다시 만들었으면 `data/doc_topics.tsv`도 함께.

   ```bash
   git add data/catalog.sqlite data/doc_topics.tsv web/
   ```

공개 카탈로그는 반드시 `build_index.py --no-body`로 만든다: 본문과 로컬 경로를 처음부터 쓰지 않는다. `--derived-only`와 전체 색인 모두 `--dry-run`을 붙이면 아무것도 바꾸지 않고 바뀔 내용만 보여 준다. 색인이 끝나면 카탈로그는 `-wal` 없이 한 파일로 닫힌다. `main`에 올리면 GitHub Pages가 자동으로 배포한다.

## 사용자 사용법

1. GitHub Pages URL에 접속한다.
2. **메타데이터 검색** 탭: 제목/저자/파일명으로 검색, 폴더·형식으로 필터링 (로그인 불필요).
3. **본문 검색** 탭: 준비 중. 열리면 Drive 도서관 폴더를 공유받은 Google 계정으로 로그인해 OCR 본문 전체를 검색한다.
4. [Drive에서 열기]를 누르면 본인 Google 계정으로 Drive 뷰어가 열리고 거기서 내려받을 수 있다 (해당 폴더에 공유 권한이 있어야 함).

## 배포 (GitHub Pages)

1. 이 디렉토리를 GitHub repo에 push한다. 지금 저장소는 **public**이다: 카탈로그의 파일 이름·폴더 이름은 누구나 볼 수 있고, 파일 자체는 Drive 공유 권한이 있어야 열린다. 개인 경로·계정 이름을 커밋하지 않는다.
2. GitHub repo → Settings → Pages → Source: Deploy from a branch, Branch: `main`, Folder: `/web`
3. 단, `data/catalog.sqlite`는 `web/`의 상위 디렉토리에 있으므로 Pages 루트를 `/` (root)로 설정하고, `web/index.html`을 기본 페이지로 안내하거나, 또는 다음 한 줄짜리 redirect `index.html`을 repo 루트에 두면 된다:

   ```html
   <!doctype html><meta http-equiv="refresh" content="0; url=web/">
   ```

4. 이름만으로도 공개하면 안 되는 자료는 `exclude_patterns`로 색인 대상에서 뺀다. (private repo에서 Pages를 쓰려면 GitHub Pro 이상이 필요하다.)

## OCR 에이전트 (Phase 2)

스캔본 PDF의 본문 검색을 위해, 백그라운드에서 OCR을 수행하고 그 결과를 카탈로그에 합치는 별도 에이전트가 있다 (`indexer/ocr_agent.py`). 한 번 OCR된 파일은 다시 처리하지 않으므로 며칠~몇 주 동안 자유롭게 멈췄다 다시 시작해도 된다.

> **📊 1차 패스 완료 (2026-05-16)**: 25,941개 PDF 중 **16,726건 (64.5%)** 본문 추출 완료, 총 **23억 자** 인덱싱. 이후 품질 고도화(2026-10-30)로 21,519건에 본문이 반영됐다. 보고서는 관리자 Mac의 `data/` 아래에 있다(git 제외).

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
python indexer/build_index.py --no-body   # sidecar 새로 생긴 만큼만 catalog 갱신
python indexer/build_search.py            # 본문 검색 인덱스에 추가
git add data/catalog.sqlite && git commit -m "reindex" && git push
```

### 운영 메모

- **재시작 안전**: sidecar 존재 = "이 파일은 끝났다". `Ctrl+C`나 시스템 재부팅 후 그냥 다시 실행하면 된다.
- **Google Books 스캔본**: 본문에 희미한 워터마크 텍스트가 박혀 있어 `--skip-text`로는 OCR이 우회되는 경우가 있다. 에이전트는 pdfminer probe로 임계값 이하 텍스트가 감지되면 자동으로 `--force-ocr`로 전환한다.
- **속도**: 단순 스캔본 기준 1MB당 약 1~5분 (Tesseract + Drive 스트리밍). 24시간 가동 시 하루 ~수백 파일 처리 가능. PDF 전체 OCR은 수 주 단위.
- **Crossref 보강**: `crossref_enabled`이면 추출된 제목으로 Crossref API를 조회해 메타데이터를 자동 보강한다. 실패해도 OCR 결과는 유지된다.

## 알려진 제약과 향후 확장

- **사이드카가 없는 파일**(OCR 전이거나 PDF가 아닌 형식): 파일 이름·폴더로만 찾을 수 있고 주제 태그가 없다.
- **`catalog.sqlite` 크기**: 자료가 늘면 수십~수백 MB가 될 수 있다. 100MB 넘으면 Git LFS 또는 GitHub Releases에 별도 업로드하고 fetch URL을 바꾸는 것을 권장.
- **태그/주석 UI**: 현재는 읽기 전용. 사용자 태그가 필요하면 PR 기반(JSON 패치 다운로드 → repo PR) 또는 GitHub Discussions 연동으로 확장 가능.
- **본문 검색 가용성**: 검색 서버가 관리자 Mac에서 돌므로 Mac이 꺼지거나 잠들면 본문 검색만 멈춘다 (메타데이터 검색은 계속 된다).
- **허용 계정 목록**: `server/allowed_emails.txt`는 Drive 공유 설정을 자동으로 따라가지 않는다. 공유를 바꾸면 같이 고친다.
