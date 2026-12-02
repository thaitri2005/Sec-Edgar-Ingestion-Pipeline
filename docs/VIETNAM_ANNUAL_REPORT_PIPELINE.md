# Vietnam Annual Report NLP Pipeline Workflow and Operations Runbook

> **Status (2026-09-24):** Production run 1 has all 13,884 PDFs, 13,857
> normalized text artifacts, full verification of 53,497 registered artifacts,
> and a completed `quality-v1` audit. Twenty-seven source/processing exceptions
> remain explicit in SQLite.
>
> **Known defect in the v1 text (2026-11-28):** `native-v1` and `ocr-v1` used
> PyMuPDF `get_text(sort=True)`, which merges every text run at the same height
> into one space-padded line. On OCR pages (48% of all pages) this scrambles
> words out of reading order, and on multi-column native pages it interleaves
> columns. `normalize-v1` text is therefore unreliable for NLP, and most
> `quality-v1` WARN/EXCLUDE labels measure that padding. The v2 profiles
> (`native-v2`, `ocr-v2`, `normalize-v2`, `quality-v2`) fix this; see
> "Reprocessing with v2 profiles" below. v1 artifacts are kept on disk.

This pipeline acquires and prepares Vietnamese listed-company annual reports for
reproducible NLP research. It is separate from the SEC pipeline because these
reports use tickers and source-record identifiers rather than CIKs and
accessions, and their archival format is PDF rather than TXT/HTML.

The initial research scope is fixed to report years **2008–2025**. Live HSX/HNX collection is out of scope for the first implementation.

For the implemented SEC workflow, see [PIPELINE_WORKFLOW.md](PIPELINE_WORKFLOW.md).

## Text build v3 (current; use this for NLP)

`build-text` replaces the extract/ocr/normalize stages for research text. It
reads each page's own text layer when that is valid Vietnamese/English,
converts TCVN3/VNI legacy fonts to Unicode, and sends every other page through
layout-aware PaddleOCR-VL-1.6 served by vLLM in Docker. Why this design, and
the benchmark behind it: [EXPERIMENT_LOG.md](EXPERIMENT_LOG.md) and
[benchmarks/vn_ocr/README.md](../benchmarks/vn_ocr/README.md).

Prerequisites (once per machine): Docker Desktop with GPU support, an NVIDIA
driver with CUDA 12.9 or newer, and the `ocr` extra:

```powershell
.\.venv\Scripts\python.exe -m pip install torch==2.11.0 torchvision==0.26.0 `
  --index-url https://download.pytorch.org/whl/cu128
.\.venv\Scripts\python.exe -m pip install -e ".[ocr]"
```

The whole job is one command; rerun the identical command after any stop,
crash, reboot, or failure:

```powershell
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml build-text --run-id 1
```

- It starts Docker Desktop and the `vn-ocr-vllm` container if needed (first
  start downloads ~2 GB of model weights into the `vn-ocr-hf` Docker volume).
- Each document is written atomically and committed once; finished documents
  are skipped on rerun.
- A failed document is retried on the next run, up to `vlm_ocr.max_attempts`
  (3). Attempts are counted before work starts, so a document that crashes the
  process cannot loop forever. `--retry-failed` gives exhausted documents a
  fresh set of attempts.
- An OCR-server outage does not spend attempts: the container is restarted and
  the document requeued; if the server cannot recover the run stops and asks
  for a rerun.
- Ctrl+C stops between page chunks and returns in-flight documents to pending
  (the supervisor waits up to two minutes for the worker to do so).
- Only one build-text process can run at a time (lock file in `VN_DATA/tmp`).
- When every document is finished it writes the quality audit
  `VN_DATA/quality/quality-text-v3/run-1.jsonl`, which adds document-level
  syllable validity (`WARN` below 0.93, `EXCLUDE` below 0.80).

Behaviour added during the full run (details in EXPERIMENT_LOG.md):

- The command supervises a worker process and restarts it after a native
  crash; documents in flight at a crash are re-run one at a time through
  PDFium, so only a faulty document spends attempts.
- A native page with under 800 characters and at least 50% image coverage is
  also OCR'd; OCR replaces it only when it reads ≥1.3× the text.
- `--recheck` re-tests built documents against the current rules and rebuilds
  those that fail, reusing previous OCR pages (only newly routed pages use the
  GPU). `--renormalize` rewrites TXT from page JSONL without OCR.

Pilot or targeted rerun:

```powershell
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml build-text --run-id 1 --limit 20
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml build-text --run-id 1 `
  --document-id SPH_2024_c043cd5f --document-id VNT_2010_bc43324b
```

