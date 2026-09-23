# Vietnam Annual-Report Pipeline Implementation Plan

Last updated: 2026-09-24

This is the engineering status and remaining-work plan. For commands and
runtime behavior, use the
[Vietnam workflow runbook](VIETNAM_ANNUAL_REPORT_PIPELINE.md). For the shortest
operator path, use the [README](../README.md).

## Completion definition

The historical 2008–2025 milestone is complete when:

- every selected dataset row has a verified PDF or an explicit source failure;
- native extraction, selective OCR, and normalization are restart-safe;
- every successful NLP document has page JSONL, normalized TXT, checksums,
  provenance, and version identifiers;
- full verification reconciles SQLite with all registered files; and
- quality anomalies are visible for research review rather than silently lost.

Live exchange crawling and post-2025 updates are separate future milestones.

## Phase status

| Phase | Deliverable | Status |
| --- | --- | --- |
| 0 | Source, license, environment, and storage preflight | Complete |
| 1 | Separate package and `vn-reports` CLI | Complete |
| 2 | Configuration, atomic storage, and SQLite schema | Complete |
| 3 | Zenodo catalog and stable run membership | Complete |
| 4 | Resumable archive download and checksum validation | Complete |
| 5 | Safe PDF extraction and reconciliation | Complete |
| 6 | Native page extraction and quality scoring | Complete |
| 7 | Selective `vie+eng` OCR with process isolation | Complete |
| 8 | Versioned page JSONL and normalized TXT | Complete |
| 9 | Stats, verification, recovery, retry, and quality audit | Complete |
| 10 | Offline automated tests and operator documentation | Complete; 49 tests pass |
| 11 | Pilot and threshold calibration | Complete for `native-v1` / `ocr-v1` / `normalize-v1` |
| 12 | Full historical production run | Complete with 27 explicit exceptions |
| 13 | Research-specific quality review | In progress |

## Production checkpoint

Run 1 uses Zenodo record `20949551`, dataset version `1.0.0`, and report years
2008–2025.

| Measure | Result |
| --- | ---: |
| Cataloged PDFs | 13,884 |
| Tickers | 1,391 |
| Downloaded and verified PDFs | 13,884 |
| Reports with usable native page artifacts | 13,858 |
| Reports completing selective OCR | 11,898 |
| Normalized reports | 13,857 |
| Registered artifacts passing full verification | 53,497 |
| Explicit pipeline exceptions | 27 |

The 27 exceptions comprise 26 malformed source PDFs and one isolated native OCR
worker crash. They remain recorded in SQLite; successful upstream artifacts are
not discarded.

The completed `quality-v1` audit classified the 13,857 normalized reports as:

| Label | Count | Interpretation |
| --- | ---: | --- |
| `PASS` | 1,452 | No configured anomaly detected |
| `WARN` | 11,041 | Reviewable sparse-page, table, OCR, or layout noise |
| `EXCLUDE` | 1,364 | Severe structural/text anomaly requiring review |

The high `WARN` count is intentionally conservative. It is not an automatic
exclusion list.

## Implemented reliability controls

- Dataset metadata, archive hashes, PDF hashes, tool versions, and profiles are
  retained as provenance.
- Large archive downloads use `.part` files, validated range resume, bounded
  retries, and atomic promotion.
- ZIP extraction rejects unsafe paths and validates every selected PDF.
- Stages have independent statuses, so extraction/OCR/normalization failures do
  not trigger unnecessary redownloads.
- Native PDF and OCR work is isolated per document; a native crash is recorded
  without terminating the corpus-wide run.
- Raw PDFs never change. New extraction or normalization profiles create new
  derived artifacts.
- Long stages and full verification log progress, throughput, elapsed time,
  ETA, and the current document.
- `verify` is read-only unless an explicit repair option is used; the quality
  audit is always non-destructive.

## Remaining work

### 1. Review quality labels

Create a reproducible sample across early/middle/recent years, multiple
tickers, native/OCR-heavy reports, and all three quality labels. Manually check:

- page order and missing pages;
- Vietnamese diacritics and English sections;
- tables and multi-column reading order;
- repeated headers/footers;
- blank or graphics-only pages; and
- whether each `EXCLUDE` reason is suitable for the planned NLP task.

Record the sampling seed, reviewed document IDs, decision, and reviewer notes.

### 2. Freeze a research release

For each study, retain:

- Zenodo DOI and dataset version;
- code commit and configuration snapshot;
- SQLite backup after all writers stop;
- extraction, OCR, normalization, and quality profile IDs;
- full-verification output and quality summary; and
- the exact `PASS`/`WARN`/`EXCLUDE` inclusion policy.

### 3. Handle exceptions deliberately

Do not retry deterministic malformed PDFs indefinitely. Retry the isolated OCR
failure only after an OCR dependency or implementation change that could alter
the outcome. Any manual replacement source must be registered with distinct
provenance; it must not overwrite the original dataset artifact.

## Acceptance checks for future changes

A new dataset or profile version must pass all of these gates:

1. Catalog counts and checksums reconcile with source metadata.
2. Interrupted archive/PDF work resumes without corrupt promotion.
3. Unsafe ZIP paths and disguised/corrupt content are rejected.
4. Page count/order and UTF-8 serialization are verified on a mixed sample.
5. OCR is limited to candidate pages and records engine/language versions.
6. Normalization is deterministic for fixed inputs and a fixed profile.
7. Stale `RUNNING` state recovers and failed-only retry preserves successes.
8. Full offline tests pass on Windows.
9. Full verification reports no unexplained filesystem/database mismatch.
10. A stratified manual review finds no unresolved systematic text-loss issue.

## Deferred backlog

- live HSX, HNX, and UPCoM crawling;
- post-2025 incremental collection;
- company identity resolution across ticker changes;
- table reconstruction and structured accounting values;
- translation, embeddings, and model-specific chunking;
- cloud/object-storage and distributed processing; and
- a public API or user interface.

Each deferred capability needs its own source, legal, schema, reliability, and
acceptance review.

## Maintenance rule

When implementation or production state changes, update in the same commit:

1. this phase/status plan;
2. the workflow runbook if behavior or data contracts changed;
3. the README if an operator command or prerequisite changed; and
4. the project-level [implementation status](../IMPLEMENTATION_PLAN.md).

Do not call a stage complete merely because code exists. Its outputs must pass
the documented acceptance checks or remain explicit exceptions.
