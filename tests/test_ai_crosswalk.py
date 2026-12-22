from __future__ import annotations

import csv
import json
import zipfile
from pathlib import Path

from ai_measure_pipeline.crosswalk import build_bank_crosswalk, read_bank_ticker_xlsx
from ai_measure_pipeline.database import SecReadOnlyRepository
from sec_edgar_pipeline.headers import FilingEntity
from sec_edgar_pipeline.metadata import MetadataRepository


BANK_XLSX = Path(__file__).resolve().parents[1] / "data" / "Bank_Ticker.xlsx"


def _write_mini_xlsx(path: Path, rows: list[list[str]]) -> None:
    cols = ["A", "B", "C", "D"]
    row_xml_parts = []
    for r_idx, row in enumerate(rows, start=1):
        cells = []
        for c_idx, val in enumerate(row):
            cells.append(
                f'<c r="{cols[c_idx]}{r_idx}" t="inlineStr"><is><t>{val}</t></is></c>'
            )
        row_xml_parts.append(f'<row r="{r_idx}">{"".join(cells)}</row>')
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(row_xml_parts)}</sheetData></worksheet>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def _create_sec_db(db_path: Path) -> None:
    with MetadataRepository(db_path) as repo:
        repo.initialize()
        rows = [
            ("0000019617-25-000001", "0000019617", "JPMORGAN CHASE & CO", "2025-02-14", "2024-12-31"),
            ("0000070858-25-000001", "0000070858", "BANK OF AMERICA CORP", "2025-02-20", "2024-12-31"),
            ("0000320193-25-000001", "0000320193", "NON BANK TECH INC", "2025-11-01", "2025-09-30"),
        ]
        for acc, cik, name, fdate, rdate in rows:
            repo.connection.execute(
                "INSERT INTO companies(cik, company_name, first_seen_at, last_seen_at) VALUES (?, ?, 'now', 'now')",
                (cik, name),
            )
            repo.connection.execute(
                "INSERT INTO filings(accession_number, cik, company_name, base_form, filing_type, filing_date, report_date, filing_url, submission_txt_url, status, discovered_at, updated_at) "
                "VALUES (?, ?, ?, '10-K', '10-K', ?, ?, 'https://example/idx', 'https://example/txt', 'SUCCESS', 'now', 'now')",
                (acc, cik, name, fdate, rdate),
            )
        repo.connection.commit()
        repo.save_filing_headers(
            [
                ("0000019617-25-000001", [FilingEntity("FILER", 0, "0000019617", "JPMORGAN CHASE & CO", "6021", "DE", "1231")], None),
                ("0000070858-25-000001", [FilingEntity("FILER", 0, "0000070858", "BANK OF AMERICA CORP", "6021", "DE", "1231")], None),
                ("0000320193-25-000001", [FilingEntity("FILER", 0, "0000320193", "NON BANK TECH INC", "3571", "CA", "0930")], None),
            ]
        )


def test_real_bank_ticker_xlsx_counts() -> None:
    rows = read_bank_ticker_xlsx(BANK_XLSX)
    assert len(rows) == 690
    assert len({r.bank_id for r in rows}) == 645
    assert len({r.permco for r in rows}) == 633
    assert len({r.permno for r in rows}) == 633
    assert len({r.ticker for r in rows}) == 668