Server control: `ocr-server start|stop|status`. Stop the server after the run
to free the GPU.

Outputs (profile `text-v3`):

```text
VN_DATA/processed/pages/text-v3/{ticker}/{year}/{document_id}.jsonl
VN_DATA/processed/text/text-v3/{ticker}/{year}/{document_id}.txt
```

Each JSONL line is one page: `page_number`, `text` (body in reading order;
tables as tab-separated rows), `furniture` (running headers, footers, page
numbers kept out of the body), `method` (`native`, `transcoded-tcvn3`,
`transcoded-vni`, `ocr-vlm`, `blank`, or a `-fallback`/`-preferred` native
variant, or `-render-failed` when the page could not be rendered),
`characters`, `validity`, `native_validity`, `native_method`, `verified` (a
short text layer over a large image that OCR confirmed), `rotation`,
`layout_regions`, `fallback_regions` (regions read by Tesseract after the VLM
looped), `error`, and `pdf_engine` (`pymupdf`, `pdfium`, or `pymupdf-repaired`
for PDFs whose page tree was rebuilt). SQLite table `document_texts` holds
per-document status, attempts, page-method counts, validity, and paths.

In the TXT, pages kept from a text layer are reshaped like OCR pages: hard line
wraps inside a paragraph are joined and bare page numbers at the page edges are
dropped; table rows with tab-separated cells are left as they are.

## 1. Objective and outputs

The pipeline preserves original PDFs and creates reproducible, NLP-ready text
while retaining enough provenance to trace every derived page to its source.

For each selected report, the expected outputs are:

1. The original annual-report PDF, preserved unchanged.
2. Page-level raw extracted text in JSON Lines format.
3. A document-level UTF-8 TXT file for ordinary NLP workflows.
4. Extraction and quality metadata in SQLite.
5. Checksums for both source and derived artifacts.

The pipeline does not extract standardized accounting values. The separate
`vnfinancialdata` dataset may later be joined by ticker and report year, but it
is not the source of these annual-report PDFs.

## 2. Fixed source and scope

The historical source is:

- **Dataset:** Vietnam Listed Companies Annual Reports PDF Dataset, 2000–2025
- **Version:** 1.0.0
- **Zenodo record:** `20949551`
- **DOI:** `10.5281/zenodo.20949551`
- **Selected report years:** 2008–2025 inclusive
- **Expected selected reports:** 13,884
- **License:** CC BY 4.0; attribution and the dataset citation must be retained

The selected reports are contained in four source archives:

| Archive | Archive coverage | Selected coverage | Published size |
| --- | ---: | ---: | ---: |
| `vn_bctn_2006_2010.zip` | 2006–2010 | 2008–2010 | 4.1 GB |
| `vn_bctn_2011_2015.zip` | 2011–2015 | 2011–2015 | 18.7 GB |
| `vn_bctn_2016_2020.zip` | 2016–2020 | 2016–2020 | 51.1 GB |
| `vn_bctn_2021_2025.zip` | 2021–2025 | 2021–2025 | 60.8 GB |

The total download is approximately 134.7 GB. Reports from 2006–2007 are present in the first required archive but are excluded from run membership and NLP processing.

The source record also provides:

- `file_index_full.csv`, the master document index;
- `checksums_pdf_sha256.csv`, per-PDF SHA-256 values;
- `checksums_archives_sha256.csv`, archive SHA-256 values;
- `coverage_by_year.csv` and `coverage_by_period.csv`; and
- `needs_review.csv` and `data_dictionary.csv`.

These metadata files must be downloaded and versioned before any large archive is downloaded.

## 3. Important terms

