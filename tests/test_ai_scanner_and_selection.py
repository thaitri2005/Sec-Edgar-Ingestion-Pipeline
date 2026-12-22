from __future__ import annotations

import csv
import logging
import sqlite3
from pathlib import Path

import pytest

from ai_measure_pipeline.config import (
    AiMeasureConfig,
    LlmConfig,
    LoggingConfig,
    PathsConfig,
    ScanConfig,
)
from ai_measure_pipeline.database import AiMeasureStore, SecReadOnlyRepository, resolve_fiscal_year
from ai_measure_pipeline.scanner import ScanService, generate_audit_report
from sec_edgar_pipeline.headers import FilingEntity
from sec_edgar_pipeline.metadata import MetadataRepository


KEYWORDS_CSV = Path(__file__).resolve().parents[1] / "data" / "AI_keyword_2026.csv"
BANK_XLSX = Path(__file__).resolve().parents[1] / "data" / "Bank_Ticker.xlsx"


def _setup_sec_fixture(tmp_path: Path) -> tuple[Path, Path]:
    sec_root = tmp_path / "SEC_DATA"
    db_path = sec_root / "metadata" / "metadata.db"
    texts_dir = sec_root / "processed" / "text" / "clean-v2" / "10-K"

    def write_txt(cik: str, year: int, acc: str, body: str) -> str:
        rel = f"processed/text/clean-v2/10-K/{cik}/{year}/{acc}.txt"
        target = sec_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        return rel

    rel_orig = write_txt(
        "0000019617", 2026, "0000019617-26-000001",
        "ITEM 1. BUSINESS\nWe deployed a generative AI assistant for bankers.\n"
        "Mr. Doe earned an LLM degree.\n"
        "<<<EXHIBIT EX-13>>>\nManagement's Discussion and Analysis\n"
        "Our ML division Merrill Lynch (ML) advised clients.\n",
    )
    rel_amend = write_txt(
        "0000019617", 2026, "0000019617-26-000099",
        "ITEM 1. BUSINESS\nAmendment part III only.\n",
    )
    rel_fallback_amend = write_txt(
        "0000070858", 2022, "0000070858-22-000005",
        "ITEM 1A. RISK FACTORS\nArtificial intelligence may alter banking competition.\n",
    )
    rel_coreg = write_txt(
        "0000999999", 2024, "0000999999-24-000010",
        "ITEM 7. MD&A\nWe use machine learning models to detect fraud.\n",
    )
    _ = texts_dir

    with MetadataRepository(db_path) as repo:
        repo.initialize()
        for cik, name in (("0000019617", "JPMORGAN"), ("0000070858", "BAC"), ("0000999999", "PARENT TRUST")):
            repo.connection.execute(
                "INSERT INTO companies(cik, company_name, first_seen_at, last_seen_at) VALUES (?, ?, 'now', 'now')",
                (cik, name),
            )
        rows = [
            # FY 2025 original 10-K filed Feb 2026
            ("0000019617-26-000001", "0000019617", "JPMORGAN", "10-K", "2026-02-14", "2025-12-31", rel_orig),
            # FY 2025 amendment 10-K/A -> must be dropped because original exists
            ("0000019617-26-000099", "0000019617", "JPMORGAN", "10-K/A", "2026-04-01", "2025-12-31", rel_amend),
            # Missing report_date + only 10-K/A exists -> inferred FY 2021 (filed Feb 2022)
            ("0000070858-22-000005", "0000070858", "BAC", "10-K/A", "2022-02-20", None, rel_fallback_amend),
            # Co-registrant filing where bank 0000019617 is position 1 (not primary filings.cik)
            ("0000999999-24-000010", "0000999999", "PARENT TRUST", "10-K", "2024-03-01", "2023-12-31", rel_coreg),
        ]
        for acc, cik, name, ftype, fdate, rdate, rel in rows:
            repo.connection.execute(
                "INSERT INTO filings(accession_number, cik, company_name, base_form, filing_type, filing_date, report_date, filing_url, submission_txt_url, status, discovered_at, updated_at) "
                "VALUES (?, ?, ?, '10-K', ?, ?, ?, 'u', 't', 'SUCCESS', 'now', 'now')",
                (acc, cik, name, ftype, fdate, rdate),
            )
            repo.connection.execute(
                "INSERT INTO processed_artifacts(accession_number, profile, local_path, status, updated_at) "
                "VALUES (?, 'clean-v2', ?, 'SUCCESS', '2026-05-01T00:00:00Z')",
                (acc, rel),
            )
        repo.connection.commit()
        repo.save_filing_headers(
            [
                ("0000019617-26-000001", [FilingEntity("FILER", 0, "0000019617", "JPMORGAN", "6021", "DE", "1231")], None),
                ("0000019617-26-000099", [FilingEntity("FILER", 0, "0000019617", "JPMORGAN", "6021", "DE", "1231")], None),
                ("0000070858-22-000005", [FilingEntity("FILER", 0, "0000070858", "BAC", "6021", "DE", "1231")], None),
                (
                    "0000999999-24-000010",
                    [
                        FilingEntity("FILER", 0, "0000999999", "PARENT HOLDING", "6199", "DE", "1231"),
                        FilingEntity("FILER", 1, "0000019617", "JPMORGAN", "6021", "DE", "1231"),
                    ],
                    None,
                ),
            ]
        )
    return sec_root, db_path


