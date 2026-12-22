# AI Measurement Pipeline — Base Implementation Plan

Last updated: 2026-12-22

This is the engineering plan to implement
[AI_MEASUREMENT_PROPOSAL.md](AI_MEASUREMENT_PROPOSAL.md) on top of the existing
`SEC_DATA` corpus (`clean-v2` 10-K texts and `metadata.db`) so the bank AI
panel can be produced, validated, and tested by the end of this week, and then
re-run on all SEC sectors with a single flag change.

---

## 1. Architecture and Design Principles

Follow the same operational guarantees as `sec_edgar_pipeline` and
`vn_report_pipeline`:

- **Read-only on `SEC_DATA`:** Never write to `SEC_DATA/metadata/metadata.db`
  or modify `clean-v2` files. Store all AI measurement outputs and checkpoints
  in a separate directory (e.g. `SEC_DATA/derived/ai-measure-v1/` or a
  configurable `output_root`).
- **Separate package & CLI:** Add `src/ai_measure_pipeline/` with entry point
  `ai-measure` in `pyproject.toml`.
- **Minimal dependencies:** Pure Python 3.11+ stdlib (`sqlite3`, `re`, `csv`,
  `json`, `zipfile`, `xml.etree.ElementTree`, `concurrent.futures`) plus
  already-installed `PyYAML` and `requests`. Zero heavyweight ML/Excel
  dependencies required on the workstation.
- **Restart-safe & deterministic:** SQLite checkpointing (`ai_measure.db`) for
  long-running LLM classification, atomic `.part` writes for CSV/JSONL exports,
  and deterministic ordering/sampling seeds.
- **Backend-agnostic Stage 2:** One OpenAI-compatible HTTP client (`requests`)
  that works out of the box with both:
  - local **vLLM** on the workstation's RTX 4080 SUPER (`http://127.0.0.1:8765/v1/chat/completions`), and
  - hosted OpenAI-compatible APIs (OpenAI / Gemini OpenAI endpoint / OpenRouter).

---

## 2. Package Layout and Module Ownership

```text
src/ai_measure_pipeline/
├── __init__.py
├── __main__.py
├── cli.py              # CLI commands: crosswalk, scan, audit, classify, eval-gold, aggregate, stats
├── config.py           # YAML config loader + validation (paths, LLM endpoint, concurrency)
├── models.py           # Dataclasses & enums for FilingRecord, MatchedSentence, ClassificationResult
├── crosswalk.py        # Bank_Ticker.xlsx reader (stdlib zipfile/XML) + CIK matcher via metadata.db
├── keywords.py         # AI_keyword_2026.csv loader + exact tier1/tier2/tier3 regex compiler
├── text_splitter.py    # Deterministic financial sentence splitter + 10-K Item 1/1A/7 section tagger
├── scanner.py          # Parallel Stage 1 scanner over clean-v2 10-Ks + keyword audit report
├── llm_client.py       # OpenAI-compatible structured-JSON client with retries, backoff, rate limit
├── classifier.py       # Resumable Stage 2 worker pool backed by ai_measure.db
├── evaluation.py       # Gold-set stratified sampler + precision/recall/macro-F1/weighted-kappa
└── aggregator.py       # Stage 3 panel builder -> bank_ai_panel.csv (+ optional all-sectors panel)

configs/
└── ai_measure.example.yaml

tests/
├── test_ai_keywords.py         # tier1/tier2/tier3 boundaries, case sensitivity, 7 subcategories
├── test_ai_text_splitter.py    # abbreviations (Inc., U.S., LL.M., N.A.), section tags, EX-13
├── test_ai_crosswalk.py        # xlsx parsing, multi-ticker BANK_IDs, 10-K vs 10-K/A selection
├── test_ai_scanner.py          # end-to-end scan on mock clean-v2 files + audit output
├── test_ai_classifier.py       # mocked HTTP responses, strict JSON validation, retry/resume
└── test_ai_aggregator.py       # zero-AI bank-years, shares, specificity, cheap-talk math
```

---

## 3. Storage Layout and Schemas

```text
SEC_DATA/derived/ai-measure-v1/
├── ai_measure.db                   # SQLite checkpoint DB (WAL mode)
├── crosswalk/
│   ├── bank_cik_crosswalk.csv      # BANK_ID, permco, permno, ticker, cik, match_source, status
│   └── bank_unmatched.csv          # Explicit audit list of unmatched banks
├── scan/
│   ├── filing_index.csv            # Selected 10-Ks: accession, cik, fiscal_year, report_date, n_sentences, n_words
│   ├── filing_extent_raw.csv       # Raw pre-LLM counts by filing and 7 subcategories
│   ├── matched_sentences.jsonl     # Extracted sentences + prev/next context + matched keywords/tiers/subcats
│   └── keyword_audit.csv           # Per-keyword hit counts (total, pre-2023, 2023+) + 5 sample sentences
├── gold/
│   ├── gold_sample_150.csv         # Stratified sample for human annotation
│   └── gold_eval_report.json       # Precision, recall, macro-F1, weighted kappa
├── classify/
│   └── classified_sentences.jsonl  # Exported Stage 2 labels joined with sentence metadata
└── panel/
    ├── bank_ai_panel_2009_2026.csv # Final bank-year dataset ready for Stata/R/Python
    └── example_sentences.md        # Concrete labeled examples (incl. cheap_talk_ratio) for co-authors
```

### SQLite Checkpoint Schema (`ai_measure.db`)

Minimal, purpose-built tables:

