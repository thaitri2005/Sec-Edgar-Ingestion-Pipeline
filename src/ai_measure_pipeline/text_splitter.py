from __future__ import annotations

import re


_META_MARKER_RE = re.compile(
    r"^\s*<<<(?:ACCESSION|FORM|FILING_DATE|REPORT_DATE)\b.*?>>>\s*$",
    re.IGNORECASE,
)
_EX13_MARKER_RE = re.compile(r"^\s*<<<EXHIBIT\s+EX-13\b.*?>>>\s*$", re.IGNORECASE)
_TOC_DOT_LEADER_RE = re.compile(r"(?:\.\s*){4,}\s*\d{1,4}\s*$")
_TOC_TAB_PAGE_RE = re.compile(r"\t+\s*\d{1,4}\s*$")
_TOC_TRAILING_PAGE_RE = re.compile(r"\s{2,}\d{1,4}\s*$")
# clean-v2 collapses tabs and repeated spaces to a single space, so TOC lines
# often look like "Item 1A. Risk Factors 15" or "Item 1A. Risk Factors 15-32".
_TOC_ITEM_SINGLE_SPACE_PAGE_RE = re.compile(
    r"[A-Za-z)\.]\s+(?:\d{1,3}(?:\s*[-–]\s*\d{1,3})?|[ivxlcdm]{1,5})\s*$",
    re.IGNORECASE,
)
_ITEM_HEADING_RE = re.compile(
    r"^\s*(?:PART\s+[IVXLC]+\s*[-—–:.]?\s*)?"
    r"ITEM\s+(1A|1B|1C|1|2|3|4|5|6|7A|7|8|9A|9B|9C|9|10|11|12|13|14|15)\b",
    re.IGNORECASE,
)
_EX13_MDA_RE = re.compile(
    r"management['’]?s\s+discussion\s+and\s+analysis",
    re.IGNORECASE,
)
_EX13_END_MDA_RE = re.compile(
    r"^\s*(?:consolidated\s+(?:balance\s+sheets|statements\s+of)|"
    r"report\s+of\s+independent\s+registered|"
    r"notes\s+to\s+consolidated\s+financial\s+statements)\b",
    re.IGNORECASE,
)
_WHITESPACE_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"\S+")

# Punctuation candidate for sentence boundary.
_BOUNDARY_RE = re.compile(r"([.!?]+)([\"')\]]*)\s+")
_NEXT_START_RE = re.compile(r"^[\"'(\[]?[A-Z0-9$]")
_TOKEN_BEFORE_DOT_RE = re.compile(r"([A-Za-z][A-Za-z.]*)$")
_UPPER_ACRONYM_CHAIN_RE = re.compile(r"^(?:[A-Za-z]\.){2,}$")

_ABBREVIATIONS: frozenset[str] = frozenset(
    {
        "inc", "corp", "co", "ltd", "llc", "llp", "lp", "plc", "bancorp",
        "no", "nos", "dr", "mr", "mrs", "ms", "jr", "sr", "prof", "st", "ave", "blvd",
        "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec",
        "sec", "art", "ch", "par", "vol", "rev", "gen", "ed", "fig", "ref", "dept", "assn",
        "vs", "v", "etc", "approx", "est", "cf", "ibid", "al",
        "e.g", "i.e", "u.s", "u.s.c", "u.k", "n.a", "a.m", "p.m",
        "ll.m", "j.d", "ph.d", "m.b.a", "b.a", "b.s", "m.s", "c.p.a", "l.l.c", "l.p", "l.l.p",
    }
)


def _is_toc_line(line: str) -> bool:
    if _TOC_DOT_LEADER_RE.search(line) or _TOC_TAB_PAGE_RE.search(line):
        return True
    # Only treat trailing standalone page number as TOC on heading-like lines.
    if len(line) < 160 and _TOC_TRAILING_PAGE_RE.search(line):
        return True
    if len(line) < 180:
        match = _ITEM_HEADING_RE.match(line)
        if match:
            rest = line[match.end():].lstrip(" .:-—–\t")
            # Require at least one word of heading text before trailing page number
            # so bare "ITEM 1", "ITEM 1A.", "ITEM 7" are never treated as TOC.
            if rest and re.search(r"[A-Za-z]", rest) and _TOC_ITEM_SINGLE_SPACE_PAGE_RE.search(rest):
                return True
    return False


