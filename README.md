# Corporate Disclosure Data Pipelines

Two resumable local pipelines collect and prepare corporate disclosures for NLP:

| Pipeline | Command | Source | Historical scope | Main outputs |
| --- | --- | --- | --- | --- |
| SEC EDGAR | `sec-edgar` | SEC quarterly indexes and filing archives | 10-K/10-Q: 2009–2025; 8-K: 2018–2025 | Immutable submission TXT/HTML and cleaned primary-document TXT |
| Vietnam annual reports | `vn-reports` | Zenodo dataset `20949551`, version `1.0.0` | 2008–2025 | Immutable PDF, page JSONL, OCR output, normalized TXT, and quality labels |
| AI disclosure measurement | `ai-measure` | Read-only `SEC_DATA` `clean-v2` 10-Ks + `AI_keyword_2026.csv` | FY 2009–2025 complete (2009–2026 filings) | Audited crosswalk, keyword audit, zero-leakage LLM labels, bank/CIK-year CSV panels |

Both pipelines use SQLite checkpoints, atomic writes, structured logs, retries,
and restart-safe commands. Runtime data stays outside Git.

## Start here

- SEC workflow, recovery, schema, and operational detail:
  [docs/PIPELINE_WORKFLOW.md](docs/PIPELINE_WORKFLOW.md)
- AI disclosure measurement proposal (v2) and RTX 4080 SUPER runbook:
  [docs/AI_MEASUREMENT_PROPOSAL.md](docs/AI_MEASUREMENT_PROPOSAL.md) ·
  [PDF](docs/AI_MEASUREMENT_PROPOSAL.pdf) ·
  [docs/AI_MEASUREMENT_RUNBOOK.md](docs/AI_MEASUREMENT_RUNBOOK.md) ·
  [docs/AI_MEASUREMENT_IMPLEMENTATION_PLAN.md](docs/AI_MEASUREMENT_IMPLEMENTATION_PLAN.md)
- Vietnam workflow, OCR, quality rules, and storage detail:
  [docs/VIETNAM_ANNUAL_REPORT_PIPELINE.md](docs/VIETNAM_ANNUAL_REPORT_PIPELINE.md)
- Experiments, benchmarks, and the reasoning behind current designs:
  [docs/EXPERIMENT_LOG.md](docs/EXPERIMENT_LOG.md)
- Current milestones and remaining work:
  [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)
- Detailed Vietnam engineering plan:
  [docs/VIETNAM_IMPLEMENTATION_PLAN.md](docs/VIETNAM_IMPLEMENTATION_PLAN.md)

Commands below assume the current Windows project location:

```powershell
cd "D:\Seed Grant Project"
```

Activation is optional. Calling the executables inside `.venv` directly avoids
PowerShell execution-policy problems.

## Install on a new machine

Python 3.11 or newer is required.

```powershell
git clone https://github.com/thaitri2005/Sec-Edgar-Ingestion-Pipeline.git
cd Sec-Edgar-Ingestion-Pipeline
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item configs\config.example.yaml configs\config.yaml
Copy-Item configs\vn_reports.example.yaml configs\vn_reports.yaml
```

Before SEC access, set a real contact in `configs/config.yaml`:

```yaml
sec:
  user_agent: "Research Organization contact@example.com"
```

The current configs place runtime data beside the repository:

```text
D:\Seed Grant Project\SEC_DATA
D:\Seed Grant Project\VN_DATA
```

## Pull SEC data

Use `discover` first so the size can be reviewed before downloading. `--all-ciks`
means every company found in the selected SEC indexes. Alternatively, provide a
CSV with a `cik` column using `--cik-file`.

```powershell
# 1. Discover; the command prints a run ID
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml discover `
  --form 10-K --start-year 2009 --end-year 2025 --all-ciks

# 2. Review the run before downloading
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml stats --run-id RUN_ID

# 3. Download all pending filings
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml download --run-id RUN_ID

# 4. Verify archival files
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml verify `
  --run-id RUN_ID --full-checksum

# 5. Create NLP text from only the primary filing document
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml process-text `
  --run-id RUN_ID --workers 5

# 6. Record all co-registrant CIKs, SIC codes, and fiscal year ends
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml extract-headers `
  --run-id RUN_ID
```

Repeat the same `download` or `process-text` command after `Ctrl+C`, a restart,
or a power loss. Successful work is skipped. Retry explicit failures with:

```powershell
# Acquisition failures
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml retry-failed --run-id RUN_ID

# Clean-text failures
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml process-text `
  --run-id RUN_ID --workers 5 --retry-failed
```

Selecting `10-K`, `10-Q`, or `8-K` automatically includes the corresponding
`/A` amendments. Use `--limit N` with `process-text` for a small pilot.

## Pull Vietnam annual reports

The historical source is fixed at 13,884 PDFs. Its four archives total about
134.7 GB. Cataloging is metadata-only; `download` transfers the archives.

```powershell
# 1. Check PDF and Vietnamese/English OCR prerequisites
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml doctor --require-ocr

