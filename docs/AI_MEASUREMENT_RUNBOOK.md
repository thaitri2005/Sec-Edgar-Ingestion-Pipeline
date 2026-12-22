# AI Disclosure Measurement Pipeline — Operator Runbook (RTX 4080 SUPER)

This runbook documents how to run `ai-measure` on your local Windows workstation
(**Ryzen 9 9900X, 31 GB RAM, RTX 4080 SUPER 16 GB, CUDA 12.9 driver 576.57,
Docker Desktop**) against the already-built `D:\Seed Grant Project\SEC_DATA`
corpus (`clean-v2` 10-Ks and `metadata.db`).

For methodology details, see [AI_MEASUREMENT_PROPOSAL.md](AI_MEASUREMENT_PROPOSAL.md)
(PDF: [AI_MEASUREMENT_PROPOSAL.pdf](AI_MEASUREMENT_PROPOSAL.pdf)).

---

## 1. Research Integrity & Safety Guarantees

- **Read-only on `SEC_DATA`:** `metadata.db` is always opened with SQLite URI
  `?mode=ro` + `PRAGMA query_only = ON`. Raw and `clean-v2` files are never
  modified. All outputs live under `SEC_DATA\derived\ai-measure-v1\`.
- **Zero temporal / entity leakage in Stage 2:** The LLM prompt receives **only**
  `section`, `matched_keywords`, `prev_sentence`, `sentence`, and `next_sentence`
  from the same filing. `company_name`, `ticker`, `cik`, `BANK_ID`,
  `fiscal_year`, `filing_date`, and `report_date` are never passed to the model.
- **Zero ticker-reuse contamination:** Ticker-only crosswalk matches (e.g., from
  SEC's `company_tickers.json`) are checked against banking SIC codes in
  `filing_entities` (`6021, 6022, 6029, 6035, 6036, 6711, 6712, 6141, 6159, 6162, 6163`).
  Recycled tickers belonging to non-banks are rejected into `bank_unmatched.csv`
  instead of silently polluting the bank panel.
- **Strict panel key hygiene:** Joins via `filing_entities` (capturing
  co-registrant banks), prefers original `10-K` over `10-K/A` (falling back to
  `10-K/A` only when no `10-K` exists for that `(cik, fiscal_year)`), queries
  `filing_date` through `end_year + 1` (so Dec-31 FY 2025 10-Ks filed in early
  2026 are captured), and deduplicates to **1 row per `(cik, fiscal_year)`**.
- **Restart-safe & locked:** All exports use atomic `.part` + fsync + replace;
  checkpoints live in `ai_measure.db` (WAL mode); a lock file prevents two
  concurrent writers; API keys are redacted from logs and `run_manifest.json`.
- **No manual annotation required:** The pipeline runs end-to-end with zero
  training labels. `eval-gold` is optional (for the paper's appendix later).

---

## 2. One-Time Setup on Your Workstation

From PowerShell inside the cloned repository (`D:\Seed Grant Project\Sec-Edgar-Ingestion-Pipeline`
or wherever the repo lives beside `SEC_DATA`):

```powershell
# Reinstall editable package to register the `ai-measure` entry point
# (no new runtime dependencies are required beyond PyYAML and requests)
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# Create your local config from the template (git-ignored)
Copy-Item configs\ai_measure.example.yaml configs\ai_measure.yaml

# Verify inputs exist and tests pass
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\ai-measure.exe --help
```

Confirm paths in `configs\ai_measure.yaml` resolve correctly from `configs\`:
- `paths.sec_data_root`: `../SEC_DATA` (must contain `metadata\metadata.db` and `processed\text\clean-v2\10-K\`)
- `paths.output_root`: `../SEC_DATA/derived/ai-measure-v1`
- `paths.keywords_csv`: `../data/AI_keyword_2026.csv` (already in repo)
- `paths.bank_xlsx`: `../data/Bank_Ticker.xlsx` (already in repo)

---

## 3. Fast-Track End-to-End Workflow (Banks, FY 2009–2025 Complete)

> **Why scan 2009–2026?** Most US banks have Dec 31 fiscal year-ends, so their
> FY 2025 10-Ks were filed in Feb–Mar 2026 (Run 7 in `SEC_DATA`). Scanning
> `start_year: 2009`, `end_year: 2026` guarantees complete **FY 2009–2025**
> coverage (and includes early non-calendar FY 2026 filings if any; filter
> `fiscal_year <= 2025` for balanced bank regressions).

### Step 0 — Free the 16 GB RTX 4080 SUPER VRAM (before Stage 2)

If the Vietnam OCR container (`vn-ocr-vllm`) is still running on port `8765`,
stop it before starting `ai-measure-vllm` (port `8766`):

```powershell
docker ps --filter name=vn-ocr-vllm
docker rm -f vn-ocr-vllm
```

### Step 1 — Choose Bank Sample Path (Crosswalk OR Immediate SIC-Banks)

**Path A (recommended if Hanh Phuc sends a WRDS/CRSP `cik` link CSV):**
Add `paths.cik_link_csv` in `configs\ai_measure.yaml` (needs `cik` plus any of
`BANK_ID`, `permco`, `permno`, `ticker`), then run:

```powershell
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml crosswalk `
  --cik-link-csv path\to\wrds_bank_cik_link.csv
```

