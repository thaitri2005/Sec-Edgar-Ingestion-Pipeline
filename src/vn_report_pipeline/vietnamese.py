"""Vietnamese syllable validation and legacy-font (TCVN3, VNI) transcoding.

`syllable_validity` scores how much of a text is made of well-formed Vietnamese
syllables. It checks spelling against the phonotactic grammar below rather than
a word list, so it works as an unsupervised quality signal for native text
layers and OCR output. `transcode_legacy` and `detect_legacy_encoding` repair
text set in pre-Unicode fonts, which PDF extraction returns as the Latin-1
characters of the font's code points ("C«ng ty", "Coâng ty").
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

__all__ = [
    "detect_legacy_encoding",
    "is_valid_syllable",
    "syllable_validity",
    "transcode_legacy",
]


# --------------------------------------------------------------------------
# Syllable grammar
# --------------------------------------------------------------------------

# Combining marks for: no tone, sắc, huyền, hỏi, ngã, nặng.
_TONE_MARKS = ("", "\u0301", "\u0300", "\u0309", "\u0303", "\u0323")
_SAC, _NANG = 1, 5
_VOWELS = "aăâeêioôơuưy"
_CONSONANTS = "bcdđghklmnpqrstvx"

# Every lowercase letter a syllable may contain -> (letter without tone, tone).
_LETTERS: dict[str, tuple[str, int]] = {ch: (ch, 0) for ch in _CONSONANTS}
for _vowel in _VOWELS:
    for _tone, _mark in enumerate(_TONE_MARKS):
        _LETTERS[unicodedata.normalize("NFC", _vowel + _mark)] = (_vowel, _tone)

# Rhymes as (vowel spelling, finals, tone slots if open, tone slots if closed).
# An empty slot field means the rhyme cannot be open (ă, â and the diphthongs
# spelled iê/yê/uô/ươ need a final; ia/ua/ưa are their open spellings) or
# cannot take a final. Slots are the vowel letters allowed to carry the tone.
_PLAIN_RHYMES = (
    ("a", "c ch m n ng nh p t i y o u", "0", "0"),
    ("ă", "c m n ng p t", "", "0"),
    ("â", "c m n ng p t y u", "", "0"),
    ("e", "c m n ng p t o", "0", "0"),
    ("ê", "ch m n nh p t u", "0", "0"),
    ("i", "ch m n nh p t u", "0", "0"),
    ("y", "", "0", ""),
    ("o", "c m n ng p t i", "0", "0"),
    ("oo", "c ng", "", "01"),  # loanwords: boong, xoong, soóc
    ("ô", "c m n ng p t i", "0", "0"),
    ("ơ", "m n p t i", "0", "0"),
    ("u", "c m n ng p t i", "0", "0"),
    ("ư", "c m n ng t i u", "0", "0"),
    ("ia", "", "0", ""),
    ("iê", "c m n ng p t u", "", "1"),
    ("yê", "c m n ng p t u", "", "1"),
    ("ua", "", "0", ""),
    ("uô", "c m n ng p t i", "", "1"),
    ("ưa", "", "0", ""),
    ("ươ", "c m n ng p t i u", "", "1"),
)
# Rhymes that open with the medial glide, spelled o before a/ă/e and u
# elsewhere. Open oa/oe/uy accept the tone on either letter ("hoà" and "hòa"
# are both current spellings); closed ones put it on the main vowel.
_MEDIAL_RHYMES = (
    ("oa", "c ch m n ng nh p t i y o", "01", "1"),
    ("oă", "c m n ng p t", "", "1"),
    ("oe", "n t o", "01", "1"),
    ("uâ", "n ng t y", "", "1"),
    ("uê", "ch nh", "1", "1"),
    ("uy", "ch nh p t u", "01", "1"),
    ("uơ", "", "1", ""),
    ("uyê", "n t", "", "2"),
    ("uya", "", "1", ""),
)
_INITIALS = "b c ch d đ g gh gi h k kh l m n ng ngh nh p ph r s t th tr v x".split()
_STOP_FINALS = frozenset({"c", "ch", "p", "t"})
_LABIALS = frozenset({"b", "m", "p", "ph", "v"})


def _rhyme_forms(entry: tuple[str, str, str, str]):
    """Yield (spelling, tone slots, has stop final) for one rhyme entry."""
    vowels, finals, open_slots, closed_slots = entry
    if open_slots:
        yield vowels, open_slots, False
    for final in finals.split():
        yield vowels + final, closed_slots, final in _STOP_FINALS


def _initial_allows(initial: str, vowels: str, medial: bool) -> bool:
    """Apply the spelling rules that tie an initial to the following vowel."""
    if initial == "":
        return not vowels.startswith("iê")  # written yê without an initial
    if vowels.startswith("yê"):
        return False
    if initial == "k":
        return not medial and vowels.startswith(("i", "e", "ê", "y"))
    if initial in ("gh", "ngh"):
        return not medial and vowels.startswith(("i", "e", "ê"))
    if initial in ("c", "g", "ng"):
        if vowels.startswith(("i", "e", "ê", "y")):
            return False
        return not (medial and initial == "c")  # c + glide is written qu
    if initial == "gi":
        # gi + i collapses to "gi", handled separately below.
        return not medial and not vowels.startswith(("i", "y"))
    # Labial initials never take the medial glide.
    return not (medial and initial in _LABIALS)


def _build_syllables() -> dict[str, tuple[frozenset[int], bool]]:
    """Expand the grammar into toneless spellings -> (tone positions, stop)."""
    table: dict[str, tuple[set[int], bool]] = {}

    def add(initial: str, entry: tuple[str, str, str, str]) -> None:
        for rhyme, slots, stop in _rhyme_forms(entry):
            positions, old_stop = table.get(initial + rhyme, (set(), False))
            positions.update(len(initial) + int(slot) for slot in slots)
            table[initial + rhyme] = (positions, stop or old_stop)

    for initial in ["", *_INITIALS]:
        for entries, medial in ((_PLAIN_RHYMES, False), (_MEDIAL_RHYMES, True)):
            for entry in entries:
                if _initial_allows(initial, entry[0], medial):
                    add(initial, entry)
    # gi + i and gi + iê share the i: "gì", "gìn", "giếng".
    for entry in _PLAIN_RHYMES:
        if entry[0] in ("i", "iê"):
            add("g", entry)
    # After q the glide is always written u and belongs to the initial "qu":
    # quả, quăn, que, quân, quê, quý/quí, quơ, quyết, quốc.
    def drop_medial(slots: str) -> str:
        return "".join(str(int(slot) - 1) for slot in slots if slot != "0")

    for vowels, finals, open_slots, closed_slots in _MEDIAL_RHYMES:
        add("qu", (vowels[1:], finals, drop_medial(open_slots), drop_medial(closed_slots)))
    add("qu", ("i", "ch nh t u", "0", "0"))
    add("qu", ("ô", "c", "", "0"))
    return {spelling: (frozenset(pos), stop) for spelling, (pos, stop) in table.items()}


_SYLLABLES = _build_syllables()


def _strip_marks(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.replace("đ", "d").replace("Đ", "D"))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


# ASCII skeletons of valid syllables ("thuong" for "thường").
_SKELETONS = frozenset(_strip_marks(spelling) for spelling in _SYLLABLES)


@lru_cache(maxsize=65536)
def is_valid_syllable(token: str) -> bool:
    """Return True if ``token`` is a phonotactically valid Vietnamese syllable.

    Case-insensitive. Requires at most one tone mark, placed on the vowel
    nucleus (or on the medial of open oa/oe/uy), and sắc or nặng tone on
    syllables that end in c, ch, p, or t.
    """
    word = unicodedata.normalize("NFC", token).lower()
    plain: list[str] = []
    tone, tone_at = 0, -1
    for index, ch in enumerate(word):
        info = _LETTERS.get(ch)
        if info is None:
            return False
        base, mark = info
        if mark:
            if tone:
                return False
            tone, tone_at = mark, index
        plain.append(base)
    entry = _SYLLABLES.get("".join(plain))
    if entry is None:
        return False
    positions, stop = entry
    if tone and tone_at not in positions:
        return False
    return not stop or tone in (_SAC, _NANG)


# --------------------------------------------------------------------------
# Text-quality metric
# --------------------------------------------------------------------------

# Word characters plus the Latin-1 symbols legacy fonts use for letters, so
# "C«ng" stays one (invalid) token instead of splitting into "C" and "ng".
_TOKEN = re.compile(r"[\w\u00a1-\u00bf\u00d7\u00f7\u2212\u0300-\u036f]+")
# OCR of an unrecognised font turns ê/ô into 6 inside words: "ni6n", "c6ng".
_DIGIT_IN_WORD = re.compile(r"[^\W\d_]\d+[^\W\d_]")
# ...and ươ into "ud" before the final: "thudng", "dudc", "nudc".
_D_FOR_VOWEL = re.compile(r"(?<=[aeiouy])d(?=[a-z])")
# Acronyms such as TNHH, HĐQT, BĐS and the currency abbreviation "đ".
_ABBREVIATION = re.compile(r"[b-df-hj-np-tv-xzđ]+", re.IGNORECASE)


def _classify(token: str) -> str | None:
    """Return "valid", "ascii", "invalid", or None for non-word tokens."""
    if not any(ch.isalpha() for ch in token):
        return None
    if any(ch.isdigit() or ch == "_" for ch in token):
        garbled = any(
            match.group()[0].islower() or match.group()[-1].islower()
            for match in _DIGIT_IN_WORD.finditer(token)
        )
        return "invalid" if garbled else None
    if is_valid_syllable(token):
        return "valid"
    if token.isascii() or _ABBREVIATION.fullmatch(token):
        lower = token.lower()
        repaired = _D_FOR_VOWEL.sub("o", lower)
        if repaired != lower and repaired in _SKELETONS:
            return "invalid"
        return "ascii"
    return "invalid"


def syllable_validity(text: str) -> dict[str, float | int]:
    """Score how much of ``text`` consists of valid Vietnamese syllables.

    Tokens are split on whitespace and punctuation. Each token with letters
    and no digits is one of:

    - ``vietnamese_valid``: a valid syllable (including toneless ASCII ones
      such as "cong", "the", "ROA", which are well-formed Vietnamese);
    - ``ascii_word``: other ASCII words, acronyms, and consonant-only
      abbreviations (TNHH, HĐQT) - English or names, not evidence either way;
    - ``invalid``: everything else - legacy-font text ("C«ng", "Coâng"),
      glued syllables ("trịdoanh"), and the ASCII garbage that OCR of an
      unrecognised font produces ("thudng", "ni6n").

    ``ratio`` = vietnamese_valid / (vietnamese_valid + invalid), so English
    and names neither help nor hurt; it is 0.0 when there is nothing to score.
    ``ascii_share`` = ascii_word / alphabetic_tokens flags mostly-English text.
    """
    counts = {"valid": 0, "ascii": 0, "invalid": 0}
    tokens = 0
    for match in _TOKEN.finditer(unicodedata.normalize("NFC", text)):
        tokens += 1
        kind = _classify(match.group())
        if kind is not None:
            counts[kind] += 1
    alphabetic = sum(counts.values())
    scored = counts["valid"] + counts["invalid"]
    return {
        "tokens": tokens,
        "alphabetic_tokens": alphabetic,
        "vietnamese_valid": counts["valid"],
        "ascii_word": counts["ascii"],
        "invalid": counts["invalid"],
        "ratio": counts["valid"] / scored if scored else 0.0,
        "ascii_share": counts["ascii"] / alphabetic if alphabetic else 0.0,
    }


# --------------------------------------------------------------------------
# Legacy encodings
# --------------------------------------------------------------------------

# TCVN3 (ABC, .VnTime): one Latin-1 code point per precomposed letter. Only
# Ă Â Ê Ô Ơ Ư Đ have uppercase slots; the .VnTimeH capital fonts draw the
# other capitals at the lowercase code points.
_TCVN3 = dict(
    zip(
        "¸µ¶·¹" "¨¾»¼½Æ" "©ÊÇÈÉË" "ÐÌÎÏÑ" "ªÕÒÓÔÖ" "Ý×ØÜÞ" "ãßáâä" "«èåæçé"
        "¬íêëìî" "óïñòô" "\u00adøõö÷ù" "ýúûüþ" "®" "¡¢£¤¥¦§",
        "áàảãạ" "ăắằẳẵặ" "âấầẩẫậ" "éèẻẽẹ" "êếềểễệ" "íìỉĩị" "óòỏõọ" "ôốồổỗộ"
        "ơớờởỡợ" "úùủũụ" "ưứừửữự" "ýỳỷỹỵ" "đ" "ĂÂÊÔƠƯĐ",
        strict=True,
    )
)
# Some PDF producers name the ư glyph (code point 0xAD, soft hyphen) "minus".
_TCVN3["\u2212"] = "ư"

# VNI (VNI-Windows): an ASCII base letter followed by accent characters, plus
# a few single-character letters. Capital accents (Ù, Â, ...) mean the same as
# the small ones; the base letter carries the case.
_VNI_LETTERS = {
    "ô": "ơ", "Ô": "Ơ", "ö": "ư", "Ö": "Ư", "ñ": "đ", "Ñ": "Đ",
    "í": "í", "Í": "Í", "ì": "ì", "Ì": "Ì", "æ": "ỉ", "Æ": "Ỉ",
    "ó": "ĩ", "Ó": "Ĩ", "ò": "ị", "Ò": "Ị", "î": "ỵ", "Î": "Ỵ",
}  # fmt: skip
_CIRCUMFLEX, _BREVE = "\u0302", "\u0306"
_VNI_TONES = dict(zip("ùøûõï", _TONE_MARKS[1:], strict=True))
_VNI_CIRCUMFLEX = dict(zip("âáàåãä", _TONE_MARKS, strict=True))
_VNI_BREVE = dict(zip("êéèúüë", _TONE_MARKS, strict=True))

_ENCODINGS = ("tcvn3", "vni")
# Letters plus every Latin-1 symbol, so TCVN3 words like "®Õn" stay whole.
_LEGACY_TOKEN = re.compile(r"(?:[^\W\d_]|[\u00a1-\u00bf\u00d7\u00f7\u2212])+")
_LATIN1_WORD = re.compile(r"[\u0000-\u00ff\u2212]+")
# Symbols too common as punctuation to read as a one-letter TCVN3 word.
_PUNCTUATION_SYMBOLS = frozenset("\u2212\u00d7\u00f7\u00b7")


def _vni_marks(accent: str, previous: str) -> str | None:
    """Return the combining marks ``accent`` adds to ``previous``, if any."""
    base, tone = _LETTERS.get(previous.lower(), ("", 0))
    if not base or base not in _VOWELS:
        return None
    accent = accent.lower()
    if accent in _VNI_TONES:
        return None if tone else _VNI_TONES[accent]
    if accent in _VNI_CIRCUMFLEX and base in "aeo" and not tone:
        return _CIRCUMFLEX + _VNI_CIRCUMFLEX[accent]
    if accent in _VNI_BREVE and base == "a" and not tone:
        return _BREVE + _VNI_BREVE[accent]
    return None


def _decode_vni_with(token: str, displaced: bool) -> str:
    out: list[str] = []
    for ch in token:
        # Some PDFs order zero-width accent glyphs one letter late ("tanêg",
        # "Baoû" for "tăng", "Bảo"); in that mode the accent belongs to the
        # letter before the previous one.
        target = len(out) - (2 if displaced and len(out) >= 2 else 1)
        marks = _vni_marks(ch, out[target]) if target >= 0 else None
        if marks is not None:
            out[target] = unicodedata.normalize("NFC", out[target] + marks)
        else:
            out.append(_VNI_LETTERS.get(ch, ch))
    return "".join(out)


def _decode_vni(token: str) -> str:
    decoded = _decode_vni_with(token, displaced=False)
    if not is_valid_syllable(decoded):
        shifted = _decode_vni_with(token, displaced=True)
        if is_valid_syllable(shifted):
            return shifted
    return decoded


def _decode_tcvn3(token: str) -> str:
    return "".join(_TCVN3.get(ch, ch) for ch in token)


def _ascii_case(token: str) -> tuple[int, int]:
    upper = sum(ch.isascii() and ch.isupper() for ch in token)
    lower = sum(ch.isascii() and ch.islower() for ch in token)
    return upper, lower


def _tcvn3_case(originals: list[str], decoded: list[str]) -> list[str]:
    """Uppercase words that were set in a .VnTimeH capital font.

    Those fonts put capitals at lowercase code points, so "PHÇN" decodes to
    "PHầN". A word is capitalised when its ASCII letters are all uppercase and
    either it has two of them or a neighbouring word is clearly all-caps
    ("C¤NG TY Cæ PHÇN" -> "CÔNG TY CỔ PHẦN", but "Cæ phÇn" -> "Cổ phần").
    """
    cases = [_ascii_case(token) for token in originals]
    strong = [upper >= 2 and not lower for upper, lower in cases]
    result = []
    for index, (word, (upper, lower)) in enumerate(zip(decoded, cases)):
        neighbours = strong[max(0, index - 1) : index] + strong[index + 1 : index + 2]
        if not lower and (strong[index] or any(neighbours)):
            word = word.upper()
        result.append(word)
    return result


def _is_word(token: str) -> bool:
    # Acronyms count, so "HÑQT" and "H§QT" are repaired to "HĐQT".
    return is_valid_syllable(token) or _ABBREVIATION.fullmatch(token) is not None


@lru_cache(maxsize=65536)
def _is_decoded_word(token: str) -> bool:
    """`_is_word`, or a valid syllable repeated or glued at a capital.

    Some PDFs repeat every word of a bold line ("caùccaùc" -> "cáccác") or
    drop the space before a capital ("TrụSở"); such words still need
    decoding. Arbitrary splits are not accepted: decoding Unicode with the
    wrong table often yields two accidental syllables ("máy" -> "mỏ" + "y").
    """
    if _is_word(token):
        return True
    for count in (2, 3, 4):
        size, remainder = divmod(len(token), count)
        if not remainder and token[:size] * count == token and is_valid_syllable(token[:size]):
            return True
    cuts = [i for i in range(1, len(token)) if token[i - 1].islower() and token[i].isupper()]
    parts = [token[i:j] for i, j in zip([0, *cuts], [*cuts, len(token)])]
    # One-letter parts are too easy to hit by accident ("«Tầm" -> "ôTầm").
    return len(parts) > 1 and all(len(part) > 1 and is_valid_syllable(part) for part in parts)


def _transcode_line(line: str, encoding: str) -> str:
    matches = list(_LEGACY_TOKEN.finditer(line))
    if not matches:
        return line
    originals = [match.group() for match in matches]
    decode = _decode_tcvn3 if encoding == "tcvn3" else _decode_vni
    decoded = [decode(token) for token in originals]
    if encoding == "tcvn3":
        decoded = _tcvn3_case(originals, decoded)
    before = [_is_word(token) for token in originals]
    after = [_is_decoded_word(token) for token in decoded]
    gain = sum(new and not old for old, new in zip(before, after))
    loss = sum(old and not new for old, new in zip(before, after))
    still_bad = sum(not ok and not word.isascii() for word, ok in zip(decoded, after))
    # Legacy and Unicode text share code points (VNI "ô" is ơ, TCVN3 "á" is
    # ỏ), so a line is treated as legacy only when decoding repairs more
    # words than it breaks, and at least as many as it leaves broken (a wrong
    # table repairs a few words by accident and leaves the rest garbled).
    # Inside a legacy line, words that are already valid Unicode and would
    # break stay as they are ("Toång ... cả hệ thống").
    if not (gain > loss and gain >= still_bad):
        return line
    parts: list[str] = []
    position = 0
    for match, old, new, was_valid, is_valid in zip(matches, originals, decoded, before, after):
        if new == old:
            continue
        if was_valid and not is_valid:
            continue  # valid Unicode word inside a legacy line
        if not is_valid and not _LATIN1_WORD.fullmatch(old):
            # Undecodable words are converted only if they are pure legacy
            # text ("§¾k" -> "Đắk"); a word with Unicode-only letters
            # ("ñầu") is not in this encoding.
            continue
        if not any(ch.isalpha() for ch in old) and (not is_valid or old in _PUNCTUATION_SYMBOLS):
            continue  # bare symbols become letters only when they spell a word
        parts.append(line[position : match.start()])
        parts.append(new)
        position = match.end()
    parts.append(line[position:])
    return "".join(parts)


def transcode_legacy(text: str, encoding: str) -> str:
    """Convert TCVN3 or VNI text (as extracted Latin-1 characters) to Unicode.

    Works line by line: a line is decoded only if that repairs more words
    than it breaks, and words that are already valid Unicode stay as they
    are, so Unicode text mixed into the page (signature stamps, running
    headers, single words) is left unchanged. The result is NFC.
    """
    if encoding not in _ENCODINGS:
        raise ValueError(f"unknown legacy encoding {encoding!r}; expected one of {_ENCODINGS}")
    text = unicodedata.normalize("NFC", text)
    return "".join(_transcode_line(line, encoding) for line in text.splitlines(keepends=True))


def detect_legacy_encoding(text: str) -> str | None:
    """Return "tcvn3" or "vni" if transcoding clearly repairs ``text``.

    Each candidate is applied with `transcode_legacy`; the one that turns the
    most invalid words into valid syllables wins if it beats the other
    candidate, repairs at least one word in 200 (and at least one word), and
    repairs at least a quarter of the words that were invalid.
    """
    baseline = syllable_validity(text)
    gains = {
        encoding: syllable_validity(transcode_legacy(text, encoding))["vietnamese_valid"]
        - baseline["vietnamese_valid"]
        for encoding in _ENCODINGS
    }
    best = max(gains, key=gains.__getitem__)
    runner_up = min(gains.values())
    threshold = max(1.0, 0.005 * baseline["alphabetic_tokens"])
    # A wrong table repairs a few words by accident; the right one repairs a
    # large share of the invalid words (most of them unless the page also
    # has OCR garbage).
    repaired_share = gains[best] / max(1, baseline["invalid"])
    if gains[best] >= threshold and gains[best] > runner_up and repaired_share >= 0.25:
        return best
    return None