# 2. Catalog the fixed dataset; the command prints a run ID
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml catalog `
  --start-year 2008 --end-year 2025

# 3. Pull PDFs and run each processing stage
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml download --run-id RUN_ID
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml extract --run-id RUN_ID
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml ocr --run-id RUN_ID
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml normalize --run-id RUN_ID

# 4. Verify integrity and classify normalized-text quality
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml verify `
  --run-id RUN_ID --full-checksum
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml audit-quality --run-id RUN_ID
```

**For NLP text, use the v3 text build instead of steps 3's extract/ocr/normalize**
(one restartable command; layout-aware GPU OCR; see the Vietnam runbook):

```powershell
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml build-text --run-id 1
```

Every stage is restart-safe. To retry only one failed stage:

```powershell
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml retry-failed `
  --run-id RUN_ID --stage ocr
```

Valid stages are `download`, `extraction`, `ocr`, and `normalization`.

## Check progress

```powershell
# Human-readable status
.\.venv\Scripts\sec-edgar.exe --config configs\config.yaml stats --run-id RUN_ID
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml stats --run-id RUN_ID

# Follow logs from another PowerShell window
Get-Content .\SEC_DATA\logs\pipeline.jsonl -Tail 20 -Wait
Get-Content .\VN_DATA\logs\pipeline.jsonl -Tail 20 -Wait
```

Long stages report percentage, throughput, elapsed time, ETA, and the most
recent item. `stats` can be slower on the large SEC SQLite database.

## Find the data

```text
SEC_DATA/
|-- raw/{10-K,10-Q,8-K}/{cik}/{year}/{accession}.{txt,htm}
|-- processed/text/clean-v2/{form}/{cik}/{year}/{accession}.txt
|-- metadata/metadata.db
`-- logs/pipeline.jsonl

VN_DATA/
|-- raw/annual-reports/{ticker}/{year}/{document_id}.pdf
|-- processed/pages/native-v1/{ticker}/{year}/{document_id}.jsonl
|-- processed/pages/ocr-v1/{ticker}/{year}/{document_id}.jsonl
|-- processed/text/normalize-v1/{ticker}/{year}/{document_id}.txt
|-- quality/quality-v1/run-{id}.jsonl
|-- metadata/metadata.db
`-- logs/pipeline.jsonl
```

SEC raw TXT is the complete archival submission and can include exhibits and
markup. Use `processed/text/clean-v2` for ordinary NLP. `clean-v1` is retained
for reproducibility but keeps HTML source line wrapping, which splits many
sentences across lines. A 10-K's Exhibit 13 annual report, when filed, follows an
`<<<EXHIBIT EX-13>>>` marker in clean-v2. Vietnam normalized TXT preserves
`<<<PAGE N>>>` boundaries.

Discovery stores a jointly filed submission under only one registrant, the
lowest CIK listed in the master index. For firm-level panels, join
`filing_entities` (every co-registrant with SIC code, state, and fiscal year
end) instead of relying on `filings.cik` alone.

**Do not use Vietnam `normalize-v1` text for NLP.** v1 extraction scrambled
OCR pages (48% of all pages) out of reading order and kept legacy TCVN3/VNI font
text. Use the `text-v3` output of `build-text` (see the Vietnam runbook);
`processed/text/text-v3/` holds the finished corpus.

Vietnam quality labels are screening aids:

- `PASS`: no configured warning detected;
- `WARN`: usable but contains sparse pages, tables, or localized OCR/layout noise;
- `EXCLUDE`: severe structural or text corruption; review before removing it
  from a research sample.

## Current production checkpoint

| Corpus | Acquisition | Derived text |
| --- | --- | --- |
| SEC 10-K, run 2 | 149,157/149,158 acquired | clean-v2: 149,154; 3 blank/stub/image-only filings |
| SEC 10-Q, run 4 | 375,989/375,990 acquired | clean-v2: 375,984; 5 blank/stub filings |
| SEC 8-K, run 6 | 560,166/560,166 acquired | clean-v2: 560,164; 2 blank/stub filings |
| SEC 10-K 2026, run 7 | 6,927/6,927 acquired | clean-v2: 6,927 (5,886 fiscal 2025) |
| Vietnam, run 1 | 13,884/13,884 PDFs; all 53,497 artifacts verified | normalize-v1: 13,857, unreliable (see below); text-v3: 13,880 built (4 truncated source PDFs); audit PASS 13,180, WARN 693, EXCLUDE 11 |

The remaining clean-text failures produce fewer than 20 non-space characters
from the primary document and were reviewed as blank, stub, or image-only.
Filer headers (`filing_entities`) are extracted for all 1,085,312 filings.

Run 7 adds 10-Ks filed in 2026 (mostly fiscal 2025). It was discovered on
2026-12-03 from incomplete Q4 indexes; after the year closes, run
`discover ... --refresh` and `download` for run 7 (see the SEC runbook).

Four Vietnam PDFs (BSQ_2019, HDG_2011, KLB_2019, KSB_2019) are truncated in the
Zenodo source and have no text; they are recorded as failed, not omitted.

## Safety and maintenance

- Raw SEC submissions and Vietnam PDFs are immutable inputs.
- SQLite is the checkpoint and provenance source of truth.
- Back up each `metadata.db` before schema/code upgrades.
- Do not delete `.part` files or edit statuses while a command is active.
- Automated SEC access must identify the operator and follow
  [SEC developer and fair-access guidance](https://www.sec.gov/about/developer-resources).

Run the test suite after changes:

```powershell
.\.venv\Scripts\python.exe -m pytest
.\.venv\Scripts\python.exe -m compileall -q src
```