Optionally also pass `--sec-tickers-json path\to\company_tickers.json` for
SIC-verified active-ticker fallback and `--manual-overrides-csv` for edge cases.
Review `crosswalk\crosswalk_summary.json` and `crosswalk\bank_unmatched.csv`.

**Path B (start immediately with zero wait):**
Skip waiting for a link file and run `--sample sic-banks` (all active **and**
delisted US banks with core banking SIC codes `6021, 6022, 6029, 6035, 6036, 6712`
in `SEC_DATA\metadata\metadata.db`). You can run `crosswalk` and `aggregate
--sample banks` later without re-scanning or re-classifying!

### Step 2 — Pilot Scan (20 filings, <5 seconds)

```powershell
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml scan `
  --sample sic-banks --start-year 2009 --end-year 2026 --workers 8 --limit 20
```

### Step 3 — Full Bank Stage 1 Scan + Day-1 Audit (~3–5 min)

```powershell
# Replace `sic-banks` with `banks` if you completed Path A crosswalk
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml scan `
  --sample sic-banks --start-year 2009 --end-year 2026 --workers 8

.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml audit `
  --sample sic-banks --top-keywords 40
```

Inspect:
- `SEC_DATA\derived\ai-measure-v1\scan\keyword_audit.csv` — top noisy acronyms
  (`ML` = Merrill Lynch, `LLM` = LL.M., `LDA` = Loss Distribution Approach) with
  5 sample sentences each.
- `SEC_DATA\derived\ai-measure-v1\scan\subcategory_by_year.csv` — share of bank
  10-Ks mentioning each of the 7 subcategories (`ML`, `NLP`, `GenAI`,
  `GeneralAI`, `CV`, `Agent`, `Other`) by fiscal year. **Send this table to
  Linh Do & Hanh Phuc on Day 1** to answer the pre-2022 surge question!

### Step 4 — Start Local vLLM on RTX 4080 SUPER (port 8766)

Uses the exact CUDA 12.9-compatible image verified for this machine
(`vllm/vllm-openai:v0.32.0-cu129`, uninstalling `torchcodec` automatically
before serving `Qwen/Qwen2.5-14B-Instruct-AWQ` with `--quantization awq_marlin`,
`--max-model-len 2048`, `--gpu-memory-utilization 0.88`, `--max-num-seqs 64`):

```powershell
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml llm-server start
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml llm-server status
```

First launch downloads ~9–10 GB of AWQ weights into Docker volume `ai-measure-hf`.
If VRAM is tight with background apps, switch `llm.model` to
`Qwen/Qwen2.5-7B-Instruct-AWQ` (`served_model_name: qwen25-7b-awq`) for ~2×
higher speed and ~5 GB VRAM.

### Step 5 — Pilot Classify (50 sentences) + Full Bank Classify (~15–30 min)

```powershell
# Quick sanity check on 50 matched sentences
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml classify `
  --sample sic-banks --prompt-version v1 --workers 24 --limit 50

# Full bank run (resumable; Ctrl+C safe)
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml classify `
  --sample sic-banks --prompt-version v1 --workers 24
```

### Step 6 — Aggregate Final Bank-Year Panel + QA

```powershell
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml aggregate `
  --sample sic-banks --prompt-version v1

.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml stats
```

Note: `aggregate` **refuses to run** if any matched sentence is `PENDING` or
`FAILED` (preventing silent undercounting). Fix failures with:

```powershell
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml classify `
  --sample sic-banks --prompt-version v1 --retry-failed
```

When finished, stop the GPU container:

```powershell
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml llm-server stop
```

### Step 7 — (Optional Stretch) Extend to All SEC Sectors

Once the bank panel is handed off, run the exact same pipeline across all
156k 10-Ks (`scan` ~25–35 min on Ryzen 9 9900X; `classify` unattended overnight
on RTX 4080 SUPER):

```powershell
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml scan `
  --sample all --start-year 2009 --end-year 2026 --workers 8
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml llm-server start
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml classify `
  --sample all --prompt-version v1 --workers 24
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml aggregate `
  --sample all --prompt-version v1
```

---

## 4. Outputs and Quick QA Checklist

