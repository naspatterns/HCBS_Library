# HCBS Library — 본문 검색 시스템 설계서 (v0.2 계획)

> 작성일: 2026-04-23  
> 대상: OCR 완료 후 도입할 본문 전체 검색 시스템  
> v0.1 (현재): 메타데이터 기반 검색만 (제목/파일명/저자)  
> v0.2 (이 문서): 본문 전체 검색 + 다국어 + 무료 호스팅
>
> **2026-12 변경**: 인증을 Cloudflare Access에서 **Google 로그인 + 허용 계정 목록**으로 바꿨다 (ADR-006). 아래 §3 그림과 §6.2의 Cloudflare Access 부분은 원안 기록이며, 현재 설정 절차는 [deploy/README.md](deploy/README.md)를 따른다. 터널은 인증과 별개로 여전히 필요하다.

---

## 1. 요구사항 정리

| 항목 | 결정 |
|------|------|
| 검색 범위 | **본문 전체** (OCR 결과 포함) |
| 사용자 | **본인 + 소수 동료** (5~10명 예상) |
| 예산 | **무료** |
| 지원 언어 | **한국어 / 일본어 / 영어 / 산스크리트** (모두 동등) |
| 주 사용 환경 | **데스크톱** |

---

## 2. 핵심 설계 결정

### 2.1 왜 Mac을 서버로?

| 옵션 | 무료 한도 | 본문 전체 가능? |
|------|-----------|-----------------|
| Cloudflare D1 | 5GB DB | ❌ (OCR 본문이 1.1GB → 최종 10~20GB 예상) |
| Render / Fly.io | 1GB 디스크 | ❌ |
| Hugging Face Spaces | 50GB 임시 | △ (재시작 시 손실) |
| **Mac 로컬 + Cloudflare Tunnel** | **무제한** | ✅ |
| Oracle Cloud Free | 200GB | ✅ (단, 셋업 복잡) |

**결론**: Mac이 이미 OCR로 24/7 가동 중이고, 외부 비용 없이 무제한 저장 + 처리가 가능. Cloudflare Tunnel로 안전한 외부 접속 제공.

### 2.2 왜 SQLite FTS5 듀얼 인덱스?

| 토크나이저 | 영어/산스크리트 | 한국어 | 일본어 |
|-----------|----------------|--------|--------|
| `unicode61` (단어 분할) | ✅ 우수 | ❌ (공백 없음) | ❌ (공백 없음) |
| `trigram` (3글자 단위) | △ (느리지만 작동) | ✅ 우수 | ✅ 우수 |
| Lucene/Mecab | ✅ | ✅ | ✅ | (하지만 복잡, 의존성 큼) |

**결론**: SQLite의 내장 토크나이저 두 개를 모두 사용. 영어/산스크리트는 단어 검색, CJK는 트라이그램.

### 2.3 다이아크리틱 처리

산스크리트 학술 표기(`śiva`, `mokṣa`, `ātman`)와 일반 표기(`siva`, `moksha`, `atman`)가 같이 검색되어야 함.

→ FTS5의 `remove_diacritics 1` 옵션으로 자동 폴딩.

---

## 3. 시스템 아키텍처

