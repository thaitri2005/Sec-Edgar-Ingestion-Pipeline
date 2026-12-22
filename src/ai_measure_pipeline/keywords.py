from __future__ import annotations

import csv
import re
from pathlib import Path

from ai_measure_pipeline.models import KeywordEntry, Tier


_DASH_VARIANTS = r"[-\u2010-\u2015]"
_BOUNDARY_LEFT = r"(?<![A-Za-z0-9_])"
_BOUNDARY_RIGHT = r"(?![A-Za-z0-9_])"


def load_keywords(csv_path: Path) -> list[KeywordEntry]:
    """Load AI_keyword_2026.csv with strict tier and column validation."""
    if not csv_path.exists():
        raise FileNotFoundError(f"Keywords CSV not found: {csv_path}")

    entries: list[KeywordEntry] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"Keywords CSV has no header: {csv_path}")
        cols = {c.strip().lower(): c for c in reader.fieldnames}
        for required in ("keyword", "tier", "subcategory"):
            if required not in cols:
                raise ValueError(f"Keywords CSV missing required column '{required}': {csv_path}")

        skill_col = cols.get("job_posting_skill_name")
        for row_num, row in enumerate(reader, start=2):
            keyword = (row.get(cols["keyword"]) or "").strip()
            tier_raw = (row.get(cols["tier"]) or "").strip().lower()
            subcategory = (row.get(cols["subcategory"]) or "").strip()
            skill_name = (row.get(skill_col) or "").strip() if skill_col else ""
            if not keyword:
                raise ValueError(f"Blank keyword on line {row_num} of {csv_path}")
            if not subcategory:
                raise ValueError(f"Blank subcategory for '{keyword}' on line {row_num}")
            try:
                tier = Tier(tier_raw)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid tier '{tier_raw}' for '{keyword}' on line {row_num}"
                ) from exc
            entries.append(
                KeywordEntry(
                    keyword=keyword,
                    tier=tier,
                    subcategory=subcategory,
                    skill_name=skill_name,
                )
            )
    if not entries:
        raise ValueError(f"No keywords loaded from {csv_path}")
    return entries


def _keyword_fragment(keyword: str) -> str:
    """Escape regex metacharacters while allowing ASCII/Unicode dash variants for en-dash."""
    escaped = re.escape(keyword)
    # AI_keyword_2026.csv contains 'human–ai collaboration' with an en-dash (U+2013).
    return escaped.replace("\u2013", _DASH_VARIANTS)


def _compile_entry(entry: KeywordEntry) -> re.Pattern[str]:
    frag = _keyword_fragment(entry.keyword)
    if entry.tier == Tier.TIER1:
        return re.compile(f"{_BOUNDARY_LEFT}{frag}{_BOUNDARY_RIGHT}")
    if entry.tier == Tier.TIER2:
        return re.compile(f"{_BOUNDARY_LEFT}{frag}{_BOUNDARY_RIGHT}", re.IGNORECASE)
    return re.compile(frag, re.IGNORECASE)


def _compile_gate(entries: list[KeywordEntry], *, bounded: bool, case_sensitive: bool) -> re.Pattern[str] | None:
    if not entries:
        return None
    # Longest-first ordering ensures cleaner backtracking in C regex engine.
    fragments = sorted({_keyword_fragment(e.keyword) for e in entries}, key=len, reverse=True)
    body = "(?:" + "|".join(fragments) + ")"
    pattern = f"{_BOUNDARY_LEFT}{body}{_BOUNDARY_RIGHT}" if bounded else body
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.compile(pattern, flags)


