from __future__ import annotations

import csv
import json
import math
import zipfile
from pathlib import Path

import pytest
import responses

from ai_measure_pipeline.cli import main as ai_main
from sec_edgar_pipeline.headers import FilingEntity
from sec_edgar_pipeline.metadata import MetadataRepository


KEYWORDS_CSV = Path(__file__).resolve().parents[1] / "data" / "AI_keyword_2026.csv"


def _write_xlsx(path: Path, rows: list[list[str]]) -> None:
    cols = ["A", "B", "C", "D"]
    r_xml = []
    for ri, row in enumerate(rows, start=1):
        cells = [f'<c r="{cols[ci]}{ri}" t="inlineStr"><is><t>{v}</t></is></c>' for ci, v in enumerate(row)]
        r_xml.append(f'<row r="{ri}">{"".join(cells)}</row>')
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{"".join(r_xml)}</sheetData></worksheet>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/worksheets/sheet1.xml", xml)


def _mock_llm_router(request):
    body = json.loads(request.body)
    user_text = body["messages"][1]["content"]
    target_line = next(
        (line for line in user_text.splitlines() if line.startswith("Target sentence:")),
        user_text,
    )
    if "Merrill Lynch" in target_line:
        ans = {"is_ai": 0, "content_type": "not_ai", "specificity": 0}
    elif "Erica" in target_line:
        ans = {"is_ai": 1, "content_type": "actual_use", "specificity": 2}
    elif "intend to explore" in target_line:
        ans = {"is_ai": 1, "content_type": "plan_investment", "specificity": 0}
    elif "Rapid advances" in target_line:
        ans = {"is_ai": 1, "content_type": "generic_boilerplate", "specificity": 0}
    elif "model risk" in target_line:
        ans = {"is_ai": 1, "content_type": "risk_governance", "specificity": 1}
    else:
        ans = {"is_ai": 0, "content_type": "not_ai", "specificity": 0}
    return (
        200,
        {"Content-Type": "application/json"},
        json.dumps({"choices": [{"message": {"content": json.dumps(ans)}}]}),
    )