def test_resolve_fiscal_year_rules() -> None:
    assert resolve_fiscal_year("2025-12-31", "2026-02-14") == (2025, "report_date")
    assert resolve_fiscal_year(None, "2022-02-20") == (2021, "filing_date_inferred")
    assert resolve_fiscal_year(None, "2022-08-15") == (2022, "filing_date_inferred")


def test_sec_db_is_strictly_read_only(tmp_path: Path) -> None:
    _, db_path = _setup_sec_fixture(tmp_path)
    with SecReadOnlyRepository(db_path) as sec_repo:
        with pytest.raises(sqlite3.OperationalError):
            sec_repo.connection.execute("DELETE FROM filings")


def test_scan_selection_resume_and_audit(tmp_path: Path) -> None:
    sec_root, _ = _setup_sec_fixture(tmp_path)
    out_root = tmp_path / "derived"
    cfg = AiMeasureConfig(
        paths=PathsConfig(sec_root, out_root, KEYWORDS_CSV, BANK_XLSX),
        scan=ScanConfig(start_year=2009, end_year=2025, max_workers=2),
        llm=LlmConfig(),
        logging=LoggingConfig(progress_every=1),
    )
    logger = logging.getLogger("test_ai_scanner")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())

    # sic-banks picks 0000019617 (including co-registrant FY2023) and 0000070858 (10-K/A fallback FY2021)
    with SecReadOnlyRepository(cfg.sec_metadata_db) as sec_repo:
        bank_ciks = sec_repo.ciks_by_sic(cfg.scan.bank_sic_codes)
    assert bank_ciks == {"0000019617", "0000070858"}

    service = ScanService(cfg, logger)
    res1 = service.run(sample_tag="sic-banks", ciks=bank_ciks)
    assert res1["selected"] == 3
    assert res1["scanned_now"] == 3
    assert res1["funnel"]["excluded_amendment_when_original_exists"] == 1
    assert res1["funnel"]["selected_amendment_fallback"] == 1
    assert res1["funnel"]["fiscal_year_inferred_from_filing_date"] == 1

    # Rerunning without --rescan skips already scanned filings cleanly.
    res2 = service.run(sample_tag="sic-banks", ciks=bank_ciks)
    assert res2["skipped_already_scanned"] == 3
    assert res2["scanned_now"] == 0

    with AiMeasureStore(cfg.measure_db_path) as store:
        summary = generate_audit_report(
            store, KEYWORDS_CSV, out_root / "scan", top_keywords=20, seed=42
        )
    assert summary["scanned_filings"] == 3
    assert summary["matched_sentences"] == 5

    with (out_root / "scan" / "subcategory_by_year.csv").open(encoding="utf-8") as fh:
        surge = {int(r["fiscal_year"]): r for r in csv.DictReader(fh)}
    assert set(surge) == {2021, 2023, 2025}
    assert surge[2021]["pct_generalai"] == "100.0"
    assert surge[2023]["pct_ml"] == "100.0"
    assert surge[2025]["pct_genai"] == "100.0"