```
┌──────────────────────────────────────────────────────┐
│  GitHub Pages 프론트엔드 (기존 v0.1)                 │
│  - 검색창 + 자동완성 (기존)                          │
│  - 필터 패널 (폴더/연도/언어)         [추가]         │
│  - 결과 스니펫 + 하이라이트            [추가]        │
│  - "본문 검색" 토글                    [추가]        │
└────────────────────┬─────────────────────────────────┘
                     │ HTTPS (Cloudflare Tunnel)
                     ↓
┌──────────────────────────────────────────────────────┐
│  Cloudflare Access (이메일 화이트리스트, 무료)       │
└────────────────────┬─────────────────────────────────┘
                     │
                     ↓
┌──────────────────────────────────────────────────────┐
│  Mac: FastAPI 검색 서버 (Python)                     │
│  - 쿼리 파서 (다이아크리틱 정규화, NFC)              │
│  - 듀얼 인덱스 쿼리 (unicode61 + trigram)            │
│  - 결과 머지 + BM25 랭킹                             │
│  - 스니펫 생성 (highlight)                           │
│  - 캐싱 (자주 쓰는 쿼리)                             │
└────────────────────┬─────────────────────────────────┘
                     │
                     ↓
┌──────────────────────────────────────────────────────┐
│  SQLite 데이터베이스 (Mac 로컬)                      │
│  ├── catalog.sqlite     (기존, 메타데이터)           │
│  ├── search.sqlite      (신규, ~10GB 예상)           │
│  │   ├── docs_fts_uni   (FTS5 unicode61)             │
│  │   └── docs_fts_tri   (FTS5 trigram)               │
│  └── ocr_text/          (사이드카 .txt 파일)         │
└──────────────────────────────────────────────────────┘
```

---

## 4. 데이터베이스 스키마

### 4.1 `search.sqlite` 구조

```sql
-- 메타데이터 미러 (catalog.sqlite에서 복사, 검색 효율을 위해)
CREATE TABLE docs (
    drive_id      TEXT PRIMARY KEY,
    relpath       TEXT NOT NULL,
    folder        TEXT NOT NULL,
    filename      TEXT NOT NULL,
    title         TEXT,
    authors       TEXT,
    year          INTEGER,
    publisher     TEXT,
    journal       TEXT,
    keywords      TEXT,
    lang          TEXT,
    body          TEXT,        -- OCR 본문 전체
    size_mb       REAL,
    indexed_at    TEXT
);

-- 단어 기반 FTS (영어/산스크리트/유럽어 우수)
CREATE VIRTUAL TABLE docs_fts_uni USING fts5(
    title, authors, keywords, journal, body,
    content='docs', content_rowid='rowid',
    tokenize="unicode61 remove_diacritics 1"
);

-- 트라이그램 기반 FTS (CJK 우수)
CREATE VIRTUAL TABLE docs_fts_tri USING fts5(
    title, authors, keywords, journal, body,
    content='docs', content_rowid='rowid',
    tokenize="trigram"
);

-- 트리거: docs 변경 시 두 FTS 자동 동기화
CREATE TRIGGER docs_ai AFTER INSERT ON docs BEGIN
    INSERT INTO docs_fts_uni(rowid, title, authors, keywords, journal, body)
        VALUES (new.rowid, new.title, new.authors, new.keywords, new.journal, new.body);
    INSERT INTO docs_fts_tri(rowid, title, authors, keywords, journal, body)
        VALUES (new.rowid, new.title, new.authors, new.keywords, new.journal, new.body);
END;
-- 동일하게 docs_ad, docs_au 트리거 추가
```

---

## 5. 쿼리 처리 로직

### 5.1 입력 분석

```
사용자 입력: "śiva 真言 mantra"
       ↓
NFC 정규화: "śiva 真言 mantra"
       ↓
언어별 토큰 분리:
  - 라틴 단어: ["śiva", "mantra"] → unicode61 인덱스
  - CJK 문자열: ["真言"] → trigram 인덱스
       ↓
양쪽 FTS 쿼리 실행
       ↓
결과 머지 (drive_id 기준) + 점수 합산
```

### 5.2 랭킹 공식

```
final_score = (
    title_match     × 10 +   # 제목에서 매칭되면 최고 점수
    authors_match   × 5  +   # 저자
    keywords_match  × 3  +   # 키워드
    journal_match   × 2  +   # 저널
    body_match      × 1      # 본문
) × BM25_base
  × phrase_proximity_bonus   # 키워드들이 가까이 있으면 ×1.5
  × exact_phrase_bonus       # "정확한 구문"이면 ×2
  × recency_bonus            # 최근 자료 ×1.2 (옵션)
```

### 5.3 검색 문법