@responses.activate
def test_full_cli_e2e_and_incomplete_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_MEASURE_API_KEY", "sk-super-secret-value")

    sec_root = tmp_path / "SEC_DATA"
    out_root = tmp_path / "OUT"
    db_path = sec_root / "metadata" / "metadata.db"

    def add_text(cik: str, yr: int, acc: str, text: str) -> str:
        rel = f"processed/text/clean-v2/10-K/{cik}/{yr}/{acc}.txt"
        fp = sec_root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(text, encoding="utf-8")
        return rel

    # Bank 1 (FY 2025): mix of actual_use(s=2), plan(s=0), generic(s=0), risk_gov(s=1) = 4 AI sents, 6 total sents
    rel_b1 = add_text(
        "0000019617", 2026, "0000019617-26-000001",
        "ITEM 1. BUSINESS\n"
        "We operate commercial banking branches nationwide.\n"
        "We deployed Erica powered by generative AI to 45,000 bankers.\n"
        "We intend to explore artificial intelligence opportunities next year.\n"
        "ITEM 1A. RISK FACTORS\n"
        "Rapid advances in artificial intelligence may intensify competition.\n"
        "Our model risk governance covers AI compliance.\n"
        "ITEM 7. MD&A\n"
        "Net interest income rose steadily.\n",
    )
    # Bank 2 (FY 2024): false positive ONLY (ML = Merrill Lynch) -> raw_ai_sent_count=1, ai_sent_count=0
    rel_b2 = add_text(
        "0000070858", 2025, "0000070858-25-000002",
        "ITEM 1. BUSINESS\n"
        "Our Merrill Lynch (ML) brokerage unit grew assets.\n"
        "Deposits remained stable.\n",
    )
    # Bank 3 (FY 2023): pure zero-AI filing
    rel_b3 = add_text(
        "0000080000", 2024, "0000080000-24-000003",
        "ITEM 1. BUSINESS\n"
        "We focus on community lending and deposits.\n",
    )

    with MetadataRepository(db_path) as repo:
        repo.initialize()
        rows = [
            ("0000019617-26-000001", "0000019617", "ALPHA BANK", "2026-02-10", "2025-12-31", rel_b1),
            ("0000070858-25-000002", "0000070858", "BETA BANK", "2025-02-15", "2024-12-31", rel_b2),
            ("0000080000-24-000003", "0000080000", "GAMMA BANK", "2024-02-20", "2023-12-31", rel_b3),
        ]
        for acc, cik, name, fdate, rdate, rel in rows:
            repo.connection.execute(
                "INSERT INTO companies(cik, company_name, first_seen_at, last_seen_at) VALUES (?, ?, 'now', 'now')",
                (cik, name),
            )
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
                ("0000019617-26-000001", [FilingEntity("FILER", 0, "0000019617", "ALPHA BANK", "6021", "DE", "1231")], None),
                ("0000070858-25-000002", [FilingEntity("FILER", 0, "0000070858", "BETA BANK", "6021", "DE", "1231")], None),
                ("0000080000-24-000003", [FilingEntity("FILER", 0, "0000080000", "GAMMA BANK", "6022", "NY", "1231")], None),
            ]
        )

    bank_xlsx = tmp_path / "Bank_Ticker.xlsx"
    _write_xlsx(
        bank_xlsx,
        [
            ["BANK_ID", "permco", "permno", "ticker"],
            ["111", "1", "10", "ALPH"],
            ["111", "1", "10", "ALPH_OLD"],  # Multi-ticker same BANK_ID
            ["222", "2", "20", "BETA"],
            ["333", "3", "30", "GAMM"],
        ],
    )
    link_csv = tmp_path / "link.csv"
    link_csv.write_text("BANK_ID,cik\n111,0000019617\n222,0000070858\n333,0000080000\n", encoding="utf-8")

    cfg_path = tmp_path / "ai_measure.yaml"
    cfg_path.write_text(
        f"paths:\n"
        f"  sec_data_root: {sec_root}\n"
        f"  output_root: {out_root}\n"
        f"  keywords_csv: {KEYWORDS_CSV}\n"
        f"  bank_xlsx: {bank_xlsx}\n"
        f"  cik_link_csv: {link_csv}\n"
        f"scan:\n"
        f"  start_year: 2009\n"
        f"  end_year: 2025\n"
        f"  max_workers: 2\n"
        f"llm:\n"
        f"  server_url: http://127.0.0.1:8766/v1\n"
        f"  max_workers: 2\n"
        f"  retry_limit: 0\n"
        f"  backoff_base_seconds: 0.0\n",
        encoding="utf-8",
    )

    assert ai_main(["--config", str(cfg_path), "crosswalk"]) == 0
    assert ai_main(["--config", str(cfg_path), "scan", "--sample", "banks"]) == 0
    assert ai_main(["--config", str(cfg_path), "audit", "--sample", "banks"]) == 0

    # Incomplete guard must refuse aggregation before classify runs.
    assert ai_main(["--config", str(cfg_path), "aggregate", "--sample", "banks"]) == 2

    responses.add_callback(
        responses.POST,
        "http://127.0.0.1:8766/v1/chat/completions",
        callback=_mock_llm_router,
    )
    assert ai_main(["--config", str(cfg_path), "classify", "--sample", "banks"]) == 0
    assert ai_main(["--config", str(cfg_path), "aggregate", "--sample", "banks"]) == 0
    assert ai_main(["--config", str(cfg_path), "stats", "--json"]) == 0

    # Verify bank_ai_panel exact math and unique headers
    bank_panel = out_root / "panel" / "bank_ai_panel_2023_2025.csv"
    assert bank_panel.exists()
    with bank_panel.open(encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        header = list(reader.fieldnames or [])
        assert len(header) == len(set(header)), "Duplicate CSV columns detected"
        assert "ai_sent_other" in header
        assert "ai_sent_sec_other" in header
        assert "ai_sent_sec_item1_business" in header
        assert "ai_sent_sec_item1a_risk" in header
        assert "ai_sent_sec_item7_mda" in header
        by_bank = {r["BANK_ID"]: r for r in reader}
    assert set(by_bank) == {"111", "222", "333"}

    # Bank 111: 4 AI sents / 9 total units (6 body + 3 intact ITEM headings); specs=[2,0,0,1] -> mean=0.75, high=1
    # weighted = ((3+1+1+2)/3) / 9 * 1000 = (7/3)/9*1000
    # cheap_talk = (generic=1 + plan_s0=1) / 4 = 0.5
    b1 = by_bank["111"]
    assert int(b1["n_sentences"]) == 9
    assert b1["ticker"] == "ALPH;ALPH_OLD"
    assert int(b1["ai_any"]) == 1
    assert int(b1["ai_sent_count"]) == 4
    assert int(b1["ai_sent_sec_item1_business"]) == 2
    assert int(b1["ai_sent_sec_item1a_risk"]) == 2
    assert int(b1["ai_sent_sec_item7_mda"]) == 0
    assert int(b1["ai_sent_sec_other"]) == 0
    assert int(b1["ai_sent_other"]) == 0
    assert int(b1["ai_sent_business_mda"]) == 2
    assert int(b1["ai_sent_risk"]) == 2
    assert int(b1["ai_spec_high_count"]) == 1
    assert math.isclose(float(b1["ai_spec_mean"]), 0.75, rel_tol=1e-5)
    assert math.isclose(float(b1["ai_spec_weighted_per_1k"]), (7 / 3) / 9 * 1000, rel_tol=1e-5)
    assert math.isclose(float(b1["cheap_talk_ratio"]), 0.5, rel_tol=1e-5)
    assert math.isclose(float(b1["ai_sent_per_1k"]), 4 / 9 * 1000, rel_tol=1e-5)

    # Bank 222: false positive only (ML = Merrill Lynch)
    b2 = by_bank["222"]
    assert int(b2["raw_ai_any"]) == 1
    assert int(b2["raw_ai_sent_count"]) == 1
    assert int(b2["ai_any"]) == 0
    assert int(b2["ai_sent_count"]) == 0
    assert b2["ai_spec_mean"] == ""
    assert b2["cheap_talk_ratio"] == ""
    assert float(b2["ai_spec_weighted_per_1k"]) == 0.0

    # Bank 333: pure zero-AI
    b3 = by_bank["333"]
    assert int(b3["raw_ai_any"]) == 0
    assert int(b3["ai_any"]) == 0
    assert b3["ai_share_actual_use"] == ""
    assert float(b3["ai_spec_weighted_per_1k"]) == 0.0

    # Secret redaction check in run_manifest.json and logs
    manifest_text = (out_root / "panel" / "run_manifest.json").read_text(encoding="utf-8")
    assert "sk-super-secret-value" not in manifest_text
    assert "[REDACTED]" in manifest_text
    log_text = (out_root / "logs" / "ai_measure.jsonl").read_text(encoding="utf-8")
    assert "sk-super-secret-value" not in log_text
    examples_text = (out_root / "panel" / "example_sentences.md").read_text(encoding="utf-8")
    assert "Merrill Lynch" in examples_text
    assert "Erica" in examples_text

    # Stage 4: descriptive report pack (SVG charts + CSV/MD/LaTeX tables + HTML report)
    cik_panel = out_root / "panel" / "cik_ai_panel_2023_2025.csv"
    assert (
        ai_main(
            [
                "--config",
                str(cfg_path),
                "report",
                "--banks-csv",
                str(cik_panel),
                "--start-year",
                "2023",
                "--end-year",
                "2025",
            ]
        )
        == 0
    )
    report_dir = out_root / "report"
    assert (report_dir / "ai_disclosure_summary_report.html").exists()
    assert (report_dir / "fig1_ai_adoption_banks_vs_all.svg").exists()
    assert (report_dir / "fig2_bank_content_composition.svg").exists()
    assert (report_dir / "fig3_bank_subcategories.svg").exists()
    assert (report_dir / "summary_stats.csv").exists()
    assert (report_dir / "summary_stats.tex").exists()
    assert (report_dir / "top_banks_2025.csv").exists()
    assert "<svg" in (report_dir / "ai_disclosure_summary_report.html").read_text(encoding="utf-8")


def test_example_sentences_prefers_diverse_ciks() -> None:
    from ai_measure_pipeline.aggregator import _render_examples_markdown
    from ai_measure_pipeline.models import MatchedSentence

    def mk(uid: str, cik: str, text: str) -> MatchedSentence:
        return MatchedSentence(
            sentence_uid=uid,
            accession_number=uid.split(":")[0],
            cik=cik,
            fiscal_year=2025,
            sentence_idx=1,
            section="item1_business",
            prev_sentence="",
            sentence=text,
            next_sentence="",
            matched_keywords=("AI",),
            matched_subcategories=("GeneralAI",),
            matched_tiers=("tier1",),
        )

    sents = [
        mk("a1:1", "0000000001", "Company A first AI sentence."),
        mk("a1:2", "0000000001", "Company A second AI sentence."),
        mk("a1:3", "0000000001", "Company A third AI sentence."),
        mk("b1:1", "0000000002", "Company B AI sentence."),
        mk("c1:1", "0000000003", "Company C AI sentence."),
    ]
    cls_map = {
        s.sentence_uid: {
            "status": "SUCCESS",
            "is_ai": 1,
            "content_type": "actual_use",
            "specificity": 2,
        }
        for s in sents
    }
    md = _render_examples_markdown(sents, cls_map, model_id="m", prompt_version="v2", per_bucket=3)
    assert "Company A first AI sentence." in md
    assert "Company A second AI sentence." not in md
    assert "Company B AI sentence." in md
    assert "Company C AI sentence." in md