def test_abs_trust_excluded_and_joint_10k_mapped_to_both_banks(tmp_path: Path) -> None:
    sec_root = tmp_path / "SEC_DATA"
    db_path = sec_root / "metadata" / "metadata.db"

    def write_txt(rel: str, body: str) -> str:
        target = sec_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
        return rel

    rel_bank_own = write_txt(
        "processed/text/clean-v2/10-K/0000019617/2025/0000019617-25-000001.txt",
        "<<<ACCESSION 0000019617-25-000001>>>\n<<<FORM 10-K>>>\n"
        "<<<FILING_DATE 2025-02-14>>>\n<<<REPORT_DATE 2024-12-31>>>\n\n"
        "ITEM 1. BUSINESS\nOur bank deployed AI fraud detection.\n",
    )
    rel_abs_stub = write_txt(
        "processed/text/clean-v2/10-K/0001494387/2025/0001494387-25-000099.txt",
        "ITEM 1. BUSINESS\nABS trust compliance report with no AI.\n",
    )
    rel_joint = write_txt(
        "processed/text/clean-v2/10-K/0000070858/2024/0000070858-24-000050.txt",
        "ITEM 7. MD&A\nParent and subsidiary banks share machine learning platforms.\n",
    )

    with MetadataRepository(db_path) as repo:
        repo.initialize()
        for cik, name in (
            ("0000019617", "ALPHA BANK"),
            ("0000070858", "BETA BANK"),
            ("0001494387", "ALPHA AUTO TRUST 2024"),
        ):
            repo.connection.execute(
                "INSERT INTO companies(cik, company_name, first_seen_at, last_seen_at) VALUES (?, ?, 'now', 'now')",
                (cik, name),
            )
        for acc, cik, name, fdate, rdate, rel in (
            ("0000019617-25-000001", "0000019617", "ALPHA BANK", "2025-02-14", "2024-12-31", rel_bank_own),
            ("0001494387-25-000099", "0001494387", "ALPHA AUTO TRUST 2024", "2025-03-28", "2024-12-31", rel_abs_stub),
            ("0000070858-24-000050", "0000070858", "BETA BANK", "2024-02-20", "2023-12-31", rel_joint),
        ):
            repo.connection.execute(
                "INSERT INTO filings(accession_number, cik, company_name, base_form, filing_type, filing_date, report_date, filing_url, submission_txt_url, status, discovered_at, updated_at) "
                "VALUES (?, ?, ?, '10-K', '10-K', ?, ?, 'u', 't', 'SUCCESS', 'now', 'now')",
                (acc, cik, name, fdate, rdate),
            )
            repo.connection.execute(
                "INSERT INTO processed_artifacts(accession_number, profile, local_path, status, updated_at) "
                "VALUES (?, 'clean-v2', ?, 'SUCCESS', 'now')",
                (acc, rel),
            )
        repo.connection.commit()
        repo.save_filing_headers(
            [
                ("0000019617-25-000001", [FilingEntity("FILER", 0, "0000019617", "ALPHA BANK", "6021", "DE", "1231")], None),
                # Later March ABS trust (SIC 6189) listing bank at position 1 -> must NOT overwrite bank's Feb 10-K!
                (
                    "0001494387-25-000099",
                    [
                        FilingEntity("FILER", 0, "0001494387", "ALPHA AUTO TRUST 2024", "6189", "DE", "1231"),
                        FilingEntity("FILER", 1, "0000019617", "ALPHA BANK", "6021", "DE", "1231"),
                    ],
                    None,
                ),
                # Joint non-ABS 10-K shared by BETA BANK (pos 0) and ALPHA BANK (pos 1)
                (
                    "0000070858-24-000050",
                    [
                        FilingEntity("FILER", 0, "0000070858", "BETA BANK", "6021", "DE", "1231"),
                        FilingEntity("FILER", 1, "0000019617", "ALPHA BANK", "6021", "DE", "1231"),
                    ],
                    None,
                ),
            ]
        )

    out_root = tmp_path / "derived"
    cfg = AiMeasureConfig(
        paths=PathsConfig(sec_root, out_root, KEYWORDS_CSV, BANK_XLSX),
        scan=ScanConfig(start_year=2009, end_year=2025, max_workers=2),
        llm=LlmConfig(),
        logging=LoggingConfig(progress_every=1),
    )
    logger = logging.getLogger("test_ai_abs_joint")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())

    res = ScanService(cfg, logger).run(sample_tag="banks", ciks={"0000019617", "0000070858"})
    assert res["funnel"]["excluded_abs_trust_coregistrant"] == 1
    assert res["selected"] == 3  # ALPHA FY24, ALPHA FY23 (joint), BETA FY23 (joint)
    assert res["unique_accessions_selected"] == 2
    assert res["scanned_now"] == 2

    with AiMeasureStore(cfg.measure_db_path) as store:
        alpha_filings = store.fetch_scanned_filings(ciks={"0000019617"})
        assert [(r["fiscal_year"], r["accession_number"]) for r in alpha_filings] == [
            (2023, "0000070858-24-000050"),
            (2024, "0000019617-25-000001"),
        ]
        # Both co-registrant CIKs must see sentences of their shared joint 10-K!
        alpha_sents = store.fetch_matched_sentences(ciks={"0000019617"})
        beta_sents = store.fetch_matched_sentences(ciks={"0000070858"})
        assert any(s.accession_number == "0000070858-24-000050" for s in alpha_sents)
        assert any(s.accession_number == "0000070858-24-000050" for s in beta_sents)
        info = store.stats()
        assert info["scanned_accessions"] == 2
        assert info["cik_fiscal_years"] == 3