def _item_to_section(item_code: str) -> str:
    code = item_code.upper()
    if code == "1":
        return "item1_business"
    if code == "1A":
        return "item1a_risk"
    if code == "7":
        return "item7_mda"
    return "other"


def _detect_section_change(line: str, current_section: str, in_ex13: bool) -> tuple[str, bool]:
    if _EX13_MARKER_RE.match(line):
        return "other", True
    if _is_toc_line(line):
        return current_section, in_ex13

    stripped = line.strip()
    if in_ex13:
        if len(stripped) < 140 and _EX13_MDA_RE.search(stripped):
            return "item7_mda", True
        if len(stripped) < 140 and _EX13_END_MDA_RE.match(stripped):
            return "other", True
        # EX-13 annual reports may still include explicit ITEM headings.
    if len(stripped) < 180:
        match = _ITEM_HEADING_RE.match(stripped)
        if match:
            # Guard against prose sentences starting with "Item 1A risks are..."
            rest = stripped[match.end():].lstrip(" .:-—–\t")
            if not (rest and rest[:1].islower()):
                return _item_to_section(match.group(1)), in_ex13
    return current_section, in_ex13


def _is_abbreviation_before(text: str, dot_index: int) -> bool:
    prefix = text[max(0, dot_index - 20):dot_index]
    token_match = _TOKEN_BEFORE_DOT_RE.search(prefix)
    if not token_match:
        return False
    token = token_match.group(1)
    lower = token.lower()
    if lower in _ABBREVIATIONS:
        return True
    # Single-letter middle initial or acronym component like "J." in "J.P. Morgan" or "U." in "U.S."
    if len(token) == 1 and token.isalpha():
        return True
    if _UPPER_ACRONYM_CHAIN_RE.match(token + "."):
        return True
    # Trailing dot-separated abbreviation such as "e.g" when preceded by whitespace/paren.
    if "." in lower and lower.split(".")[-1] in {"m", "d", "a", "s", "g", "e", "c", "p"}:
        if len(lower) <= 6:
            return True
    return False


_ITEM_NUM_DOT_RE = re.compile(
    r"^\s*(?:PART\s+[IVXLC]+\s*[-—–:.]?\s*)?ITEM\s+\d+[A-C]?$",
    re.IGNORECASE,
)


def split_sentences(paragraph: str) -> list[str]:
    """Deterministically split a clean-v2 paragraph into financial-text sentences."""
    normalized = _WHITESPACE_RE.sub(" ", paragraph).strip()
    if not normalized:
        return []

    sentences: list[str] = []
    start = 0
    for match in _BOUNDARY_RE.finditer(normalized):
        punct = match.group(1)
        dot_pos = match.start(1)
        next_pos = match.end()
        if next_pos >= len(normalized):
            continue
        if not _NEXT_START_RE.match(normalized[next_pos:]):
            continue
        if punct == "." and _is_abbreviation_before(normalized, dot_pos):
            continue
        if punct == "." and _ITEM_NUM_DOT_RE.match(normalized[start:dot_pos]):
            continue
        piece = normalized[start:match.end(2)].strip()
        if piece:
            sentences.append(piece)
        start = next_pos

    tail = normalized[start:].strip()
    if tail:
        sentences.append(tail)
    return sentences


def split_and_tag_document(text: str) -> tuple[list[tuple[int, str, str]], int]:
    """Return ([(sentence_idx, section, sentence_text), ...], n_words)."""
    sentences: list[tuple[int, str, str]] = []
    word_count = 0
    section = "other"
    in_ex13 = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _META_MARKER_RE.match(line):
            continue
        section, in_ex13 = _detect_section_change(line, section, in_ex13)
        if _EX13_MARKER_RE.match(line):
            continue
        for sent in split_sentences(line):
            sentences.append((len(sentences), section, sent))
            word_count += len(_WORD_RE.findall(sent))

    return sentences, word_count
