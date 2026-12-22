from __future__ import annotations

from collections import Counter
from pathlib import Path

from ai_measure_pipeline.keywords import KeywordMatcher, load_keywords


KEYWORDS_CSV = Path(__file__).resolve().parents[1] / "data" / "AI_keyword_2026.csv"


def test_real_dictionary_counts_and_tiers() -> None:
    entries = load_keywords(KEYWORDS_CSV)
    assert len(entries) == 510
    tier_counts = Counter(e.tier.value for e in entries)
    assert tier_counts == {"tier1": 43, "tier2": 192, "tier3": 275}
    sub_counts = Counter(e.subcategory for e in entries)
    assert set(sub_counts) == {"ML", "NLP", "GenAI", "GeneralAI", "Other", "CV", "Agent"}


def test_tier_case_sensitivity_and_word_boundaries() -> None:
    matcher = KeywordMatcher.from_csv(KEYWORDS_CSV)

    # tier1: case-sensitive, whole-token
    kws, subs, tiers = matcher.match_sentence("We deployed an ML model for fraud scoring.")
    assert "ML" in kws
    assert "ML" in subs
    assert "tier1" in tiers

    kws, _, _ = matcher.match_sentence("We deployed an ml model and parsed HTML and XML.")
    assert "ML" not in kws
    assert "AI" not in kws

    # tier2: case-insensitive, whole-token
    kws, _, tiers = matcher.match_sentence("Our engineers build pipelines in PyTorch.")
    assert "pytorch" in kws
    assert "tier2" in tiers

    kws, _, _ = matcher.match_sentence("We renamed an internal package to mypytorch.")
    assert "pytorch" not in kws

    # tier3: case-insensitive substring match
    kws, subs, tiers = matcher.match_sentence("We adopted Standard ML Libraries across teams.")
    assert "standard ml librar" in kws
    assert "ML" in subs
    assert "tier3" in tiers


def test_regex_special_chars_and_en_dash_variants() -> None:
    matcher = KeywordMatcher.from_csv(KEYWORDS_CSV)

    kws, _, _ = matcher.match_sentence("We evaluated H2O.ai, fast.ai, and ML.NET tools.")
    assert "h2o.ai" in kws
    assert "fast.ai" in kws
    assert "ml.net" in kws

    # Must escape '.' so arbitrary characters do not match.
    kws, _, _ = matcher.match_sentence("The model uses MLXNET and h2oxai.")
    assert "ml.net" not in kws
    assert "h2o.ai" not in kws

    kws, _, _ = matcher.match_sentence("We deployed Amelia (IPsoft) and Bedrock (AWS).")
    assert "amelia (ipsoft)" in kws
    assert "bedrock (aws)" in kws

    # En-dash keyword matches both ASCII hyphen and Unicode en-dash.
    kws_ascii, _, _ = matcher.match_sentence("Our program fosters human-ai collaboration.")
    kws_endash, _, _ = matcher.match_sentence("Our program fosters human\u2013ai collaboration.")
    assert "human\u2013ai collaboration" in kws_ascii
    assert "human\u2013ai collaboration" in kws_endash


def test_overlapping_matches_and_subcategory_dedup() -> None:
    matcher = KeywordMatcher.from_csv(KEYWORDS_CSV)

    # Overlapping phrase matches AI (GeneralAI), generative ai (GenAI), ai agent (Agent).
    kws, subs, _ = matcher.match_sentence(
        "We piloted a generative AI agent for internal policy search."
    )
    assert "AI" in kws
    assert "generative ai" in kws
    assert "ai agent" in kws
    assert {"GeneralAI", "GenAI", "Agent"}.issubset(set(subs))

    # NLTK (tier1) and nltk (tier2) both map to NLP -> deduplicated single NLP subcategory.
    kws, subs, tiers = matcher.match_sentence("The team used NLTK for document tokenization.")
    assert "NLTK" in kws
    assert subs.count("NLP") == 1
    assert {"tier1", "tier2"}.issubset(set(tiers))