class KeywordMatcher:
    """Fast, overlap-complete matcher enforcing exact tier1/tier2/tier3 semantics.

    Uses three combined master gate regexes for quick rejection, then checks
    individual patterns for every tier whose gate fired so overlapping matches
    (e.g., 'generative AI agent' matching AI, generative ai, and ai agent) are
    all captured and deduplicated by subcategory.
    """

    def __init__(self, entries: list[KeywordEntry]) -> None:
        self.entries = list(entries)
        self.by_keyword_tier: dict[tuple[str, str], KeywordEntry] = {
            (e.keyword, e.tier.value): e for e in self.entries
        }
        self._t1_entries = [e for e in self.entries if e.tier == Tier.TIER1]
        self._t2_entries = [e for e in self.entries if e.tier == Tier.TIER2]
        self._t3_entries = [e for e in self.entries if e.tier == Tier.TIER3]

        self._t1_gate = _compile_gate(self._t1_entries, bounded=True, case_sensitive=True)
        self._t2_gate = _compile_gate(self._t2_entries, bounded=True, case_sensitive=False)
        self._t3_gate = _compile_gate(self._t3_entries, bounded=False, case_sensitive=False)

        self._t1_patterns = [(e, _compile_entry(e)) for e in self._t1_entries]
        self._t2_patterns = [(e, _compile_entry(e)) for e in self._t2_entries]
        self._t3_patterns = [(e, _compile_entry(e)) for e in self._t3_entries]

        # Precompute fast C-level substring needles for whole-document prefiltering.
        # Every needle is a necessary condition for the entry's regex to match.
        self._t1_needles: list[tuple[str, KeywordEntry, re.Pattern[str]]] = [
            (e.keyword, e, pat) for e, pat in self._t1_patterns
        ]
        self._ci_needles: list[tuple[tuple[str, ...], KeywordEntry, re.Pattern[str]]] = []
        for e, pat in (*self._t2_patterns, *self._t3_patterns):
            low = e.keyword.lower()
            if "\u2013" in low:
                # Match ASCII hyphen or any Unicode dash variant (U+2010..U+2015).
                needles = tuple(low.replace("\u2013", ch) for ch in ("-", "\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015"))
            else:
                needles = (low,)
            self._ci_needles.append((needles, e, pat))

    @classmethod
    def from_csv(cls, csv_path: Path) -> KeywordMatcher:
        return cls(load_keywords(csv_path))

    def candidate_patterns_for_document(
        self, text: str
    ) -> list[tuple[KeywordEntry, re.Pattern[str]]]:
        """Return only the (KeywordEntry, Pattern) pairs whose literal substring occurs in text.

        Uses C-level `str.__contains__` once per document instead of running a 510-branch
        backtracking NFA regex on every sentence, yielding ~15-20x speedup with identical output.
        """
        candidates: list[tuple[KeywordEntry, re.Pattern[str]]] = []
        for needle, entry, pat in self._t1_needles:
            if needle in text:
                candidates.append((entry, pat))
        text_lower = text.lower()
        for needles, entry, pat in self._ci_needles:
            if any(n in text_lower for n in needles):
                candidates.append((entry, pat))
        return candidates

    @staticmethod
    def match_sentence_with_candidates(
        sentence: str,
        candidates: list[tuple[KeywordEntry, re.Pattern[str]]],
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Match a sentence against a prefiltered document candidate list."""
        if not candidates:
            return (), (), ()
        matched_keywords: list[str] = []
        seen_keywords: set[str] = set()
        matched_subcats: set[str] = set()
        matched_tiers: set[str] = set()
        for entry, pattern in candidates:
            if pattern.search(sentence):
                if entry.keyword not in seen_keywords:
                    seen_keywords.add(entry.keyword)
                    matched_keywords.append(entry.keyword)
                matched_subcats.add(entry.subcategory)
                matched_tiers.add(entry.tier.value)
        if not matched_keywords:
            return (), (), ()
        return (
            tuple(sorted(matched_keywords)),
            tuple(sorted(matched_subcats)),
            tuple(sorted(matched_tiers)),
        )

    def might_match(self, text: str) -> bool:
        if self._t1_gate is not None and self._t1_gate.search(text):
            return True
        if self._t2_gate is not None and self._t2_gate.search(text):
            return True
        if self._t3_gate is not None and self._t3_gate.search(text):
            return True
        return False

    def match_sentence(
        self, sentence: str
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        """Return deduplicated sorted (keywords, subcategories, tiers) matching sentence."""
        matched_keywords: list[str] = []
        seen_keywords: set[str] = set()
        matched_subcats: set[str] = set()
        matched_tiers: set[str] = set()

        for gate, patterns in (
            (self._t1_gate, self._t1_patterns),
            (self._t2_gate, self._t2_patterns),
            (self._t3_gate, self._t3_patterns),
        ):
            if gate is None or not gate.search(sentence):
                continue
            for entry, pattern in patterns:
                if pattern.search(sentence):
                    if entry.keyword not in seen_keywords:
                        seen_keywords.add(entry.keyword)
                        matched_keywords.append(entry.keyword)
                    matched_subcats.add(entry.subcategory)
                    matched_tiers.add(entry.tier.value)

        return (
            tuple(sorted(matched_keywords)),
            tuple(sorted(matched_subcats)),
            tuple(sorted(matched_tiers)),
        )
