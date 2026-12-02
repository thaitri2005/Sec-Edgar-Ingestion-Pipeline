# Data Pipeline Implementation Status

Last updated: 2026-12-03

This file is the project-level status record. Use the [README](README.md) for
commands, the [SEC runbook](docs/PIPELINE_WORKFLOW.md) for SEC internals, and
the [Vietnam runbook](docs/VIETNAM_ANNUAL_REPORT_PIPELINE.md) for PDF/OCR
internals.

## Current state

| Pipeline | Historical scope | Acquisition | NLP-ready output | State |
| --- | --- | ---: | ---: | --- |
| SEC 10-K, run 2 | 2009–2025 | 149,157 / 149,158 | 149,154 clean-v2 TXT | Operational |
| SEC 10-Q, run 4 | 2009–2025 | 375,989 / 375,990 | 375,984 clean-v2 TXT | Operational |
| SEC 8-K, run 6 | 2018–2025 | 560,166 / 560,166 | 560,164 clean-v2 TXT | Operational |
| SEC 10-K, run 7 | 2026 | 6,927 / 6,927 | 6,927 clean-v2 TXT | Refresh after 2026 closes |
| Vietnam, run 1 | 2008–2025 | 13,884 / 13,884 PDFs | 13,857 normalize-v1 TXT (unreliable) | text-v3: 13,880 built |

Vietnam `text-v3` is the research text: 13,880 of 13,884 reports, audited
`PASS` 13,180, `WARN` 693, `EXCLUDE` 11 (labels do not alter artifacts). The
earlier `normalize-v1` text and `quality-v1` labels are superseded.

## Delivered architecture

Both pipelines provide:

- installable Python packages and separate command-line interfaces;
- immutable source artifacts and versioned derived text;
- SQLite-backed run membership, checkpoints, status, and provenance;
- atomic writes, checksums, content validation, and structured JSONL logs;
- bounded retries, interruption recovery, and failed-only retry; and
- offline tests using temporary storage and mocked network responses.

The SEC pipeline discovers quarterly `master.idx` records, downloads complete
submission TXT plus primary HTML when available, and extracts `clean-v1` text
from only the primary filing document.

The Vietnam pipeline catalogs a fixed Zenodo dataset, downloads and verifies
archives/PDFs, performs native page extraction, selectively applies `vie+eng`
OCR, normalizes page-ordered text, and produces non-destructive quality labels.

The schemas and runtime roots remain separate because SEC filings use CIKs,
accessions, and forms, while Vietnam reports use dataset records, tickers,
years, and PDFs.

## Current workstation layout

```text
D:\Seed Grant Project\
|-- SEC_DATA\   # SEC runtime data; ignored by Git
|-- VN_DATA\    # Vietnam runtime data; ignored by Git
|-- configs\
|-- docs\
`-- src\
```

Relative config paths resolve from the config file directory. The checked-in
layout therefore keeps both large data roots on `D:` beside the repository.

## Remaining work

### Immediate

1. After 2026 closes: `discover --refresh` and `download` run 7 for 10-Ks filed
   late in 2026.
2. Inspect a stratified sample of Vietnam `WARN` and `EXCLUDE` records.
3. Decide and document research-specific inclusion rules; do not treat every
   warning as an exclusion.
4. Save database backups, config snapshots, code revision, and QA summaries
   with each downstream study.

### Deferred

- live HSX/HNX/UPCoM collection and post-2025 Vietnam updates;
- table reconstruction and standardized accounting-value extraction;
- translation, embeddings, and model-specific chunking;
- cloud/object-storage or distributed execution; and
- a combined SEC/Vietnam company-identity layer.

## Acceptance and maintenance

A stage is complete only when its output is accounted for as successful or as
an explicit reviewed failure, no work remains silently pending, and verification
reconciles SQLite with the filesystem.

When behavior changes, update the README command path, the relevant runbook,
this status file, and automated tests in the same commit. The detailed Vietnam
phase history and acceptance gates are in
[docs/VIETNAM_IMPLEMENTATION_PLAN.md](docs/VIETNAM_IMPLEMENTATION_PLAN.md).