| Term | Meaning |
| --- | --- |
| Report year | The business year described by the annual report. This controls selection and storage paths. |
| Publication date | The date the report was disclosed, when known. A 2025 report may be published in 2026. |
| Source record ID | The stable identifier supplied by the dataset index. |
| Document ID | Pipeline identifier derived from the source, source record ID, and expected checksum. |
| Source artifact | An immutable downloaded archive or annual-report PDF. |
| Derived artifact | Page JSONL, document TXT, OCR PDF, or normalized text generated from a source PDF. |
| Native extraction | Text read directly from the PDF text layer. |
| OCR extraction | Text recognized from page images when the native text layer is absent or unusable. |
| Extraction profile | Versioned tool, settings, and normalization rules used to create derived text. |

Report year and publication date must never be substituted for one another. This is necessary to prevent look-ahead bias in downstream financial research.

## 4. End-to-end flow

```text
Load and validate YAML configuration
    |
    v
Create VN_DATA directories and initialize a separate SQLite database
    |
    v
Download Zenodo metadata and checksum manifests
    |
    v
Validate dataset version and build the 2008–2025 selection
    |
    v
Create or resume a stable run in SQLite
    |
    v
Download the four required ZIP archives with resumable partial files
    |
    v
Verify archive checksums
    |
    v
Safely extract selected PDFs and verify every PDF checksum
    |
    v
Extract native text page by page
    |
    +--> Quality acceptable --> write raw page JSONL
    |
    `--> Quality inadequate --> OCR affected pages --> write raw page JSONL
                                      |
                                      v
                           Normalize document text
                                      |
                                      v
                     Write TXT and quality/provenance metadata
                                      |
                                      v
                   verify / audit-quality / stats
```

## 5. Application interface

The companion package lives under `src/vn_report_pipeline/` and exposes a separate `vn-reports` command. The commands are:

| Command | Purpose |
| --- | --- |
| `catalog` | Download and validate Zenodo index/checksum metadata and register selected documents. |
| `download --run-id N` | Download required archives and extract selected PDFs. |
| `extract --run-id N` | Perform native page-level text extraction. |
| `ocr --run-id N` | OCR only pages/documents that fail configured text-quality thresholds. |
| `normalize --run-id N` | Create reproducible normalized TXT from page-level raw text. |
| `stats --run-id N` | Report source, extraction, OCR, normalization, and year counts. |
| `verify --run-id N` | Verify SQLite metadata, file presence, PDF validity, and optional checksums. |
| `audit-quality --run-id N` | Classify normalized text as `PASS`, `WARN`, or `EXCLUDE` without modifying artifacts. |
| `retry-failed --run-id N --stage STAGE` | Retry failures only for download, extraction, OCR, or normalization. |
| `reprocess --run-id N --from-stage STAGE` | Return a stage and its downstream stages to `PENDING` so new configured profiles are produced. |
| `run` | Execute the enabled stages in order; intended only after the pilot is validated. |

Operational commands:

```powershell
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml catalog `
  --start-year 2008 --end-year 2025

.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml stats --run-id 1
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml download --run-id 1
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml extract --run-id 1
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml ocr --run-id 1
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml normalize --run-id 1
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml verify --run-id 1 --full-checksum
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml audit-quality --run-id 1
```

### Reprocessing with v2 profiles

Stage statuses are stored per document, not per profile, so changing a profile
name in the config does not by itself make work pending. After changing
profiles, reset and rerun the stages in order. Run one stage command at a time,
because each command returns every stale `RUNNING` row in the run to `PENDING`:

```powershell
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml reprocess --run-id 1 --from-stage extraction
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml extract --run-id 1
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml ocr --run-id 1
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml normalize --run-id 1
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml audit-quality --run-id 1
```

Artifacts and page-quality rows are keyed by profile, so v1 outputs remain. The
v1 OCR pass ran at about 0.04 documents/s (roughly 3.5 days for 11,898
documents); expect a similar or longer v2 OCR pass, because v2 also sends
legacy-font and diacritic-stripped pages to OCR.

v2 changes:

- page text uses PyMuPDF content-stream order (`sort=False`);
- pages whose text layer is TCVN3/VNI legacy-font text, or Vietnamese whose
  diacritics an old embedded OCR layer stripped, are sent to OCR;
