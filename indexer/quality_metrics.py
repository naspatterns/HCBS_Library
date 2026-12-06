"""quality_metrics.py — OCR 품질 지표 순수 함수 라이브러리.

Phase 1(quality_audit) / Phase 2(postproc_clean) / Phase 3(reocr_agent)가 공유한다.
표준 라이브러리만 사용 (기존 .venv Python 3.9에서 실행 가능).

핵심 개념:
- 문자 스크립트 분류 → 분포·응집도
- 쓰레기 OCR 검출 지표 (파편화, 심볼 노이즈, 스크립트 전환율)
- 종합 품질 점수 0-100 (재OCR best-of 비교의 기준)
- CJK 글자 간 공백 수리 (한글 제외, Latin/숫자 경계 보존)
"""

from __future__ import annotations

import os
import re
import unicodedata
from collections import Counter
from typing import Dict, Optional, Tuple

# ---------------------------------------------------------------- 문자 분류

# IAST 전사(ā ī ū ṛ ṝ ḷ ṃ ḥ ś ṣ ṭ ḍ ṇ ñ …)는 U+0100-024F, U+1E00-1EFF에 존재.
# 반드시 LATIN으로 분류해야 산스크리트 로마자 문서가 노이즈로 오판되지 않는다.

def script_of(ch: str) -> str:
    cp = ord(ch)
    if cp < 0x80:
        if (0x41 <= cp <= 0x5A) or (0x61 <= cp <= 0x7A):
            return "latin"
        if 0x30 <= cp <= 0x39:
            return "digit"
        if ch in " \t\n\r\f\v":
            return "sp"
        return "punct"
    if 0x00C0 <= cp <= 0x024F or 0x1E00 <= cp <= 0x1EFF:
        return "latin"          # 라틴 확장 + IAST diacritics
    if 0xAC00 <= cp <= 0xD7A3:
        return "hangul"
    if 0x3130 <= cp <= 0x318F or 0x1100 <= cp <= 0x11FF:
        return "jamo"           # 음절 밖 자모 = 한국어 OCR 노이즈 신호
    if 0x3040 <= cp <= 0x30FF or 0x31F0 <= cp <= 0x31FF or 0xFF66 <= cp <= 0xFF9D:
        return "kana"
    if 0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0xF900 <= cp <= 0xFAFF:
        return "han"
    if 0x0900 <= cp <= 0x097F or 0x1CD0 <= cp <= 0x1CFF or 0xA8E0 <= cp <= 0xA8FF:
        return "deva"
    if 0x0F00 <= cp <= 0x0FFF:
        return "tibt"
    if 0x3000 <= cp <= 0x303F or 0xFF00 <= cp <= 0xFF65 or cp == 0x30FC:
        return "cjkpunct"       # 전각 구두점·괄호·장음
    if 0xE000 <= cp <= 0xF8FF:
        return "pua"            # CID 폰트 mojibake 신호 (TEXT_PDF)
    if cp == 0xFFFD:
        return "fffd"
    if ch.isspace():
        return "sp"
    if ch.isdigit():
        return "digit"
    return "other"


LETTER_CLASSES = frozenset(["latin", "hangul", "kana", "han", "deva", "tibt", "jamo"])

# 영/독 + 학술 라틴 상용어 (쓰레기 판별용 — 실제 텍스트는 20~60% 적중, 쓰레기는 <10%)
_COMMON_WORDS = frozenset("""
the of and to in a is that it was for on are as with his they be at one have this
from or had by hot but some what there we can out other were all your when up use
word how said an each she which do their time if will way about many then them so
these her would make like him into has two more see no could go come did my sound
most who over know than call first people may down side been now find any new work
part take get place made live where after back little only round man year came show
every good me give our under name very through just form much great think say help
low line before turn cause same mean differ move right boy old too does tell sentence
set three want air well also play small end put home read hand port large spell add
even land here must big high such follow act why ask men change went light kind off
need house picture try us again animal point mother world near build self earth father
not is are was were been has have had
le la les des du et en une dans par pour sur avec qui que est sont ce cette aux
der die das und ist von zu mit auf für als auch des dem den ein eine einer eines
im am bei nach über unter durch gegen ohne um aus vor zwischen wird werden wurde
nicht oder aber wenn dann noch nur schon sehr kann muss soll wie
chapter section introduction conclusion abstract references bibliography index
university press journal volume study studies research philosophy religion history
buddhist buddhism sanskrit tibetan chinese japanese indian text texts translation
commentary sutra sastra dharma karma nirvana vol trans ed pp cf ibid
""".split())


# ---------------------------------------------------------------- 지표 계산

_LATIN_TOKEN_RE = re.compile(r"[A-Za-zÀ-ɏḀ-ỿ]+")
_VOWEL_RE = re.compile(r"[aeiouyAEIOUYà-üāīū]")

