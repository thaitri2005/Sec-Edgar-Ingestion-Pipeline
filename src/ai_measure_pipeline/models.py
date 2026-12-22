from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class Tier(StrEnum):
    TIER1 = "tier1"
    TIER2 = "tier2"
    TIER3 = "tier3"


class ClassificationStatus(StrEnum):
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


SUBCATEGORIES: tuple[str, ...] = (
    "GeneralAI",
    "ML",
    "GenAI",
    "NLP",
    "CV",
    "Agent",
    "Other",
)

SECTIONS: tuple[str, ...] = (
    "item1_business",
    "item1a_risk",
    "item7_mda",
    "other",
)

VALID_CONTENT_TYPES: tuple[str, ...] = (
    "actual_use",
    "plan_investment",
    "risk_governance",
    "generic_boilerplate",
)

CONTENT_TYPES: tuple[str, ...] = VALID_CONTENT_TYPES + ("not_ai",)

CONTENT_COLUMN_MAP: dict[str, str] = {
    "actual_use": "actual_use",
    "plan_investment": "plan",
    "risk_governance": "risk_gov",
    "generic_boilerplate": "generic",
}


@dataclass(frozen=True, slots=True)
class KeywordEntry:
    keyword: str
    tier: Tier
    subcategory: str
    skill_name: str


@dataclass(frozen=True, slots=True)
class BankInputRow:
    bank_id: str
    permco: str
    permno: str
    ticker: str


@dataclass(frozen=True, slots=True)
class CrosswalkRow:
    bank_id: str
    permco: str
    permno: str
    ticker: str
    cik: str | None
    company_name: str | None
    sic: str | None
    match_source: str
    status: str
    note: str = ""


@dataclass(frozen=True, slots=True)
class SelectedFiling:
    accession_number: str
    cik: str
    company_name: str | None
    sic: str | None
    base_form: str
    filing_type: str
    filing_date: str
    report_date: str | None
    fiscal_year: int
    fiscal_year_source: str
    clean_text_relpath: str


@dataclass(frozen=True, slots=True)
class MatchedSentence:
    sentence_uid: str
    accession_number: str
    cik: str
    fiscal_year: int
    sentence_idx: int
    section: str
    prev_sentence: str
    sentence: str
    next_sentence: str
    matched_keywords: tuple[str, ...]
    matched_subcategories: tuple[str, ...]
    matched_tiers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ScannedFilingRecord:
    accession_number: str
    cik: str
    company_name: str | None
    sic: str | None
    fiscal_year: int
    fiscal_year_source: str
    filing_date: str
    report_date: str | None
    filing_type: str
    n_sentences: int
    n_words: int
    n_raw_ai_sentences: int
    raw_subcat_counts: dict[str, int]
    raw_section_counts: dict[str, int]
    sample_tag: str
    text_sha256: str
    scanned_at: str


@dataclass(frozen=True, slots=True)
class ParsedClassification:
    is_ai: int
    content_type: str
    specificity: int
    raw_response: str


@dataclass(frozen=True, slots=True)
class ClassificationRecord:
    sentence_uid: str
    model_id: str
    prompt_version: str
    status: str
    is_ai: int | None
    content_type: str | None
    specificity: int | None
    raw_response: str | None
    error: str | None
    attempts: int
    updated_at: str