1. `scanned_filings`:
   - `accession_number TEXT PRIMARY KEY`, `cik TEXT`, `fiscal_year INTEGER`,
     `filing_date TEXT`, `report_date TEXT`, `filing_type TEXT`,
     `n_sentences INTEGER`, `n_words INTEGER`, `n_raw_ai_sentences INTEGER`,
     `scanned_at TEXT`.
2. `matched_sentences`:
   - `sentence_uid TEXT PRIMARY KEY` (`{accession_number}:{sentence_idx}`),
     `accession_number TEXT`, `cik TEXT`, `fiscal_year INTEGER`,
     `sentence_idx INTEGER`, `section TEXT`, `prev_sentence TEXT`,
     `sentence TEXT`, `next_sentence TEXT`, `matched_keywords_json TEXT`,
     `matched_subcategories_json TEXT`, `matched_tiers_json TEXT`.
3. `classifications`:
   - `sentence_uid TEXT`, `model_id TEXT`, `prompt_version TEXT`,
     `status TEXT` (`PENDING | SUCCESS | FAILED`), `is_ai INTEGER`,
     `content_type TEXT`, `specificity INTEGER`, `raw_response TEXT`,
     `error TEXT`, `attempts INTEGER`, `updated_at TEXT`,
     `PRIMARY KEY (sentence_uid, model_id, prompt_version)`.

Key benefit: changing the prompt (`prompt_version`) or model (`model_id`) never
overwrites prior runs and lets you compare models on the exact same
`matched_sentences` table.

---

## 4. Exact CLI Workflow

```powershell
# 0. Build bank CIK crosswalk (uses optional --wrds-cik-file if Hanh Phuc supplies CIKs)
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml crosswalk `
  --bank-xlsx data\Bank_Ticker.xlsx

# 1. Stage 1: Scan bank 10-Ks (2009-2026) and generate keyword audit report
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml scan `
  --sample banks --start-year 2009 --end-year 2026 --workers 8

# 1b. Print top noisy keywords + pre-2023 vs 2023+ subcategory surge summary
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml audit `
  --sample banks --top-keywords 40

# 2a. Export 150-sentence stratified gold sample for human labeling
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml eval-gold `
  --export-sample 150 --seed 42

# 2b. After labeling gold_sample_150.csv, benchmark prompt/model on the gold set
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml eval-gold `
  --score gold\gold_sample_150_labeled.csv --prompt-version v1

# 2c. Stage 2: Classify all matched bank sentences (resumable; skips SUCCESS rows)
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml classify `
  --sample banks --prompt-version v1 --workers 16

# 3. Stage 3: Build final bank-year panel + example sentences markdown
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml aggregate `
  --sample banks --prompt-version v1

# 4. (Optional after banks) Run all sectors with the exact same commands:
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml scan `
  --sample all --start-year 2009 --end-year 2026 --workers 8
```

---

## 5. Build Phases and Acceptance Gates

| Phase | Scope | Acceptance Gate |
| --- | --- | --- |
| **Phase 1: Core & Stage 1** | `config`, `models`, `keywords`, `text_splitter`, `crosswalk`, `scanner`, CLI `crosswalk`/`scan`/`audit` + unit tests | All unit tests pass; dry-run scan on mock filings reproduces exact `tier1`/`tier2`/`tier3` counts and section tags; runs on real bank 10-Ks in <10 min. |
| **Phase 2: Pilot Audit & Gold Set** | Run `crosswalk`, `scan`, `audit` on real `SEC_DATA` banks; inspect `keyword_audit.csv`; export & label 150 gold sentences | Crosswalk match rate verified (unmatched banks explicitly accounted for); pre-2022 subcategory trends verified; gold set labeled. |
| **Phase 3: Stage 2 Classifier & Eval** | `llm_client`, `classifier`, `evaluation`, CLI `classify`/`eval-gold` + mocked HTTP unit tests | Gold-set metrics hit targets (`is_ai` F1 ≥ 0.92, `content_type` macro-F1 ≥ 0.80, `specificity` weighted $\kappa$ ≥ 0.75); Ctrl+C + restart resumes cleanly without duplicating calls. |
| **Phase 4: Stage 3 Aggregator & Delivery** | `aggregator`, CLI `aggregate`/`stats` + unit tests; run full bank classification & panel build | Every bank-year in crosswalk with a 10-K appears once; zero-AI bank-years have `0` counts and `NaN` conditional shares; spot-check 10 known banks (JPM, BAC, WFC, C, ZION, + 5 regionals) passes manual review. |
| **Phase 5: All-Sectors (Stretch)** | Re-run `scan --sample all` and `classify --sample all` | Bank delivery is already complete and unblocked; all-sector run executes unattended. |

---

## 6. Target Timeline (End-of-Week Delivery)

- **Day 1 (Tue Dec 22):** Implement Phases 1, 3, and 4 code + full offline test
  suite in the repo. Run `crosswalk` + `scan` + `audit` on the workstation and
  send Linh Do / Hanh Phuc the Day-1 keyword audit & pre-2022 subcategory trend.
- **Day 2 (Wed Dec 23):** Hand-label the 150-sentence gold set (~1.5 hrs), run
  `eval-gold`, and tune prompt/model if needed until gold metrics clear gates.
- **Day 3 (Thu Dec 24):** Run `classify` over all matched bank sentences
  (~15–30 min on local vLLM or batch API) and run `aggregate`.
- **Day 4 (Fri Dec 25):** Spot-check 10 banks, export `bank_ai_panel_2009_2026.csv`
  + `example_sentences.md` + gold-set validation table, and deliver to the team.
  Optionally start `--sample all` overnight.