| 입력 | 의미 |
|------|------|
| `mantra yoga` | 둘 다 포함 (AND, 기본) |
| `mantra OR yoga` | 둘 중 하나 |
| `mantra -tantric` | mantra 있고 tantric 없음 |
| `"siva mantra"` | 정확한 구문 |
| `author:Sanderson` | 저자 필드만 |
| `title:śiva` | 제목 필드만 |
| `year:1990..2000` | 연도 범위 |
| `folder:법전` | 폴더 한정 |
| `lang:ja` | 언어 한정 |

---

## 6. 인프라 구성

### 6.1 Cloudflare Tunnel 설정

```bash
# Mac에서 1회 셋업
brew install cloudflared
cloudflared tunnel login
cloudflared tunnel create hcbs-library
cloudflared tunnel route dns hcbs-library search.haMsa.example.com

# 설정 파일: ~/.cloudflared/config.yml
tunnel: hcbs-library
credentials-file: /Users/<you>/.cloudflared/<tunnel-id>.json
ingress:
  - hostname: search.haMsa.example.com
    service: http://localhost:8000
  - service: http_status:404

# 시작
cloudflared tunnel run hcbs-library
```

### 6.2 Cloudflare Access (인증)

- Cloudflare 대시보드 → Zero Trust → Access → Applications
- Application: `search.haMsa.example.com`
- Policy: 이메일 화이트리스트 (예: 본인 + 동료 5명)
- 50명까지 무료

### 6.3 Mac 자동 시작

```xml
<!-- ~/Library/LaunchAgents/com.hcbs.search.plist -->
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.hcbs.search</string>
    <key>ProgramArguments</key>
    <array>
        <string>/Users/<you>/.../venv/bin/python</string>
        <string>-m</string>
        <string>uvicorn</string>
        <string>search_server:app</string>
        <string>--port</string>
        <string>8000</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
</dict>
</plist>
```

### 6.4 절전 방지

```bash
sudo pmset -c sleep 0          # 전원 연결 시 슬립 안 함
sudo pmset -c displaysleep 30  # 화면만 30분 후 끄기
```

---

## 7. 프론트엔드 변경사항

### 7.1 검색 모드 토글

```html
<div class="search-mode-tabs">
  <button class="active">📄 메타데이터</button>  <!-- v0.1 기능 -->
  <button>📖 본문 검색</button>                  <!-- v0.2 신규 -->
</div>
```

### 7.2 결과 카드에 스니펫 추가

```
[1] 📕 Sanderson - Studies of Tantric Mantra (1988)
    📁 九大 Śiva ONLINE / 六派哲学 / タントラ
    💬 "...the [mantra] sādhanā in early [śaiva] sources 
       indicates that the [siddhi] is..."
    📖 본문 더 보기 ↓     [Drive에서 열기 ↗]
```

### 7.3 필터 패널

```
┌─ 필터 ─────────────────┐
│ 📁 폴더                │
│   □ 九大 Śiva ONLINE   │
│   □ _東京大学DB        │
│   □ 함형석 연구실적     │
│                        │
│ 📅 연도                │
│   [1900] ~ [2025]      │
│                        │
│ 🌐 언어                │
│   □ 한국어 □ 日本語     │
│   □ English □ Sanskrit │
└────────────────────────┘
```

---

## 8. 보안 고려사항

| 위협 | 대응 |
|------|------|
| 외부 무단 접근 | Cloudflare Access 이메일 화이트리스트 |
| 검색 쿼리 인젝션 | FTS5 파라미터 바인딩, 특수문자 이스케이프 |
| DDoS | Cloudflare 자동 방어 (무료) |
| 본문 다운로드 남용 | 스니펫만 반환, 전체 본문 노출 안 함 |
| 인증 토큰 탈취 | Cloudflare Access JWT 단기 만료 |

---

## 9. 성능 추정

| 지표 | 예상값 |
|------|--------|
| 인덱스 크기 (FTS5 듀얼) | 본문의 약 1.5~2배 → **15~40GB** |
| 인덱싱 시간 (전체) | ~2~4시간 (Mac M-시리즈 기준) |
| 검색 응답 시간 | 50~500ms (대부분 200ms 이하) |
| 동시 사용자 | 5~10명 (Mac 하나로 충분) |
| 월 트래픽 (예상) | < 1GB (Cloudflare 무료 한도 100GB) |

