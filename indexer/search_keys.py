"""search_keys.py — 메타데이터 검색용 키와 파일명 해석.

공개 사이트의 메타데이터 검색은 브라우저 안에서 돈다(web/app.js). 브라우저가
하기엔 무거운 변환(한자 독음, 경로 정리, 파일명 해석)을 색인 때 미리 계산해
catalog.sqlite 에 넣는다.

`fold_text` 와 `loose_latin` 은 web/app.js 의 `foldText`, `looseLatin` 과 같은
규칙이어야 한다. tests/fixtures/fold_vectors.json 이 양쪽을 함께 검증한다.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Optional

# ---- 접기 (web/app.js foldText 와 동일) ------------------------------------

_PUNCT_RE = re.compile(
    r"[\s_\-@.,;:!?()\[\]{}<>'\"`‘’“”·・、。/\\+&=~|*#]+")
_COMBINING_RE = re.compile(r"[̀-ͯ]")


def fold_text(s: Optional[str]) -> str:
    """소문자, 로마자 발음부호 제거, 구두점은 공백. 한글·가나 탁점은 그대로."""
    s = unicodedata.normalize("NFKD", s or "")
    s = _COMBINING_RE.sub("", s)          # U+3099 (가나 탁점)는 범위 밖이라 남는다
    s = unicodedata.normalize("NFC", s).lower()
    return _PUNCT_RE.sub(" ", s).strip()


# ---- 느슨한 로마자 표기 (web/app.js looseLatin 과 동일) ---------------------
# Harvard-Kyoto·Velthuis·대중 표기를 한 형태로 모은다:
#   naaTyazaastra = natyasastra = Nāṭyaśāstra,  kRSNa = krishna,  saMskRta ≈ sanskrit

_LOOSE_RULES = [
    (re.compile(r"chh"), "c"),
    (re.compile(r"ch"), "c"),
    (re.compile(r"sh"), "s"),
    (re.compile(r"z"), "s"),
    (re.compile(r"w"), "v"),
    (re.compile(r"x"), "ks"),
    (re.compile(r"aa+"), "a"),
    (re.compile(r"ii+"), "i"),
    (re.compile(r"uu+"), "u"),
    (re.compile(r"ri"), "r"),
    (re.compile(r"[mn](?=[bcdfghjklpqstvxyz])"), "n"),
]
_LATIN_WORD_RE = re.compile(r"[a-z]+")


def loose_latin(folded: str) -> str:
    """`fold_text` 를 거친 문자열의 로마자 단어에 느슨한 표기 규칙을 적용."""
    def one(m: "re.Match[str]") -> str:
        w = m.group(0)
        for rx, rep in _LOOSE_RULES:
            w = rx.sub(rep, w)
        return w
    return _LATIN_WORD_RE.sub(one, folded)


# ---- 한자 → 한글 독음 --------------------------------------------------------

_HANJA_RUN_RE = re.compile(r"[㐀-鿿豈-﫿]+")


def _hanja_table() -> dict:
    try:
        from hanja.table import hanja_table  # type: ignore
        return hanja_table
    except Exception:
        return {}


def hanja_chars(text: str) -> set[str]:
    return set("".join(_HANJA_RUN_RE.findall(text or "")))


def reading_raw(text: str, table: Optional[dict] = None) -> str:
    """글자마다 본음으로 바꾼 독음 (龍樹 → 룡수). 브라우저가 검색어의 한자를
    같은 표로 바꿔 대조한다. 신자체·정자·간체가 같은 독음으로 모인다(仏=佛=불)."""
    table = table if table is not None else _hanja_table()
    return " ".join(
        "".join(table.get(ch, ch) for ch in run)
        for run in _HANJA_RUN_RE.findall(text or ""))


def reading_law(text: str) -> str:
    """두음법칙을 적용한 독음 (龍樹 → 용수). 한글로 입력한 검색어와 대조된다."""
    try:
        import hanja  # type: ignore
    except Exception:
        return ""
    return " ".join(hanja.translate(run, "substitution")
                    for run in _HANJA_RUN_RE.findall(text or ""))


# ---- 검색 키 ----------------------------------------------------------------

_CAMEL_RE = re.compile(r"(?<=[a-z])(?=[A-Z])")


def _dir_below_top(relpath: str, folder: str) -> str:
    """파일이 든 폴더 경로에서 도서관 폴더와 최상위 폴더(폴더 필터로 고르는
    이름)를 뺀 나머지. 최상위 이름을 넣으면 `siva` 가 九大 Śiva ONLINE 의
    모든 파일에 걸린다."""
    d = relpath.rsplit("/", 1)[0] if "/" in relpath else ""
    at = d.find(folder) if folder else -1
    if at >= 0:
        d = d[at + len(folder):]
    return d.strip("/")


def path_key(relpath: str, folder: str) -> str:
    """폴더 경로의 검색 키."""
    return fold_text(_dir_below_top(relpath, folder).replace("/", " "))


def extra_key(name: str, relpath: str, folder: str) -> str:
    """엄격한 키(파일명·경로)에 없는 대체 표기만 모은 키.

    붙은 단어 분리, 느슨한 로마자 표기, 한자 독음(본음·두음법칙).
    """
    strict = (fold_text(name) + " " + path_key(relpath, folder)).strip()
    have = set(strict.split())
    out: list[str] = []
    seen: set[str] = set()

    def add(text: str) -> None:
        for tok in text.split():
            if tok not in have and tok not in seen:
                seen.add(tok)
                out.append(tok)

    add(fold_text(_CAMEL_RE.sub(" ", name)))
    add(loose_latin(strict))
    add(loose_latin(fold_text(_CAMEL_RE.sub(" ", name))))
    source = name + " " + _dir_below_top(relpath, folder).replace("/", " ")
    add(reading_law(source))
    add(reading_raw(source))
    return " ".join(out)


# ---- 파일 종류 --------------------------------------------------------------

KIND_BY_EXT = {
    ".pdf": "pdf", ".djvu": "djvu", ".djv": "djvu", ".epub": "epub",
    ".doc": "doc", ".docx": "doc", ".rtf": "doc", ".hwp": "hwp", ".hwpx": "hwp",
    ".txt": "txt", ".zip": "archive", ".rar": "archive", ".7z": "archive",
    ".chm": "chm",
}
IMAGE_EXTS = {".tif", ".tiff", ".jpg", ".jpeg", ".png", ".gif", ".bmp"}
IMAGE_FOLDER_MIN = 20
# 낱개로 올리면 결과를 어지럽히는 파일들: 폴더(묶음) 단위 한 건으로 등록한다.
MEDIA_EXTS = {
    "audio-folder": {".mp3", ".wav", ".m4a", ".wma", ".ogg", ".flac", ".aac"},
    "web-folder": {".htm", ".html"},
}
MEDIA_FOLDER_MIN = 5
FOLDER_KINDS = ("image-folder", "audio-folder", "web-folder")


def kind_of(filename: str) -> str:
    m = re.search(r"\.[A-Za-z0-9]+$", filename or "")
    return KIND_BY_EXT.get(m.group(0).lower(), "file") if m else "file"


def strip_ext(filename: str) -> str:
    m = re.search(r"\.[A-Za-z0-9]{1,5}$", filename or "")
    if m and m.group(0).lower() in KIND_BY_EXT:
        return filename[: m.start()]
    return filename


# ---- 파일명 해석 ------------------------------------------------------------
# 도서관에서 실제로 쓰이는 이름 규칙만 보수적으로 해석한다. 맞지 않으면 빈 결과.

_YEAR = r"(?:1[5-9]\d\d|20[0-2]\d)"
_CJK = r"぀-ヿ㐀-鿿가-힣"

# 저자[_漢字名]_연도[a]@제목           Nomura_野村隆_2003@竜光院の瑜祇塔
_P_AT = re.compile(
    rf"^(?P<a>[^_@]+?)(?:_(?P<n>[{_CJK}][^_@]*))?_(?P<y>{_YEAR})[a-z]?@(?P<t>.+)$")
# 저자[_漢字名]_연도[a]                Mimaki_1982b, Ishoda_磯田ひろ文_2000
_P_AY = re.compile(
    rf"^(?P<a>[A-Za-z][A-Za-z.\- ]*?)(?:,\s*(?P<g>[A-Za-z.\- ]+?))?"
    rf"(?:_(?P<n>[{_CJK}][^_@]*))?_(?P<y>{_YEAR})[a-z]?$")
# 성_이니셜_연도[a][_번호][_PDF]       Yano_Mi_1976_1764, Sanderson_A_1992_598
_P_AIY = re.compile(
    rf"^(?P<a>[A-Za-z][A-Za-z\-]+)_(?P<g>[A-Za-z]{{1,3}}(?:_[A-Za-z]{{1,2}})?)_"
    rf"(?P<y>{_YEAR})[a-z]?(?:_\.?\d+)?(?:_PDF)?$")
# 저자 연도[a] 제목 (함형석 연구실적)   함형석 2013a 성언량의 비량귀속 …
_P_SP = re.compile(rf"^(?P<a>[{_CJK}]{{2,5}}) (?P<y>{_YEAR})[a-z]? (?P<t>.+)$")


def parse_filename(filename: str) -> dict:
    """→ {"author", "year", "title"} (해석 못 한 항목은 빈 값)."""
    stem = unicodedata.normalize("NFC", strip_ext(filename or "")).strip()
    out = {"author": "", "year": None, "title": ""}

    def names(a: str, given: Optional[str] = None, native: Optional[str] = None) -> str:
        a = a.strip().replace("_", " ")
        if given:
            a = f"{a}, {given.strip().replace('_', ' ')}"
        if native:
            a = f"{a} ({native.strip()})"
        return a

    m = _P_AT.match(stem)
    if m:
        out.update(author=names(m["a"], native=m["n"]), year=int(m["y"]),
                   title=m["t"].replace("_", " ").strip())
        return out
    m = _P_AIY.match(stem)
    if m:
        out.update(author=names(m["a"], given=m["g"]), year=int(m["y"]))
        return out
    m = _P_AY.match(stem)
    if m:
        # `Sivastotravali_1964` 은 제목_연도다. 성만 있고 이름·한자명이 없으면
        # 저자인지 알 수 없으므로 연도만 취한다.
        sure = bool(m["g"] or m["n"])
        out.update(author=names(m["a"], given=m["g"], native=m["n"]) if sure else "",
                   year=int(m["y"]))
        return out
    m = _P_SP.match(stem)
    if m:
        out.update(author=m["a"], year=int(m["y"]), title=m["t"].strip())
        return out
    return out


# ---- 감사용: 정보가 있는 단어 ------------------------------------------------

_INFO_LATIN = re.compile(r"[a-z]{3,}")
_INFO_CJK = re.compile(rf"[{_CJK}]{{2,}}")


def info_tokens(key: str) -> list[str]:
    """검색에 쓸 만한 단어: 3자 이상 로마자 단어, 또는 2자 이상 한글·한자·가나."""
    return [w for w in key.split()
            if _INFO_LATIN.fullmatch(w) or _INFO_CJK.search(w)]


# ---- 별칭 사전·수동 보정 (data/authority/) -----------------------------------

_ASCII_WORD_RE = re.compile(r"[a-z0-9]+")


def is_trigger_only(folded: str) -> bool:
    """너무 짧아서 다른 자료를 찾는 표기로는 쓰지 않는 별칭 (PV, NB, 基).
    검색어로 쳤을 때 인식만 한다. web/app.js aliasTriggerOnly 와 같은 규칙."""
    s = folded.replace(" ", "")
    if _ASCII_WORD_RE.fullmatch(s):
        return len(s) <= 3
    return len(s) <= 1


def load_aliases(path) -> list[tuple[str, list[str]]]:
    """aliases.tsv → [(종류, [표기, …]), …]. 없는 파일이면 빈 목록."""
    out: list[tuple[str, list[str]]] = []
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return out
    for line in lines:
        line = unicodedata.normalize("NFC", line).strip()
        if not line or line.startswith("#") or "\t" not in line:
            continue
        kind, rest = line.split("\t", 1)
        forms, seen = [], set()
        for f in rest.split("|"):
            f = f.strip()
            k = fold_text(f)
            if k and k not in seen:
                seen.add(k)
                forms.append(f)
        if len(forms) >= 2:
            out.append((kind.strip(), forms))
    return out


def duplicate_heads(aliases) -> list[str]:
    """First spellings shared by two lines. Topic tags name a line by its first
    spelling (data/doc_topics.tsv), so only the later line would get them."""
    seen, dup = set(), []
    for _kind, forms in aliases:
        if forms[0] in seen and forms[0] not in dup:
            dup.append(forms[0])
        seen.add(forms[0])
    return dup


def alias_hidden_forms(forms: list[str]) -> list[str]:
    """한자 표기의 두음법칙 독음(龍樹 → 용수) 가운데 줄에 없는 것.
    화면에는 안 보이지만 한글로 친 검색어를 같은 줄로 이어 준다."""
    have = {fold_text(f) for f in forms}
    out: list[str] = []
    for f in forms:
        if not _HANJA_RUN_RE.fullmatch(f.replace(" ", "")):
            continue
        r = fold_text(reading_law(f))
        if r and r not in have and not _HANJA_RUN_RE.search(r):
            have.add(r)
            out.append(r)
    return out


def alias_search_forms(form: str, table: Optional[dict] = None) -> list[str]:
    """한 표기를 자료에서 찾을 때 쓰는 키들 (엄격, 느슨한 로마자, 한자 본음)."""
    f = fold_text(form)
    if not f or is_trigger_only(f):
        return []
    out = [f]
    loose = loose_latin(f)
    if loose != f:
        out.append(loose)
    if _HANJA_RUN_RE.search(f):
        table = table if table is not None else _hanja_table()
        raw = "".join(table.get(ch, ch) for ch in f)
        if raw != f:
            out.append(raw)
    return out


def load_overrides(path) -> dict[str, dict]:
    """overrides.tsv → {id: {"title", "authors", "year", "note"}}."""
    out: dict[str, dict] = {}
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return out
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        cols = [unicodedata.normalize("NFC", c).strip() for c in line.split("\t")]
        cols += [""] * (5 - len(cols))
        if cols[0] in ("", "id"):
            continue
        year = int(cols[3]) if re.fullmatch(r"\d{4}", cols[3]) else None
        out[cols[0]] = {"title": cols[1], "authors": cols[2], "year": year, "note": cols[4]}
    return out