# CJK 본문 문자 (공백 수리 대상): 한자 + 가나 + 장음/반복 기호 + 전각 구두점.
# 한글은 제외 — 한국어 어절 띄어쓰기는 정당하다.
_CJ_CLASS = r"぀-ヿㇰ-ㇿ㐀-䶿一-鿿豈-﫿" \
            r"、-〿！-～ー々"
_CJ_SPACE_RE = re.compile(f"(?<=[{_CJ_CLASS}])[ ](?=[{_CJ_CLASS}])")
_CJ_PAIR_SPACED_RE = re.compile(f"[{_CJ_CLASS}] [{_CJ_CLASS}]")
_CJ_PAIR_TIGHT_RE = re.compile(f"[{_CJ_CLASS}][{_CJ_CLASS}]")


def compute_metrics(body: str, pages: int = 0, sample_cap: int = 60000) -> Dict:
    """본문 텍스트의 품질 지표를 계산한다.

    sample_cap: 앞부분 + 중앙에서 각각 cap/2 만큼만 검사 (대형 파일 속도 확보).
    """
    n_total = len(body)
    if n_total > sample_cap:
        half = sample_cap // 2
        mid = n_total // 2
        sample = body[:half] + body[mid:mid + half]
    else:
        sample = body

    n = len(sample)
    counts: Counter = Counter()
    transitions = 0
    prev_letter_class = None
    for ch in sample:
        c = script_of(ch)
        counts[c] += 1
        if c in LETTER_CLASSES:
            if prev_letter_class is not None and c != prev_letter_class:
                transitions += 1
            prev_letter_class = c

    letters = sum(counts[c] for c in LETTER_CLASSES)
    nonspace = n - counts["sp"]

    shares = {c: (counts[c] / letters if letters else 0.0) for c in LETTER_CLASSES}
    dominant = max(shares, key=shares.get) if letters else "none"

    # 라틴 토큰 지표
    lat_tokens = _LATIN_TOKEN_RE.findall(sample)
    n_lat = len(lat_tokens)
    if n_lat:
        frag_ratio = sum(1 for t in lat_tokens if len(t) <= 2) / n_lat
        dict_hits = sum(1 for t in lat_tokens if t.lower() in _COMMON_WORDS) / n_lat
        vowel_ok = sum(
            1 for t in lat_tokens
            if len(t) >= 3 and 0.15 <= len(_VOWEL_RE.findall(t)) / len(t) <= 0.65
        ) / max(1, sum(1 for t in lat_tokens if len(t) >= 3))
    else:
        frag_ratio = dict_hits = vowel_ok = 0.0

    # CJK 공백 비율: "唯 識" 스타일이 얼마나 많은가
    spaced = len(_CJ_PAIR_SPACED_RE.findall(sample))
    tight = len(_CJ_PAIR_TIGHT_RE.findall(sample))
    cjk_space_ratio = spaced / (spaced + tight) if (spaced + tight) else 0.0

    noise_ratio = (counts["other"] + counts["pua"] + counts["fffd"] + counts["jamo"]) \
        / nonspace if nonspace else 0.0
    alt_rate = transitions / (letters / 1000.0) if letters else 0.0

    cpp = n_total / pages if pages else 0.0

    return {
        "chars": n_total,
        "cpp": round(cpp, 1),
        "share_latin": round(shares.get("latin", 0), 4),
        "share_kana": round(shares.get("kana", 0), 4),
        "share_han": round(shares.get("han", 0), 4),
        "share_hangul": round(shares.get("hangul", 0), 4),
        "share_deva": round(shares.get("deva", 0), 4),
        "share_tibt": round(shares.get("tibt", 0), 4),
        "dominant": dominant,
        "dominant_share": round(shares.get(dominant, 0), 4),
        "noise_ratio": round(noise_ratio, 4),
        "alt_rate": round(alt_rate, 1),
        "frag_ratio": round(frag_ratio, 4),
        "latin_dict_hit": round(dict_hits, 4),
        "latin_vowel_ok": round(vowel_ok, 4),
        "cjk_space_ratio": round(cjk_space_ratio, 4),
        "n_latin_tokens": n_lat,
    }


# ---------------------------------------------------------------- 종합 점수