- normalization collapses horizontal padding, repairs line-end hyphenation only
  between Latin letters (never `2014-` + `2019` or Vietnamese), removes repeated
  headers and footers only from a page's first or last line, and restores the
  syllable spaces MuPDF's OCR drops after marked vowels (`quản trịdoanh` to
  `quản trị doanh`, `sựvà` to `sự và`, `vềCông` to `về Công`) where Vietnamese
  spelling makes the boundary certain;
- `quality-v2` measures line length after collapsing whitespace, flags legacy
  encodings, and marks a document `WARN` only when at least 5% of pages are bad
  or unresolved, or any page is severely corrupted.

The syllable repair cannot split ambiguous cases such as `tổchức`, because `c`
and `ch` are valid syllable endings. Downstream word segmentation should expect
some residual joined syllables on OCR pages.

The quality audit writes `VN_DATA/quality/quality-v2/run-N.jsonl` plus a compact
summary JSON. It conservatively excludes only structural mismatches, pervasive
severe layout corruption, binary/mojibake-like content, or extreme document
anomalies. Ordinary sparse pages, tables, and localized OCR noise are warnings.
`--limit N` is available for calibration; a later full run replaces that run's
partial report.

### Progress logging

Every long-running stage, including `verify --full-checksum`, reports its work
total, the first completed item, and another progress line after
`logging.progress_every` items or 30 seconds, whichever comes first. Progress
lines include percentage, successful and failed counts, throughput, elapsed
time, ETA, and the most recently completed item. Long native-extraction and OCR
documents also emit page-level heartbeats. Individual failures are logged
immediately. Full verification calculates each artifact checksum once, including
PDFs whose digest is compared with both SQLite and the source manifest.

Console output is concise. Full structured context is written to
`VN_DATA/logs/pipeline.jsonl` and can be followed from another PowerShell window:

```powershell
Get-Content .\VN_DATA\logs\pipeline.jsonl -Tail 20 -Wait
```

## 6. Configuration

```yaml
storage:
  root_directory: ../VN_DATA

dataset:
  provider: zenodo
  record_id: "20949551"
  dataset_version: "1.0.0"
  start_year: 2008
  end_year: 2025

download:
  max_workers: 2
  retry_limit: 5
  request_timeout_seconds: 120
  backoff_base_seconds: 2.0
  checksum_algorithm: sha256
  resume_partial_archives: true

extraction:
  max_workers: 4
  native_engine: pymupdf
  preserve_page_boundaries: true
  minimum_characters_per_page: 100
  minimum_document_text_coverage: 0.70

ocr:
  enabled: true
  engine: tesseract
  languages:
    - vie
    - eng
  mode: low_quality_pages_only

normalization:
  unicode_form: NFC
  remove_repeated_headers_footers: true
  repair_line_wrap_hyphenation: true
```

On the current workstation, the private configuration file is
`D:\Seed Grant Project\configs\vn_reports.yaml`. Because storage paths resolve
relative to the configuration file, `../VN_DATA` becomes
`D:\Seed Grant Project\VN_DATA`. This keeps both datasets under the same base
folder without mixing their databases or artifacts; do not relocate it to
`D:\VN_DATA` or a `C:` path.

Quality thresholds are versioned operating settings, not guarantees of research
fitness. Validate them against a manually reviewed sample before defining a
study''s inclusion rules.

## 7. Discovery and run membership

`catalog` uses the Zenodo record metadata and `file_index_full.csv` rather than
crawling stock-exchange pages.

It performs these steps:

1. Record the Zenodo record ID, DOI, dataset version, source URLs, and retrieval time.
2. Verify the downloaded metadata files against the hashes published by Zenodo.
3. Parse and validate source record IDs, tickers, report years, paths, sizes, and expected PDF checksums.
4. Select report years 2008–2025 inclusive.
5. Reject unsafe paths and malformed or duplicate source rows.
6. Create a stable selection fingerprint from provider, record ID, dataset version, and year range.
7. Insert documents in stable source-index order and assign operational batches.
8. Produce a coverage report before archive downloading begins.

Dataset index values are preserved exactly in provenance fields. Normalized ticker values may be added for queries, but they must not overwrite the original ticker fields.

Exchange membership is not assumed from the ticker alone. If HSX, HNX, or UPCoM membership is later enriched from another source, that source and effective dates must be stored separately because firms can transfer exchanges or change tickers.

## 8. Download and safe extraction