All artifacts are under `SEC_DATA\derived\ai-measure-v1\`:

| Path | Description |
| --- | --- |
| `ai_measure.db` | SQLite checkpoint store (scanned filings, matched sentences, LLM labels) |
| `logs\ai_measure.jsonl` | Rotating structured JSONL log of every command and event |
| `crosswalk\bank_cik_crosswalk.csv` | Audited `Bank_Ticker.xlsx` → `CIK` mapping with `match_source` & `status` |
| `crosswalk\bank_unmatched.csv` | Unmatched, ambiguous, or SIC-rejected rows (never silently dropped) |
| `scan\keyword_audit.csv` | Per-keyword hits (total, pre-2023, 2023+) + 5 sample sentences |
| `scan\subcategory_by_year.csv` | Fiscal-year share of filings hitting each of the 7 subcategories |
| `classify\classified_sentences.jsonl` | Full sentence text + Stage 2 labels (ready for optional v2 novelty weights) |
| `panel\cik_ai_panel_2009_2026.csv` | **Unique on `(cik, fiscal_year)`** regression panel (all validated + raw cols) |
| `panel\bank_ai_panel_2009_2026.csv` | **Unique on `(BANK_ID, fiscal_year)`** bank panel (generated when crosswalk exists) |
| `panel\example_sentences.md` | Real labeled quotes (`actual_use`, `plan`, `risk_gov`, `cheap_talk`, `not_ai`) |
| `panel\run_manifest.json` | Provenance: git SHA, redacted config, keyword & prompt SHA-256, funnel counts |

### 10-Minute Delivery Spot Check
1. Open `panel\example_sentences.md` and confirm false positives (`ML` = Merrill Lynch, `LLM` = LL.M., `LDA` = Loss Distribution Approach) are labeled `is_ai = 0` (`not_ai`).
2. Check large banks (`JPM`, `BAC`, `WFC`, `C`, `ZION`) + 5 regional banks across FY 2015–2025 in the panel CSV.
3. Confirm `missing_classifications == 0` and `failed_classifications == 0` in `panel\run_manifest.json`.
4. Confirm zero-AI bank-years have `0` for count/binary/`ai_spec_weighted_per_1k` columns and blank (`NaN`) for conditional shares (`ai_share_*`, `ai_spec_mean`, `cheap_talk_ratio`).

---

## 5. Using a Hosted OpenAI-Compatible API Instead of Local vLLM

Set `AI_MEASURE_API_KEY` in PowerShell (never commit keys to YAML or Git) and
change `llm.server_url`, `llm.model`, `llm.served_model_name`, and
`llm.quantization: null` in `configs\ai_measure.yaml`:

```powershell
$env:AI_MEASURE_API_KEY = "YOUR_KEY_HERE"
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml classify `
  --sample sic-banks --prompt-version v1 --workers 16
```

---

## 6. Optional Paper-Appendix Validation (`eval-gold`)

Not needed to run or deliver the dataset. Whenever you want validation metrics
for referees:

```powershell
# Export 150 stratified sentences (50 pre-2023, 100 2023+)
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml eval-gold `
  --export-sample 150 --seed 42

# After filling gold_is_ai, gold_content_type, gold_specificity:
.\.venv\Scripts\ai-measure.exe --config configs\ai_measure.yaml eval-gold `
  --score ..\SEC_DATA\derived\ai-measure-v1\gold\gold_sample_150_labeled.csv
```

Outputs `is_ai` precision/recall/F1, `content_type` macro-F1, and `specificity`
quadratic-weighted Cohen's κ to `gold\gold_eval_report.json`.

---

## 7. Recovery Playbook

- **Ctrl+C or crash during `scan` / `classify`:** Rerun the exact same command.
  Already-completed filings (`scanned_filings`) and `SUCCESS` sentences
  (`classifications`) are skipped automatically.
- **Transient server outage during `classify`:** After `max_consecutive_server_errors`
  (default 10), `classify` aborts cleanly (exit code 2) without exhausting all
  rows. Restart `llm-server start` and rerun with `--retry-failed`.
- **Comparing a new prompt or model:** Change `llm.prompt_version` (e.g., `v2`
  in `prompts.py`) or `llm.served_model_name` — prior classifications remain
  intact in `ai_measure.db` under the old `(model_id, prompt_version)` key.

---

## 8. Data Structure Findings & WRDS Crosswalk Recipe

Findings from reading the entire repository and auditing `data\Bank_Ticker.xlsx`
and `data\AI_keyword_2026.csv`:

### `SEC_DATA` (`sec_edgar_pipeline`)
- **`clean-v2` 4-line header:** Every `clean-v2` file begins with
  `<<<ACCESSION ...>>>`, `<<<FORM ...>>>`, `<<<FILING_DATE ...>>>`, and
  `<<<REPORT_DATE ...>>>`. `text_splitter.py` strips these markers before
  counting words/sentences or capturing `prev_sentence`.
