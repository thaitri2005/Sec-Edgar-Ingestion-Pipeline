# Data Pipeline Implementation Status

Last updated: 2026-09-24

This file is the project-level status record. Use the [README](README.md) for
commands, the [SEC runbook](docs/PIPELINE_WORKFLOW.md) for SEC internals, and
the [Vietnam runbook](docs/VIETNAM_ANNUAL_REPORT_PIPELINE.md) for PDF/OCR
internals.

## Current state

| Pipeline | Historical scope | Acquisition | NLP-ready output | State |
| --- | --- | ---: | ---: | --- |
| SEC 10-K, run 2 | 2009–2025 | 149,157 / 149,158 | 149,154 clean TXT | Operational |
| SEC 10-Q, run 4 | 2009–2025 | 375,989 / 375,990 | 375,984 clean TXT | Operational |
| SEC 8-K, run 6 | 2018–2025 | 560,166 / 560,166 | 560,164 clean TXT | Operational |
| Vietnam, run 1 | 2008–2025 | 13,884 / 13,884 PDFs | 13,857 normalize-v1 TXT (unreliable) | Build text-v3 (pilot passed) |

The Vietnam integrity check passed all 53,497 registered artifacts. Its
`quality-v1` audit classified 1,452 documents as `PASS`, 11,041 as `WARN`, and
1,364 as `EXCLUDE`. These labels do not alter source or derived artifacts.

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

1. Generate `clean-v2` for runs 4 and 6 (run 2 first) and `extract-headers`
   for every run.
2. Discover and download 2026 10-K filings so fiscal 2025 is covered.
3. Run the Vietnam text build v3 over the corpus (`vn-reports build-text
   --run-id 1`, ~2–3 days; restartable). Design and benchmark:
   docs/EXPERIMENT_LOG.md.
4. Inspect a stratified sample of Vietnam `WARN` and `EXCLUDE` records.
5. Decide and document research-specific inclusion rules; do not treat every
   warning as an exclusion.
6. Save database backups, config snapshots, code revision, and QA summaries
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