def quality_score(m: Dict) -> int:
    """0-100 종합 점수. 재OCR best-of 비교의 단일 기준.

    구성: 스크립트 응집(35) + 청결(25) + 구조(25) + 밀도(15)
    """
    coherence = m["dominant_share"]

    cleanliness = 1.0 - min(1.0, m["noise_ratio"] * 4.0)

    # 구조: 라틴 지배 문서는 사전 적중·모음 건전성, CJK/기타는 전환율 역수
    if m["dominant"] == "latin" and m["n_latin_tokens"] >= 30:
        structure = min(1.0, m["latin_dict_hit"] / 0.35) * 0.6 + m["latin_vowel_ok"] * 0.4
        structure *= (1.0 - min(1.0, max(0.0, m["frag_ratio"] - 0.25) * 2.0))
    else:
        structure = 1.0 - min(1.0, m["alt_rate"] / 250.0)

    density = min(1.0, m["cpp"] / 600.0) if m["cpp"] else 0.5

    score = 100.0 * (0.35 * coherence + 0.25 * cleanliness
                     + 0.25 * structure + 0.15 * density)
    return int(round(score))


# ---------------------------------------------------------------- 판정 트리

# 카테고리: OK / FIXABLE_POSTPROC / REOCR_NEEDED / REVIEW
# 라우트:   vision (ja/zh/ko/en/de 세로·가로 전부) / tess_san / tess_bod / probe

def classify(m: Dict, relpath: str = "", status: str = "",
             lang_detected: str = "") -> Tuple[str, str]:
    """지표 → (category, route). 감사 가능한 규칙 트리."""
    prior = path_prior(relpath)

    # 빈 텍스트/극저밀도
    if m["chars"] < 200 or (m["cpp"] and m["cpp"] < 120):
        return "REOCR_NEEDED", _reocr_route(m, prior)

    # 심볼·잡탕 쓰레기
    if m["noise_ratio"] > 0.20 or m["alt_rate"] > 300:
        return "REOCR_NEEDED", _reocr_route(m, prior)

    dom = m["dominant"]
    cjk_share = m["share_han"] + m["share_kana"]
    dict_hit = m["latin_dict_hit"]

    if dom == "deva":
        if m["dominant_share"] >= 0.55 and m["noise_ratio"] < 0.12:
            return "OK", ""
        return "REOCR_NEEDED", "tess_san"

    if prior == "tibetan" and m["share_tibt"] < 0.30:
        return "REOCR_NEEDED", "tess_bod"

    # 일본어/한문: han·kana 개별이 아닌 합산이 latin을 넘으면 CJK 문서
    if cjk_share > m["share_latin"] and cjk_share > 0.30:
        # 세로쓰기 완파형: CJK 문서인데 저품질 라틴 잡음 다량 혼입
        if m["share_latin"] > 0.35 and dict_hit < 0.15:
            return "REOCR_NEEDED", "vision"
        if m["alt_rate"] > 200 and dict_hit < 0.15:
            return "REOCR_NEEDED", "vision"
        if m["cjk_space_ratio"] > 0.40:
            return "FIXABLE_POSTPROC", ""
        return "OK", ""

    if dom == "hangul":
        if m["noise_ratio"] > 0.12 or m["alt_rate"] > 250:
            return "REOCR_NEEDED", "vision"
        return "OK", ""

    if dom == "latin":
        if dict_hit >= 0.28:
            # 정상 서양 텍스트라도 CJK 공백 혼입 가능 (혼합 문서)
            if m["cjk_space_ratio"] > 0.40 and cjk_share > 0.10:
                return "FIXABLE_POSTPROC", ""
            return "OK", ""
        # 쓰레기 신호: 스크립트 잡탕(전환율) — 정상 문서는 alt_rate 한 자리대,
        # 세로쓰기 완파 잡탕은 60~250 (실측)
        if m["alt_rate"] > 60 and dict_hit < 0.15:
            return "REOCR_NEEDED", _reocr_route(m, prior)
        if cjk_share > 0.20 and dict_hit < 0.15:
            return "REOCR_NEEDED", "vision"
        if m["frag_ratio"] > 0.45 or m["latin_vowel_ok"] < 0.50:
            return "REOCR_NEEDED", _reocr_route(m, prior)
        # 깨끗한 비영어 라틴 (불어·독어·로마자 전사 산스크리트 에디션):
        # 사전 적중은 낮지만 응집도 높고 전환율·노이즈 극소
        if m["alt_rate"] <= 25 and m["noise_ratio"] < 0.05 \
                and m["frag_ratio"] < 0.45 and m["latin_vowel_ok"] >= 0.60:
            return "OK", ""
        if dict_hit >= 0.15:
            return "OK", ""
        return "REVIEW", _reocr_route(m, prior)

    return "REVIEW", "probe"


def _reocr_route(m: Dict, prior: str) -> str:
    if prior == "tibetan" or m["share_tibt"] > 0.15:
        return "tess_bod"
    if prior == "devanagari" or m["share_deva"] > 0.15:
        return "tess_san"
    if prior in ("ja", "ko", "zh", "west", "mixed", ""):
        return "vision"
    return "vision"


