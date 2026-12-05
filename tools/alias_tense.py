#!/usr/bin/env python3
"""alias_tense.py — 별칭 사전의 산스크리트·팔리 표기에 한글 된소리 음사를 더한다.

한국 인도학·불교학의 관행대로 무성 무기음을 된소리로 적는다:
  k → ㄲ, c → ㅉ, ṭ·t → ㄸ, p → ㅃ, s → ㅆ   (kh ch ṭh th ph 는 ㅋ ㅊ ㅌ ㅌ ㅍ)
  Candrakīrti → 짠드라끼르띠, Pramāṇavārttika → 쁘라마나바릇띠까,
  Kathāsaritsāgara → 까타싸릿싸가라, Vātsyāyana → 바쯔야야나

  python tools/alias_tense.py            # 무엇이 더해질지 보여 주기만 한다
  python tools/alias_tense.py --write    # data/authority/aliases.tsv 에 더한다

이미 있는 음사(찬드라키르티)는 그대로 두고 줄 끝에 덧붙인다. 다시 돌려도 같은
표기를 두 번 넣지 않는다. 산스크리트·팔리가 아닌 로마자 표기(티벳어, 한어 병음,
영어, 약호)는 건너뛴다. 새 줄을 손으로 더했을 때도 이 도구를 다시 돌리면 된다.
"""
from __future__ import annotations

import argparse
import re
import sys
import unicodedata
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "indexer"))

import search_keys as sk  # noqa: E402

ONSETS = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
VOWELS = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
CODAS = [""] + list("ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ")

CONS = {
    "k": "ㄲ", "kh": "ㅋ", "g": "ㄱ", "gh": "ㄱ", "ṅ": "ㅇ",
    "c": "ㅉ", "ch": "ㅊ", "j": "ㅈ", "jh": "ㅈ", "ñ": "ㄴ",
    "ṭ": "ㄸ", "ṭh": "ㅌ", "ḍ": "ㄷ", "ḍh": "ㄷ", "ṇ": "ㄴ",
    "t": "ㄸ", "th": "ㅌ", "d": "ㄷ", "dh": "ㄷ", "n": "ㄴ",
    "p": "ㅃ", "ph": "ㅍ", "b": "ㅂ", "bh": "ㅂ", "m": "ㅁ",
    "r": "ㄹ", "l": "ㄹ", "ḷ": "ㄹ", "v": "ㅂ", "s": "ㅆ", "ś": "ㅅ", "ṣ": "ㅅ", "h": "ㅎ",
}
STOPS = {"k", "kh", "g", "gh", "c", "ch", "j", "jh", "ṭ", "ṭh", "ḍ", "ḍh",
         "t", "th", "d", "dh", "p", "ph", "b", "bh"}
STOP_CODA = {"k": "ㄱ", "kh": "ㄱ", "g": "ㄱ", "gh": "ㄱ", "p": "ㅂ", "ph": "ㅂ", "b": "ㅂ", "bh": "ㅂ"}
NASAL_CODA = {"n": "ㄴ", "ṇ": "ㄴ", "ñ": "ㄴ", "m": "ㅁ", "ṅ": "ㅇ"}
SIBILANT = {"ś", "ṣ"}
VOW = {"a": "ㅏ", "ā": "ㅏ", "i": "ㅣ", "ī": "ㅣ", "u": "ㅜ", "ū": "ㅜ",
       "e": "ㅔ", "o": "ㅗ", "ai": "ㅏ", "au": "ㅏ"}
GLIDE = {"ㅏ": "ㅑ", "ㅜ": "ㅠ", "ㅗ": "ㅛ", "ㅔ": "ㅖ", "ㅣ": "ㅣ"}
SECOND = {"ai": "이", "au": "우"}
UNITS = sorted(list(CONS) + list(VOW) + ["ṛ", "ṝ", "ṃ", "ṁ", "ḥ", "y"], key=len, reverse=True)
TOKEN_RE = re.compile("|".join(map(re.escape, UNITS)))