---

## 10. 구현 단계 (Roadmap)

### Step 1: 인덱스 구축 ✅ **완료 (2026-04-23)**
- [x] `search.sqlite` 스키마 생성 (FTS5 듀얼 인덱스 + 트리거)
- [x] OCR 사이드카 `.txt` 파일 → `docs.body` 일괄 적재
- [x] FTS5 듀얼 인덱스 생성 (unicode61 + trigram)
- [x] 인덱싱 스크립트 (`indexer/build_search.py`)
- [x] 증분 업데이트 지원 (`--incremental` 기본값)
- [x] 4개 언어 검증 통과 (한/일/영/산스크리트)

**결과 (1차 빌드)**:
- 16,702건 인덱싱, 17.6억 자, search.sqlite 7.7 GB, 빌드 10분
- 메타데이터 매칭 100% 성공
- 다이아크리틱 폴딩 작동 확인 (śiva ↔ Siva)

**운영 메모**:
- OCR 에이전트가 새 사이드카 만들 때마다 `python indexer/build_search.py --incremental` 실행하면 증분 반영
- 향후 cron으로 매시간 자동 실행 예정
- 인덱스 크기 모니터링 필요 (현재 7.7GB → OCR 완료 시 ~22GB 예상)

### Step 2: 검색 서버 ✅ **완료 (2026-04-23)**
- [x] FastAPI 프로젝트 셋업 (`server/search_server.py`)
- [x] 쿼리 파서 (필드 한정, 범위, 부정, 구문)
- [x] 듀얼 인덱스 쿼리 + 머지 로직 (BM25 기준)
- [x] BM25 + 필드 가중치 (title×10, authors×5, keywords×3, journal×2, body×1)
- [x] 스니펫 생성 (`<mark>` 태그로 하이라이트)
- [x] JSON API 엔드포인트 (`GET /api/search?q=...`)
- [x] `/api/health` 헬스체크 엔드포인트
- [x] CORS 설정 (`naspatterns.github.io` 포함)
- [ ] LRU 캐싱 — 추후 추가 (현재 응답 50~400ms로 충분)

**검증 결과**:
| 쿼리 종류 | 응답 시간 |
|----------|----------|
| 한국어 trigram | 15ms |
| 일본어 trigram | 58ms |
| 영어 + 필터 | 51ms |
| 산스크리트 다이아크리틱 | 316ms |
| 영어 + 부정 | 290ms |
| 영어 + 연도 필터 | 377ms |

**서버 실행 명령**:
```bash
uvicorn server.search_server:app --host 127.0.0.1 --port 8765
```

**의존성 추가**: fastapi, uvicorn[standard], eval_type_backport (Python 3.9 호환)

### Step 3: 인프라 — 코드 준비 완료, Mac 설정 대기 (2026-12)
- [x] 서버 인증: Google ID 토큰 검증 + `server/allowed_emails.txt` (`/api/search`, `/api/stats`)
- [x] launchd 템플릿 (`deploy/com.hcbs.search.plist`), 설정 안내 (`deploy/README.md`)
- [ ] Google OAuth 클라이언트 ID 발급, 허용 계정 목록 작성
- [ ] 터널 연결 (Tailscale Funnel 또는 Cloudflare Tunnel) → `web/config.js`에 주소 기입
- [ ] launchd 등록, 절전 방지 설정
- [ ] 헬스체크 + 알람 (실패 시 이메일)

### Step 4: 프론트엔드 ✅ **완료 (2026-05-16, 로그인은 2026-12)**
- [x] 검색 모드 토글 UI
- [x] API 호출 로직 (`web/app.js`)
- [x] 결과 카드 + 스니펫 표시, 하이라이트 (mark 태그)
- [x] Google 로그인 버튼, 권한 없는 계정 안내, 로그아웃
- [ ] 필터 패널 (연도/언어) — 본문 검색에는 아직 없음 (검색 문법 `year:`/`lang:`/`folder:`로 대체)
- [ ] 페이지네이션 / 무한 스크롤 (현재 상위 50건)