Archives are large, so downloads must stream to `.part` files and support HTTP range resume when the server permits it. Restarting the process must not discard a valid partial archive.

For each archive:

1. Reuse a complete file only after size and SHA-256 validation.
2. Resume a `.part` file only after confirming compatible server range behavior.
3. Apply bounded retries and exponential backoff to transient HTTP errors.
4. Flush and sync completed content before atomic rename.
5. Verify the archive checksum before extraction.
6. Reject ZIP entries with absolute paths, drive prefixes, or parent traversal.
7. Extract only files registered for the selected report years.
8. Validate each PDF signature, size, and expected SHA-256.
9. Atomically move each validated PDF to its final path.
10. Commit document and artifact status after every PDF.

Archive success and PDF success are separate states. A valid archive may contain a PDF that fails its individual checksum, and that problem must remain visible.

## 9. PDF text extraction for NLP

### Native extraction first

PyMuPDF extracts text independently for each page. The pipeline records page
number, text, character count, extraction duration, and warnings. Raw extraction
is immutable after it is committed under a versioned profile.

Native extraction is accepted only after document-level and page-level quality checks. Useful signals include:

- non-whitespace character count;
- proportion of pages with meaningful text;
- replacement/control-character rate;
- TCVN3/VNI legacy-font text and Vietnamese with stripped diacritics.

The implemented page check uses the non-whitespace character count, the
printable-character ratio, the replacement/control-character rate, and the
legacy-encoding checks above. Language detection is not implemented.

### Selective OCR

OCR is expensive and must not run across the entire corpus by default. Pages with a usable native text layer are retained. Only empty or low-quality pages are rendered and OCRed using Vietnamese and English language models.

The implementation uses Tesseract with pinned Vietnamese and English language
data. The engine is isolated behind the extraction layer so it can later be
benchmarked or replaced without changing document identity or raw PDFs.

OCR output never replaces native raw extraction silently. Each page stores its
method and quality metrics; the OCR language and DPI are recorded in the stage
configuration snapshot (`stage_executions.config_json`).

A page that remains blank or sparse after OCR is retained with its quality flag
and reported as a warning. It does not fail an otherwise usable document. Actual
OCR engine exceptions, corrupt inputs, or missing artifacts remain document-stage
failures. Native Tesseract diagnostics are suppressed at the console boundary;
the pipeline's structured progress, warning, and error records remain visible.

Each document's native OCR call runs in a disposable child process. A heap
corruption or access violation inside PyMuPDF/Tesseract therefore fails only that
document: the parent records the worker exit code and continues with the next
pending report. Repeating the normal `ocr` command skips that failed document;
`retry-failed --stage ocr` is reserved for an intentional later retry.

### Derived formats

Page JSONL is the canonical NLP extraction artifact:

```json
{"document_id":"ACB_2024_1a2b3c4d","ticker":"ACB","report_year":2024,"page_number":37,"text":"...","method":"native","character_count":2841,"printable_ratio":1.0,"replacement_ratio":0.0,"quality_score":1.0,"needs_ocr":false,"width":595.0,"height":842.0,"error":null}
```

The document TXT is a convenience derivative created by joining pages with explicit markers:

```text
<<<PAGE 1>>>
...

<<<PAGE 2>>>
...
```

Keeping page boundaries permits page citations, targeted OCR repair, layout-aware processing, and manual validation.

## 10. Text normalization

Raw extracted/OCR text and normalized text are different artifacts. Normalization may:

- apply Unicode NFC;
- standardize line endings;
- remove repeated page headers and footers only when confidently detected;
- repair line-wrap hyphenation between Latin letters only;
- restore syllable spaces dropped by OCR (v2);
- preserve paragraph and page boundaries; and
- remove illegal control characters.

Normalization must not silently:

- replace missing observations with zero;
- translate Vietnamese to English;
- discard tables or financial-statement sections;
- merge different annual reports; or
- overwrite source PDFs or raw extraction.

Every normalization revision receives a new profile identifier so an analysis can reproduce the exact text preparation used.

## 11. Storage layout