def _compose(onset: str, vowel: str, coda: str = "") -> str:
    return chr(0xAC00 + (ONSETS.index(onset) * 21 + VOWELS.index(vowel)) * 28 + CODAS.index(coda))


def _with_coda(syl: str, coda: str) -> str:
    code = ord(syl) - 0xAC00
    return chr(0xAC00 + code - code % 28 + CODAS.index(coda))


def _open(syl: str) -> bool:
    return "가" <= syl <= "힣" and (ord(syl) - 0xAC00) % 28 == 0


def word_to_hangul(word: str) -> str:
    """한 낱말(IAST) → 한글. 옮길 수 없는 글자가 있으면 빈 문자열."""
    w = unicodedata.normalize("NFC", word.lower())
    toks, pos = [], 0
    while pos < len(w):
        m = TOKEN_RE.match(w, pos)
        if not m:
            return ""
        toks.append(m.group(0))
        pos = m.end()
    out: list[str] = []

    def is_vowel(i: int) -> bool:
        return i < len(toks) and (toks[i] in VOW or toks[i] in ("ṛ", "ṝ"))

    def add_coda(c: str, filler: str) -> None:
        if out and _open(out[-1]):
            out[-1] = _with_coda(out[-1], c)
        else:
            out.append(filler)

    i = 0
    while i < len(toks):
        t = toks[i]
        nxt = toks[i + 1] if i + 1 < len(toks) else ""
        if t in VOW or t in ("ṛ", "ṝ") or t == "y":
            onset, glide = "ㅇ", False
            if t == "y":
                if not is_vowel(i + 1):
                    out.append("이")
                    i += 1
                    continue
                glide, i, t = True, i + 1, toks[i + 1]
            if t in ("ṛ", "ṝ"):
                out.append("리")
            else:
                v = VOW[t]
                out.append(_compose(onset, GLIDE[v] if glide else v))
                if t in SECOND:
                    out.append(SECOND[t])
            i += 1
            continue
        if t in ("ṃ", "ṁ"):
            coda = ("ㅇ" if nxt in ("k", "kh", "g", "gh") else
                    "ㄴ" if nxt in ("c", "ch", "j", "jh", "t", "th", "d", "dh", "ṭ", "ṭh", "ḍ", "ḍh") else "ㅁ")
            add_coda(coda, "ㅁ")
            i += 1
            continue
        if t == "ḥ":
            i += 1
            continue
        # A consonant: what follows decides its shape.
        j = i + 1
        glide = j < len(toks) and toks[j] == "y" and is_vowel(j + 1) and toks[j + 1] in VOW
        palatal = t == "ñ" and j < len(toks) and toks[j] in VOW      # jñā → 즈냐
        if glide and t == "r":                       # ārya → 아리야
            out.append("리")
            i += 1
            continue
        if glide:
            j += 1
        if j < len(toks) and toks[j] in VOW:
            v = VOW[toks[j]]
            onset = CONS[t]
            if t in SIBILANT:                        # śa 샤, śi 쉬, śu 슈
                syl = _compose("ㅅ", "ㅟ" if v == "ㅣ" else GLIDE[v])
            else:
                syl = _compose(onset, GLIDE[v] if glide or palatal else v)
            if t in ("l", "ḷ") and out and _open(out[-1]):   # Kumārila → 꾸마릴라
                out[-1] = _with_coda(out[-1], "ㄹ")
            out.append(syl)
            if toks[j] in SECOND:
                out.append(SECOND[toks[j]])
            i = j + 1
            continue
        if j < len(toks) and toks[j] in ("ṛ", "ṝ") and not glide:
            out.append(_compose(CONS[t], "ㅠ" if t in SIBILANT else "ㅡ"))   # kṛ → 끄리
            i += 1
            continue
        # No vowel follows.
        s_onset = nxt == "s" and is_vowel(i + 2)       # sarit-sāgara → 릿싸
        if t == "t" and nxt == "s" and not s_onset:    # Vātsyāyana → 바쯔야야나
            out.append("쯔")
            i += 2
            continue
        if t in NASAL_CODA and (nxt in CONS or not nxt):
            add_coda(NASAL_CODA[t], _compose(CONS[t], "ㅡ"))
        elif t in STOPS and (nxt in STOPS or s_onset or not nxt):
            add_coda(STOP_CODA.get(t, "ㅅ"), _compose(CONS[t], "ㅡ"))        # buddha → 붓다
        elif t in ("l", "ḷ"):
            add_coda("ㄹ", "르")
        elif t in SIBILANT:
            out.append("슈")
        elif t == "s":
            out.append("스")
        else:
            out.append(_compose(CONS[t], "ㅡ"))
        i += 1
    return "".join(out)