def test_crosswalk_priority_and_non_bank_ticker_rejection(tmp_path: Path) -> None:
    sec_db = tmp_path / "metadata.db"
    _create_sec_db(sec_db)

    mini_xlsx = tmp_path / "banks.xlsx"
    _write_mini_xlsx(
        mini_xlsx,
        [
            ["BANK_ID", "permco", "permno", "ticker"],
            ["100", "1", "10", "JPM"],       # Matched via cik_link_permco
            ["200", "2", "20", "BAC"],       # Matched via sec_tickers_json (verified bank SIC 6021)
            ["300", "3", "30", "AAPL"],      # Recycled ticker pointing to SIC 3571 -> MUST REJECT!
            ["400", "4", "40", "DEADBK"],    # Delisted unmatched bank
        ],
    )
    link_csv = tmp_path / "wrds_link.csv"
    link_csv.write_text("permco,cik\n1,19617\n", encoding="utf-8")

    sec_tickers = tmp_path / "company_tickers.json"
    sec_tickers.write_text(
        json.dumps(
            {
                "0": {"cik_str": 70858, "ticker": "BAC", "title": "Bank of America"},
                "1": {"cik_str": 320193, "ticker": "AAPL", "title": "Non Bank Tech Inc"},
            }
        ),
        encoding="utf-8",
    )

    out_dir = tmp_path / "crosswalk"
    with SecReadOnlyRepository(sec_db) as sec_repo:
        summary = build_bank_crosswalk(
            bank_xlsx=mini_xlsx,
            sec_repo=sec_repo,
            output_dir=out_dir,
            extended_bank_sic_codes=("6021", "6022", "6712"),
            cik_link_csv=link_csv,
            sec_tickers_json=sec_tickers,
        )

    assert summary["matched_unique_bank_ids"] == 2
    assert summary["unmatched_unique_bank_ids"] == 2
    assert summary["unique_resolved_ciks"] == 2

    with (out_dir / "bank_cik_crosswalk.csv").open(encoding="utf-8") as fh:
        by_id = {r["BANK_ID"]: r for r in csv.DictReader(fh)}
    assert by_id["100"]["cik"] == "0000019617"
    assert by_id["100"]["match_source"] == "cik_link_permco"
    assert by_id["200"]["cik"] == "0000070858"
    assert by_id["200"]["match_source"] == "sec_ticker_verified_bank_sic"
    assert by_id["300"]["cik"] == ""
    assert by_id["300"]["status"] == "REJECTED_NON_BANK_SIC"
    assert "3571" in by_id["300"]["note"]
    assert by_id["400"]["status"] == "UNMATCHED"

    # bank_ciks.csv must NOT contain rejected non-bank CIK 0000320193.
    with (out_dir / "bank_ciks.csv").open(encoding="utf-8") as fh:
        resolved_ciks = [r["cik"] for r in csv.DictReader(fh)]
    assert resolved_ciks == ["0000019617", "0000070858"]


def test_crosswalk_shared_ticker_invalid_ticker_and_name_match(tmp_path: Path) -> None:
    sec_db = tmp_path / "metadata.db"
    _create_sec_db(sec_db)

    mini_xlsx = tmp_path / "banks_anomalies.xlsx"
    _write_mini_xlsx(
        mini_xlsx,
        [
            ["BANK_ID", "permco", "permno", "ticker"],
            ["100", "1", "10", "CADE"],   # Shared ticker across permco 1 & 2 -> MUST NOT auto-match
            ["200", "2", "20", "CADE"],   # Shared ticker across permco 1 & 2 -> MUST NOT auto-match
            ["300", "3", "30", "1"],      # Invalid numeric ticker, unmatched by ID
            ["400", "4", "40", "1"],      # Invalid numeric ticker, BUT matched via permco link
            ["500", "5", "50", "DELBK"],  # Matched via NY Fed style name-only link CSV
        ],
    )
    link_csv = tmp_path / "nyfed_link.csv"
    link_csv.write_text(
        "permco,cik,name\n"
        "4,0000070858,Bank of America Corp.\n"
        "5,,JPMorgan Chase and Co.\n",
        encoding="utf-8",
    )
    sec_tickers = tmp_path / "company_tickers.json"
    sec_tickers.write_text(
        json.dumps({"0": {"cik_str": 19617, "ticker": "CADE", "title": "Cadence Bank"}}),
        encoding="utf-8",
    )

    out_dir = tmp_path / "cw_out"
    with SecReadOnlyRepository(sec_db) as sec_repo:
        summary = build_bank_crosswalk(
            bank_xlsx=mini_xlsx,
            sec_repo=sec_repo,
            output_dir=out_dir,
            extended_bank_sic_codes=("6021", "6022", "6712"),
            cik_link_csv=link_csv,
            sec_tickers_json=sec_tickers,
        )

    assert summary["shared_bank_tickers"] == {"CADE": ["1", "2"]}
    assert len(summary["invalid_ticker_rows"]) == 1
    assert summary["invalid_ticker_rows"][0]["BANK_ID"] == "300"

    with (out_dir / "bank_cik_crosswalk.csv").open(encoding="utf-8") as fh:
        by_id = {r["BANK_ID"]: r for r in csv.DictReader(fh)}
    assert by_id["100"]["status"] == "AMBIGUOUS_SHARED_BANK_TICKER"
    assert by_id["100"]["cik"] == ""
    assert by_id["200"]["status"] == "AMBIGUOUS_SHARED_BANK_TICKER"
    assert by_id["200"]["cik"] == ""
    assert by_id["300"]["status"] == "INVALID_TICKER"
    assert by_id["300"]["cik"] == ""
    assert by_id["400"]["status"] == "MATCHED"
    assert by_id["400"]["cik"] == "0000070858"
    assert by_id["400"]["match_source"] == "cik_link_permco"
    assert by_id["500"]["status"] == "MATCHED"
    assert by_id["500"]["cik"] == "0000019617"
    assert by_id["500"]["match_source"] == "bank_sic_name_match"