# 폴더명 → 기대 언어권. Drive 폴더를 정리해 이름이 바뀌면 여기 대신
# indexer/config.yaml 의 ocr.folder_hints 에 새 이름을 추가한다 (기본값과 합쳐짐).
# sidecar 헤더의 relpath는 OCR 당시 경로라서 옛 이름도 계속 남겨 둬야 한다.
DEFAULT_FOLDER_HINTS = {
    "한국어 출판자료": "ko",
    "_東京大学DB": "ja",
    "인도고전철학연구회": "mixed",
}

_folder_hints = None  # type: Optional[list]


def _norm(s: str) -> str:
    # macOS 파일명은 NFD, 설정·소스는 NFC → 비교 전 통일
    return unicodedata.normalize("NFC", s or "").lower()


def set_folder_hints(hints: Optional[Dict[str, str]]) -> None:
    """폴더 힌트를 직접 지정 (None이면 다음 호출 때 config.yaml에서 다시 읽음)."""
    global _folder_hints
    if hints is None:
        _folder_hints = None
        return
    merged = dict(DEFAULT_FOLDER_HINTS)
    merged.update(hints)
    _folder_hints = [(_norm(k), v) for k, v in merged.items() if k]


def _load_folder_hints() -> list:
    """config.yaml의 ocr.folder_hints + 기본값. 프로세스당 한 번 (spawn 워커 포함)."""
    extra = {}
    try:
        import yaml  # 선택 의존성: 없으면 기본값만 사용
        cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
        with open(cfg_path, "r", encoding="utf-8") as fh:
            cfg = yaml.safe_load(fh) or {}
        extra = (cfg.get("ocr") or {}).get("folder_hints") or {}
    except Exception:
        extra = {}
    set_folder_hints({str(k): str(v) for k, v in extra.items()})
    return _folder_hints


def path_prior(relpath: str) -> str:
    """경로에서 기대 언어권 추정."""
    p = _norm(relpath)
    hints = _folder_hints if _folder_hints is not None else _load_folder_hints()
    by_prior = {}
    for needle, prior in hints:
        if needle in p:
            by_prior.setdefault(prior, needle)
    # 우선순위는 기존 규칙 순서를 유지: ko → tibetan → ja → devanagari → 나머지
    if "ko" in by_prior:
        return "ko"
    if "チベット" in p or "tibetan" in p or "/zoukan" in p or "蔵漢" in p:
        return "tibetan"
    if "ja" in by_prior:
        return "ja"
    if "devanagari" in p:
        return "devanagari"
    for prior in by_prior:
        return prior
    return ""


# ---------------------------------------------------------------- CJK 공백 수리

_FFFD_RUN_RE = re.compile("�{2,}")
_BLANK_RUN_RE = re.compile(r"\n{4,}")
_TRAIL_WS_RE = re.compile(r"[ \t]+$", re.M)


def fix_cjk_spacing(text: str) -> str:
    """CJK(한자·가나·전각구두점) 글자 사이 단일 공백 제거.

    - 한글 미적용 (정당한 어절 공백)
    - 연속 공백(2+)·개행은 레이아웃 정보로 보존
    - Latin↔CJK 경계 보존 ("Isvara の" 유지), 숫자↔CJK 경계 보존
    - lookbehind/lookahead가 비소비라 "に お け る" 연쇄도 한 번에 처리됨
    """
    return _CJ_SPACE_RE.sub("", text)


def clean_body(text: str) -> str:
    """보수적 정리: U+FFFD 연속 제거, 과잉 빈 줄 압축, 행 끝 공백 제거."""
    text = _FFFD_RUN_RE.sub("�", text)
    text = _TRAIL_WS_RE.sub("", text)
    text = _BLANK_RUN_RE.sub("\n\n\n", text)
    return text


# ---------------------------------------------------------------- sidecar IO

def split_sidecar(raw: str) -> Tuple[Dict[str, str], str]:
    """sidecar 원문 → (헤더 dict, 본문). 헤더는 '# key: value' 라인들 + '#' 단독 라인 종료."""
    header: Dict[str, str] = {}
    lines = raw.split("\n")
    body_start = 0
    for i, line in enumerate(lines):
        if line.rstrip() == "#":
            body_start = i + 1
            break
        if line.startswith("# ") and ": " in line:
            k, _, v = line[2:].partition(": ")
            header[k.strip()] = v.strip()
        elif not line.startswith("#"):
            # 헤더 없는 구형 sidecar
            body_start = i
            break
    return header, "\n".join(lines[body_start:])


def engine_class(engine: str) -> str:
    """사이드카 머리말의 engine 값 → tess / vision / pdf."""
    e = (engine or "").lower()
    if "vision" in e:
        return "vision"
    if "pdfminer" in e:
        return "pdf"
    return "tess"


def band_of(score: int) -> str:
    """기계 점수대: lo <60 / mid 60~79 / hi ≥80."""
    return "lo" if score < 60 else "mid" if score < 80 else "hi"
