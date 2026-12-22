from __future__ import annotations

from ai_measure_pipeline.text_splitter import split_and_tag_document, split_sentences


def test_financial_abbreviations_do_not_split() -> None:
    para = (
        "J.P. Morgan Chase & Co. and Bank of America, N.A. raised $1.5 billion in Jan. 2025, "
        "a 3.2% increase vs. the prior year. Mr. Smith earned an LL.M. degree at U.S. Law School "
        "before joining our Inc. board. We now use AI for fraud detection."
    )
    sents = split_sentences(para)
    assert len(sents) == 3
    assert sents[0].startswith("J.P. Morgan Chase & Co.")
    assert sents[0].endswith("prior year.")
    assert "LL.M." in sents[1] and "U.S. Law School" in sents[1]
    assert sents[2] == "We now use AI for fraud detection."


def test_toc_resistant_section_tagging_and_ex13_mda() -> None:
    doc = "\n".join(
        [
            "TABLE OF CONTENTS",
            "Item 1. Business ..... 4",
            "Item 1A. Risk Factors\t15",
            "Item 7. Management's Discussion and Analysis   42",
            "ITEM 1. BUSINESS",
            "We are a regional commercial bank. See Item 1A. Risk Factors for more detail.",
            "Item 1A risks are reviewed annually by the Board.",
            "ITEM 1A. RISK FACTORS",
            "Rapid advances in AI may intensify competition.",
            "ITEM 7. MANAGEMENT'S DISCUSSION AND ANALYSIS",
            "We deployed machine learning models for AML monitoring.",
            "ITEM 8. FINANCIAL STATEMENTS",
            "Total assets were $50 billion.",
            "<<<EXHIBIT EX-13>>>",
            "Annual Report to Shareholders",
            "Management's Discussion and Analysis of Financial Condition",
            "In Exhibit 13 we expanded generative AI underwriting pilots.",
            "Consolidated Balance Sheets",
            "Cash and due from banks totaled $2 billion.",
        ]
    )
    tagged, n_words = split_and_tag_document(doc)
    assert n_words > 40

    def section_of(substr: str) -> str:
        for _, sec, text in tagged:
            if substr in text:
                return sec
        raise AssertionError(f"Sentence containing {substr!r} not found")

    assert section_of("regional commercial bank") == "item1_business"
    assert section_of("Item 1A risks are reviewed") == "item1_business"
    assert section_of("Rapid advances in AI") == "item1a_risk"
    assert section_of("AML monitoring") == "item7_mda"
    assert section_of("Total assets were") == "other"
    assert section_of("generative AI underwriting pilots") == "item7_mda"
    assert section_of("Cash and due from banks") == "other"


def test_clean_v2_header_stripped_and_single_space_toc_ignored() -> None:
    doc = "\n".join(
        [
            "<<<ACCESSION 0000019617-26-000001>>>",
            "<<<FORM 10-K>>>",
            "<<<FILING_DATE 2026-02-14>>>",
            "<<<REPORT_DATE 2025-12-31>>>",
            "",
            "Table of Contents",
            "Item 1. Business 4",
            "Item 1A. Risk Factors 15-32",
            "Item 7. Management's Discussion and Analysis 42",
            "Item 1. Business ii",
            "ITEM 1. BUSINESS",
            "We deployed AI models for fraud detection.",
        ]
    )
    tagged, n_words = split_and_tag_document(doc)
    texts = [t for _, _, t in tagged]
    assert not any(t.startswith("<<<") for t in texts)
    # First body sentence must not have <<<REPORT_DATE ...>>> before it as prev_sentence
    assert tagged[0][2] == "Table of Contents"
    assert n_words == sum(len(t.split()) for t in texts)

    def section_of(substr: str) -> str:
        for _, sec, text in tagged:
            if substr in text:
                return sec
        raise AssertionError(f"Sentence containing {substr!r} not found")

    # Single-space TOC lines must NOT flip sections before real ITEM 1 heading
    assert section_of("Item 1. Business 4") == "other"
    assert section_of("Item 1A. Risk Factors 15-32") == "other"
    assert section_of("Item 7. Management's Discussion and Analysis 42") == "other"
    assert section_of("Item 1. Business ii") == "other"
    assert section_of("We deployed AI models") == "item1_business"
