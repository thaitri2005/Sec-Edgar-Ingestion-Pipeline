"""Vietnamese-specific text checks and repairs shared by extraction and audit."""

from __future__ import annotations

import re
import unicodedata


# Precomposed Vietnamese letters that carry a tone mark or a vowel modifier.
_VIETNAMESE_MARKED = set(
    "àáảãạăằắẳẵặâầấẩẫậèéẻẽẹêềếểễệìíỉĩịòóỏõọôồốổỗộơờớởỡợùúủũụưừứửữựỳýỷỹỵđ"
    "ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬÈÉẺẼẸÊỀẾỂỄỆÌÍỈĨỊÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢÙÚỦŨỤƯỪỨỬỮỰỲÝỶỸỴĐ"
)
# TCVN3 (ABC) fonts store Vietnamese letters in Latin-1 code points that are not
# Vietnamese letters, e.g. "C«ng ty cæ phÇn". Counted only inside words so that
# bullets, quotes, and (c)/(R) signs do not count.
_TCVN3_CHARACTERS = "«¬®¦§µ¸¶·¹¨»¾¼½©¢¤¥¡£ÆÇËÎÏÑÖ×ØÜÞßæçëîïñöøûü"
_TCVN3_IN_WORD = re.compile(
    f"(?<=[A-Za-z])[{re.escape(_TCVN3_CHARACTERS)}]"
    f"|[{re.escape(_TCVN3_CHARACTERS)}](?=[A-Za-z])"
)
# VNI fonts write a base letter followed by a separate accent character:
# â = "aâ", ê = "eâ", ô = "oâ", ă = "aê", tones as ù ø û õ ï ("Coâng", "naêm",
# "Coâng ty"). Unicode Vietnamese never contains these pairs; genuine vowel
# clusters such as "iê", "uâ", "uô" are excluded.
_VNI_SEQUENCE = re.compile(r"[aeoAEO][âÂ]|[aA][êÊ]|[aeiouyâêôAEIOUYÂÊÔ][øûïØÛÏ]")
# Common Vietnamese words as they appear when an old text layer drops diacritics.
_UNMARKED_VIETNAMESE = frozenset(
    "cong ty cua va cac trong duoc nam nhung voi cho theo tai nay khong la "
    "doanh nghiep hoat dong tai chinh quan ly ket qua phat trien".split()
)
_WORD = re.compile(r"[^\W\d_]+")

# Vietnamese syllables end in a vowel or in c, ch, m, n, ng, nh, p, t, so a
# marked lowercase vowel is never directly followed by b, d, đ, g, h, k, l, q,
# r, s, v, x, an uppercase letter, or a digit. Where OCR prints one ("quản
# trịdoanh", "sựvà", "vềCông", "lệ16"), it dropped the space between syllables.
_GLUED_SYLLABLE = re.compile(
    "(["
    + "".join(sorted(ch for ch in _VIETNAMESE_MARKED if ch.islower() and ch != "đ"))
    + r"])(?=[bdđghklqrsvxA-ZĐ\d])"
)


def vietnamese_issues(text: str) -> set[str]:
    """Return text-layer problems that OCR of the rendered page would fix."""
    issues: set[str] = set()
    letters = [ch for ch in text if ch.isalpha()]
    if len(letters) < 50:
        return issues
    if len(_TCVN3_IN_WORD.findall(text)) / len(letters) >= 0.01:
        issues.add("legacy_tcvn3_encoding")
    if len(_VNI_SEQUENCE.findall(text)) / len(letters) >= 0.01:
        issues.add("legacy_vni_encoding")
    marked = sum(ch in _VIETNAMESE_MARKED for ch in letters) / len(letters)
    if marked < 0.02:
        words = [word.lower() for word in _WORD.findall(text)]
        unmarked = sum(word in _UNMARKED_VIETNAMESE for word in words)
        # English pages score near zero on these words; garbled old OCR layers
        # ("Bao cao thudng ni6n nam") score 3-11%.
        if words and unmarked / len(words) >= 0.03:
            issues.add("vietnamese_without_diacritics")
    return issues


def split_glued_syllables(text: str) -> str:
    """Restore spaces OCR drops after marked Vietnamese syllables."""
    return _GLUED_SYLLABLE.sub(r"\1 ", unicodedata.normalize("NFC", text))