# Latin spellings that are not Sanskrit or Pali, by the first form of their line.
NOT_INDIC_LINES = {
    "Xuanzang", "Kuiji", "Wŏnhyo", "Wŏnch'ŭk", "Kūkai", "Tsong kha pa", "Bu ston",
    "Sa skya Paṇḍita", "rGyal tshab", "mKhas grub", "Cheng weishi lun", "Lam rim chen mo",
    "Taishō", "Kokuyaku issaikyō", "Kangyur", "Tengyur", "Derge", "Peking", "Narthang",
    "Cone", "Tibetan", "Manuscript", "Dictionary",
}
NOT_INDIC_FORMS = {
    "heart sutra", "lotus sutra", "buddhist epistemology", "emptiness",
    "dependent origination", "two truths", "sanskrit grammar", "jainism", "saivism",
    "vaisnavism", "vedic", "poetics", "lexicon", "dazhidulun", "upanishad", "rigveda",
    "pras",
}
HANGUL_RE = re.compile(r"[가-힣]")


def tense_form(form: str) -> str:
    """별칭 한 표기의 된소리 음사. 산스크리트·팔리 표기가 아니면 빈 문자열."""
    f = unicodedata.normalize("NFC", form.strip())
    if not re.fullmatch(r"[A-Za-zÀ-ſḀ-ỿ' \-]+", f):
        return ""
    if not f[0].isupper():                 # Tibetan (Wylie) is written in lower case here
        return ""
    if any(sum(ch.isupper() for ch in w) > 1 for w in f.split()):   # AKBh, PVin, MMK
        return ""
    plain = sk.fold_text(f)
    if sk.is_trigger_only(plain) or len(plain.replace(" ", "")) < 4:
        return ""
    if plain in NOT_INDIC_FORMS:
        return ""
    words = [word_to_hangul(w) for w in re.split(r"[ \-]+", f.replace("'", "")) if w]
    return "" if not words or not all(words) else "".join(words)


def plan(path: Path) -> list[tuple[int, str, list[str]]]:
    """→ [(줄 번호, 대표 표기, 더할 표기들)]"""
    out = []
    for no, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
        if not line.strip() or line.startswith("#") or "\t" not in line:
            continue
        forms = [f.strip() for f in line.split("\t", 1)[1].split("|") if f.strip()]
        if not forms or forms[0] in NOT_INDIC_LINES:
            continue
        have = {sk.fold_text(f) for f in forms}
        add = []
        for f in forms:
            t = tense_form(f)
            if t and sk.fold_text(t) not in have:
                have.add(sk.fold_text(t))
                add.append(t)
        if add:
            out.append((no, forms[0], add))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--aliases", default=str(REPO / "data" / "authority" / "aliases.tsv"))
    ap.add_argument("--write", action="store_true", help="파일에 실제로 더한다")
    args = ap.parse_args(argv)
    path = Path(args.aliases)
    todo = plan(path)
    for _, first, add in todo:
        print(f"{first}\t+ {' | '.join(add)}")
    print(f"{len(todo)}줄에 된소리 표기 {sum(len(a) for _, _, a in todo)}개"
          + (" 추가" if args.write else " (보기만 함: --write 로 반영)"))
    if args.write and todo:
        lines = path.read_text(encoding="utf-8").splitlines()
        for no, _, add in todo:
            lines[no] = lines[no].rstrip() + " | " + " | ".join(add)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