- **Single-space TOC collapsing:** `clean-v2` collapses tabs and runs of spaces
  to a single space, turning TOC entries into lines like
  `Item 1A. Risk Factors 15` or `Item 1A. Risk Factors 15-32`. `_is_toc_line()`
  filters dot-leaders, tabs, multi-space, and single-space trailing page
  numbers on `Item` lines so headings stay accurate.
- **Exhibit 13 (`EX-13`) MD&A:** 1–3% of 10-Ks (mostly banks) put MD&A in
  `EX-13` / `EX-13.1` / `EX-13.2`; `clean-v2` appends them after
  `<<<EXHIBIT EX-13...>>>`, and `text_splitter.py` tags `EX-13` MD&A as
  `item7_mda`.
- **ABS trust (`SIC 6189`) & joint co-registrant 10-Ks:** Banks frequently
  co-sign ABS trust 10-Ks at `position > 0` (often filed in late March after
  the bank's real February 10-K). `select_10k_filings()` excludes secondary
  `SIC 6189` appearances and prefers a bank's own primary 10-K. When two
  non-ABS banks share one joint 10-K, `ai_measure.db` v2 scans the accession
  once and maps both `(cik, fiscal_year)` rows via `filing_cik_map`.
- **Other corpora untouched:** `SEC_DATA` `10-Q` (375,984), `8-K` (560,164),
  and `VN_DATA` `text-v3` (13,880) are never modified or scanned by default.

### `data\Bank_Ticker.xlsx` (NY Fed CRSP-FRB Link Shape)
- **690 rows**, **0 exact duplicates**, **645 unique `BANK_ID`s** (FRB RSSD IDs:
  10 six-digit, 635 seven-digit), **633 unique `permco`/`permno` pairs** (strict
  1-to-1 between `permco` and `permno`), **668 unique `ticker`s**.
- **11 `permco`s span 2–3 `BANK_ID`s** (e.g., `ZION` `permco=5057` maps to
  `1027004` and `276579`; `OZK`/`OZRK` `permco=15596` maps to `107244` and
  `1097089`).
- **10 tickers are reused across distinct `permco`s** (different companies!):
  `BBT`, `CADE` (3 distinct `permco`s), `CBNK`, `CNOB`, `CWBC`, `DCOM`, `FSBC`,
  `STEL`, `STL`, `TCF`. `crosswalk` automatically refuses to resolve these via
  ticker-only fallback (`AMBIGUOUS_SHARED_BANK_TICKER`).
- **Row 145 anomaly:** `BANK_ID=1206591, permco=14996, permno=84140` has
  corrupted numeric `ticker='1'`. `crosswalk` rejects non-alphabetic tickers
  (`INVALID_TICKER`) unless matched by `BANK_ID`, `permco`, `permno`, or name.

### 5-Line WRDS Query (Recommended for Hanh Phuc)
To resolve all active **and** delisted banks in `Bank_Ticker.xlsx` near-100%:

```sql
-- Run in WRDS (CRSP/Compustat Merged + Compustat Company):
SELECT DISTINCT a.lpermco AS permco, a.lpermno AS permno, b.cik, b.conm AS name
FROM crsp.ccmxpf_linktable a
JOIN comp.company b ON a.gvkey = b.gvkey
WHERE a.linktype IN ('LU', 'LC')
  AND a.linkprim IN ('P', 'C')
  AND b.cik IS NOT NULL;
```

Export as CSV and pass `--cik-link-csv wrds_bank_cik_link.csv` to
`ai-measure crosswalk`. If you only have the free public NY Fed CRSP-FRB Link
CSV (with `entity`/`permco`/`name` and no `cik` column), pass it as
`--cik-link-csv` too — `crosswalk` supports unique normalized name matching
restricted strictly to banking SIC codes (`bank_sic_name_match`).

### `data\AI_keyword_2026.csv` (Job-Posting AI Skills Dictionary)
- **510 rows** across **332 unique `job_posting_skill_name` values** and **7
  subcategories** (`ML`: 202, `NLP`: 96, `GenAI`: 68, `GeneralAI`: 48, `Other`:
  44, `CV`: 37, `Agent`: 15).
- **24 non-core data-science / quantum / hardware terms** (e.g., `numpy`,
  `scipy`, `matplotlib`, `ggplot2`, `seaborn`, `statsmodels`, `dask`,
  `streamlit`, `gurobi`, `geopy`, `rdflib`, `QAOA`, `quantum annealing`,
  `amazon braket`, `multi-core symmetric multiprocessing`, `keysight
  functional`) and **single-word ambiguity terms** (`ML`, `LLM`, `LDA`, `BERT`,
  `LUIS`, `pinecone`, `quantization`, `disambiguation`). `SYSTEM_PROMPT_V1`
  explicitly directs Stage 2 to filter these out as `is_ai = 0` unless used in
  a genuine AI/ML context.