### Step 5: 테스트 + 출시 (1~2일)
- [ ] 4개 언어 테스트 (각 10개 쿼리)
- [ ] 다이아크리틱 폴딩 검증 (śiva ↔ siva)
- [ ] 동료 1~2명에게 베타 테스트
- [ ] 문서화 (사용법, FAQ)
- [ ] v0.2 릴리즈

**총 예상 기간: 7~11일** (집중 작업 시 1주, 여유롭게 2주)

---

## 11. 미래 확장 (v0.3 이후)

| 기능 | 우선순위 |
|------|---------|
| 의미 검색 (embedding 기반) | 중 — 산스크리트는 좋은 모델 없음 |
| "비슷한 자료 찾기" | 중 |
| 자동 분류 / 토픽 클러스터링 | 낮음 |
| 인용 네트워크 시각화 | 낮음 |
| 모바일 앱 / PWA | 낮음 |
| 협업 주석 / 메모 | 낮음 |

---

## 12. 위험 요소 및 대응

| 위험 | 가능성 | 영향 | 대응 |
|------|--------|------|------|
| Mac 슬립으로 서비스 중단 | 중 | 높음 | pmset 설정 + 헬스체크 알람 |
| 인덱스 손상 | 낮음 | 높음 | 일일 백업 + WAL 모드 |
| FTS5 한국어 검색 품질 미흡 | 중 | 중 | trigram + 결과 평가 후 조정 |
| 산스크리트 다이아크리틱 누락 | 중 | 중 | 정규화 테스트 케이스 작성 |
| Cloudflare Tunnel 다운 | 낮음 | 중 | 백업으로 Tailscale Funnel 준비 |
| 동료가 본문을 외부 유출 | 낮음 | 중 | 스니펫만 반환, 전체는 Drive에서만 |

---

## 13. 의사 결정 기록 (ADR 요약)

- **ADR-001**: 클라우드 SaaS 대신 Mac 로컬 호스팅 채택 (이유: 데이터 크기 + 무료 + 이미 Mac 가동 중)
- **ADR-002**: Elasticsearch/Meilisearch 대신 SQLite FTS5 (이유: 의존성 최소, 단일 파일, 백업 용이)
- **ADR-003**: 듀얼 인덱스(unicode61 + trigram) 채택 (이유: 4개 언어 모두 1급 지원 필요)
- **ADR-004**: 인증은 Cloudflare Access 위임 (이유: 자체 인증 코드 작성 회피, 무료 50명까지)
- **ADR-005**: 본문 전체 노출 금지, 스니펫만 (이유: 저작권 + 단순 보안)
- **ADR-006** (2026-12, ADR-004 대체): 인증은 Google 로그인 + 허용 계정 목록. 접근 기준을 "Drive 도서관 폴더를 공유받은 사람"으로 맞추기 위함이다. 자료 자체는 Drive 링크로만 열리므로 Drive가 권한을 직접 검사하고, 서버는 스니펫 검색만 지킨다. Drive 권한을 실시간으로 조회하는 방식은 Google 앱 심사가 필요한 범위를 요구해서 채택하지 않았고, 대신 허용 목록을 Drive 공유 대상과 수동으로 맞춘다. 자기 도메인이 없어도 된다.

---

## 14. 참고 자료

- SQLite FTS5: https://sqlite.org/fts5.html
- FTS5 trigram tokenizer (3.34+): https://sqlite.org/fts5.html#the_trigram_tokenizer
- Cloudflare Tunnel: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/
- Cloudflare Access (Zero Trust): https://developers.cloudflare.com/cloudflare-one/policies/access/
- BM25 in SQLite: https://sqlite.org/fts5.html#the_bm25_function

---

**다음 액션**: OCR 완료 후 (또는 일단 현재까지 처리된 부분으로) Step 1부터 시작.