```text
D:\Seed Grant Project\VN_DATA\
|-- source_metadata/
|   `-- zenodo/20949551/1.0.0/
|       |-- file_index_full.csv
|       |-- checksums_pdf_sha256.csv
|       |-- checksums_archives_sha256.csv
|       |-- coverage_by_year.csv
|       |-- coverage_by_period.csv
|       |-- needs_review.csv
|       `-- data_dictionary.csv
|-- archives/
|   `-- zenodo/20949551/1.0.0/{archive}.zip
|-- raw/
|   `-- annual-reports/{ticker}/{report_year}/{document_id}.pdf
|-- processed/
|   |-- pages/{profile}/{ticker}/{report_year}/{document_id}.jsonl
|   `-- text/{profile}/{ticker}/{report_year}/{document_id}.txt
|-- quality/
|   `-- quality-{v1,v2}/{run-{id}.jsonl,run-{id}-summary.json}
|-- metadata/
|   `-- metadata.db
|-- logs/
|   `-- pipeline.jsonl
`-- tmp/
```

Source record IDs and checksums control identity; filenames and tickers alone do not. Batch numbers never affect final paths.

## 12. SQLite source of truth

The Vietnamese pipeline uses the separate database
`D:\Seed Grant Project\VN_DATA\metadata\metadata.db`. Sharing the SEC database
would create ambiguous identifiers and lifecycle rules.

| Table | Purpose |
| --- | --- |
| `schema_version` | Version of the Vietnamese metadata schema. |
| `datasets` | Provider, record ID, DOI, version, license, retrieval time, and citation. |
| `companies` | Normalized ticker plus source ticker and optional identity enrichment. |
| `documents` | One annual report per source record, with report year and source provenance. |
| `source_files` | Zenodo archive and index files with expected and actual checksums. |
| `artifacts` | PDF, page JSONL, and TXT metadata and checksums, keyed by profile. |
| `page_quality` | Per-page extraction method, counts, quality ratios, OCR need, and errors, keyed by profile. |
| `stage_executions` | Every stage attempt with profile, configuration snapshot, status, and error. |
| `document_texts` | Text build v3 per document and profile: status, attempts, page-method counts, validity, page JSONL and TXT paths, last error. |
| `runs` | Dataset selection, configuration snapshot, lifecycle state, and timestamps. |
| `run_documents` | Stable run membership, ordinal, and batch number. |

Document stages are tracked independently:

```text
catalog_status      PENDING -> SUCCESS / FAILED
download_status     PENDING -> RUNNING -> SUCCESS / FAILED
extraction_status   PENDING -> RUNNING -> SUCCESS / NEEDS_OCR / FAILED
ocr_status          NOT_REQUIRED / PENDING -> RUNNING -> SUCCESS / FAILED
normalize_status    PENDING -> RUNNING -> SUCCESS / FAILED
```

A run is fully successful only when every selected document has a valid source PDF, page JSONL, and normalized TXT. OCR success is required only for documents/pages classified as needing OCR.

## 13. Verification and quality reporting

Verification has separate levels:

1. **Catalog:** selected count, duplicate keys, safe paths, and complete expected checksums.
2. **Archive:** file presence, expected size, ZIP readability, and SHA-256.
3. **PDF:** PDF signature, readability, page count, size, and SHA-256.
4. **Extraction:** valid JSONL, unique ordered pages, page-count agreement, and UTF-8 text.
5. **OCR and normalization:** artifact presence, size, and checksum. Unresolved
   OCR pages are reported by `audit-quality`, not by `verify`.

The integrity verifier checks registered files, metadata, structure, size, and
optionally every checksum. It does not determine whether text is suitable for a
particular study.

`audit-quality` separately classifies normalized text:

| Label | Meaning | Operator action |
| --- | --- | --- |
| `PASS` | No configured anomaly was detected. | Eligible for sampling, subject to normal research review. |
| `WARN` | Sparse pages, tables, or localized OCR/layout noise. | Usually usable; inspect a stratified sample. |
| `EXCLUDE` | Severe structural, binary-looking, or pervasive text corruption. | Review before excluding from analysis. |

Run 1 produced 1,452 `PASS`, 11,041 `WARN`, and 1,364 `EXCLUDE` labels across
13,857 normalized reports. Labels are screening aids, not edits: the PDF, page
JSONL, normalized TXT, and SQLite stage statuses remain unchanged.

Quality reporting can be analyzed by report year and ticker, plus:

- native-only documents;
- documents receiving partial or full OCR;
- empty/low-text pages;
- median characters and pages per document;
- duplicate PDF checksums;
- checksum failures;
- unresolved extraction/OCR failures; and
- documents listed by the source as needing review.

Derived-text quality cannot be established by file presence alone. Any study
must manually review a stratified sample covering early scans, modern digital
PDFs, Vietnamese and English reports, text-heavy documents, and graphics-heavy
documents.

## 14. Interruption and recovery

Recovery mirrors the SEC pipeline while remaining stage-aware:

- Ctrl+C stops scheduling new work and lets active atomic operations settle.
- Stale `RUNNING` stage rows return to `PENDING` on restart.
- Valid archives, PDFs, page JSONL, and TXT artifacts are reused.
- A failed derived artifact never invalidates an already verified source PDF.
- `retry-failed --stage extraction` does not redownload PDFs.
- `retry-failed --stage download` does not erase valid derived artifacts for other documents.
- Changing a profile writes new derived artifacts beside the older ones, but
  stage statuses are per document: run `reprocess --from-stage STAGE` first.
- Run one stage command at a time against a run; each command resets every
  stale `RUNNING` row in the run, including another command's in-flight work.

## 15. Pilot procedure for a new profile or dataset version

Before adopting a new extraction/OCR profile or dataset version:

1. Download all small metadata and checksum files.
2. Register the complete 2008–2025 selection and confirm the expected 13,884 records.
3. Select approximately 100 reports across 2008, 2012, 2016, 2020, and 2025.
4. Obtain those PDFs from one downloaded archive or a controlled sample source.
5. Run native extraction and manually inspect quality.
6. Calibrate `NEEDS_OCR` thresholds.
7. OCR a representative low-quality subset.
8. Verify page counts, checksums, Vietnamese characters, and TXT provenance.
9. Estimate full-corpus CPU time and derived storage.
10. Approve the profile before applying it to the full corpus.

Because Zenodo packages reports in multi-year ZIP archives, a pilot that needs arbitrary PDFs may still require downloading one complete archive. The 4.1 GB 2006–2010 archive is the lowest-risk end-to-end test; only its 2008–2010 members enter the selected run.

## 16. Production procedure and completed checkpoint

For a new run, after the pilot passes:

1. Back up the pilot metadata database and record the accepted extraction profile.
2. Download the remaining required archives one at a time.
3. Verify each archive before extracting it.
4. Extract and verify selected PDFs before deleting any temporary data.
5. Run native extraction over all documents.
6. Review the quality report before scheduling OCR.
7. Run selective OCR only for flagged pages/documents.
8. Normalize text with a pinned profile.
9. Run full verification and retain the final statistics.
10. Record the dataset DOI/version, code commit, configuration, extraction profile, and OCR versions with every downstream study.

Production run 1 completed this sequence for dataset version `1.0.0`. It has
13,884 verified PDFs, 13,857 normalized reports, and 53,497 verified registered
artifacts. Its 27 explicit exceptions are 26 malformed source PDFs and one
isolated native OCR worker crash. The completed quality report is stored under
`VN_DATA/quality/quality-v1/`.

## 17. Explicitly deferred work

The following are not part of the initial 2008–2025 implementation:

- live HSX, HNX, or UPCoM discovery;
- collecting reports after report year 2025;
- standardized financial-statement value extraction;
- table reconstruction;
- translation;
- embedding generation or model-specific chunking;
- sentiment, ESG, readability, or topic-model features; and
- a combined SEC/Vietnam company identity database.

These are downstream or future-source concerns. The first milestone is a complete, verified, immutable PDF corpus with reproducible page-level Vietnamese/English text.

## 18. Attribution and research reproducibility

Retain the source license and cite the dataset in research outputs:

```text
Ngo, P. T. (2026). Vietnam Listed Companies Annual Reports PDF Dataset,
2000–2025 (Version 1.0.0) [Data set]. Zenodo.
https://doi.org/10.5281/zenodo.20949551
```

At minimum, each analysis should record:

- Zenodo record and DOI;
- dataset version;
- selected report years;
- document count;
- pipeline code commit;
- extraction and normalization profile IDs;
- OCR engine and language-model versions, when used; and
- the exact inclusion/exclusion rules applied after ingestion.
