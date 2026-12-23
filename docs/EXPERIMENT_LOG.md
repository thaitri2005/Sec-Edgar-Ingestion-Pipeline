# Experiment and Decision Log

Chronological record of what was tried, what was measured, and why the current
design is what it is. Read this before changing the text pipelines so earlier
experiments are not repeated or silently undone. Newest entries last.

---

## 2026-11-27 — Repository-wide review

**Question:** Before building the firm-level AI-use metric, are the existing
SEC and Vietnam corpora fit for NLP?

**Method:** Read all pipeline code; queried both SQLite databases read-only;
sampled stored outputs; an independent read-only review of the Vietnam code.

**Findings and actions:**

| Area | Finding (evidence) | Action |
| --- | --- | --- |
| SEC clean text | ~50% of 10-K texts had sentences split across lines: HTML source newlines were kept. 1,242 sampled 10-Ks: 894,899 mid-sentence breaks. | `clean-v2` treats HTML source whitespace as spaces: 46,723 breaks (−95%), 0 content loss (non-whitespace char counts within 1%). |
| SEC encoding | 1 of 3,244 sampled 10-Ks had U+FFFD from non-UTF-8 bytes. | `clean-v2` decodes non-UTF-8 documents as cp1252. |
| SEC coverage | 1–3% of 10-Ks (mostly banks) put MD&A in Exhibit 13; primary-only extraction dropped it (sample of 2,081). | `clean-v2` appends EX-13 after `<<<EXHIBIT EX-13>>>`. |
| SEC identity | 2.3% of 10-Ks (3,502 of 149,157; an early 2,558-filing sample overstated this at 8%) have several filers; discovery stores the accession under the lowest CIK in the master index (e.g. ABS trust depositors). No SIC codes in the DB. | New `extract-headers` command and `filing_entities` table (every filer, SIC, state, fiscal year end). |
| SEC failures | 227 clean-text failures; 217 recovered by the already-fixed parser (`process-text --retry-failed`); 10 are blank/stub/image-only. | Retried 2026-11-27. |
| SEC robustness | Mid-body connection drops ("Response ended prematurely") were not retried; it killed 10-Q discovery run 3. | `SecClient.get_text` retries truncated bodies. |
| SEC throughput | Work-list queries rescanned finished rows each batch (rate decayed 42→17 filings/s). | Ordinal cursor in `text_processing_items` / `header_pending_items`. |
| SEC scope | Filing years end in 2025, so most fiscal-2025 10-Ks (filed early 2026) are missing. | Open: needs a 2026 discovery run. |
| VN text | `get_text(sort=True)` scrambled OCR pages (48% of pages) into word salad; SPH_2024 p5 was 91% spaces. Legacy TCVN3/VNI fonts and diacritic-stripped old OCR layers were never OCR'd; hyphen repair corrupted "2014-\n2019"; most WARN/EXCLUDE labels measured padding. | v2 profiles (see VIETNAM runbook), then superseded by text build v3 below. |

---

## 2026-11-28 — Vietnamese OCR engine selection (text build v3)

**Question:** What gives the highest-quality Vietnamese text from ~13,900
annual-report PDFs on this workstation (RTX 4080 SUPER 16 GB, Ryzen 9 9900X,
31 GB RAM)?

**Research (web, Nov 2026):** OmniDocBench v1.6 leaders among open models are
~1B document VLMs: PaddleOCR-VL-1.6 (96.3), MinerU2.5-Pro, GLM-OCR. No public
benchmark covers printed Vietnamese with tone marks. SenOCR-Vi is a Vietnamese
LoRA fine-tune of PaddleOCR-VL-1.6 (self-reported +1.9 on a 160-page VI set).
Chandra-OCR-2 (5B) scored highest in SenOCR's own table but is 5× larger.

**Environment constraints discovered:**
- `vllm/vllm-openai:latest` (v0.34) needs CUDA 13; driver 576.57 supports 12.9 →
  use `vllm/vllm-openai:v0.32.0-cu129`.
- That image crashes importing `torchcodec` (audio); vLLM tolerates its absence,
  so the container runs `pip uninstall -y torchcodec` before `vllm serve`.
- Per-request `mm_processor_kwargs` need `--trust-request-mm-kwargs`; the
  encoder cache is sized from the server's default `max_pixels` (set 4 MP).
- PaddlePaddle is not needed: transformers 5.24 ships PP-DocLayoutV3 and
  PP-LCNet (orientation) natively in PyTorch. PP-DocLayoutV4 weights are not
  published.
- Port 8000 is taken on this machine; the server uses 127.0.0.1:8765.
- Installing tools via `curl | sh` is blocked by the session's safety policy.

**Benchmark design** (`benchmarks/vn_ocr/`, details in its README): 60 gold
digital pages whose clean text layer is the reference (all years), 60 degraded
copies (blur/skew/noise/JPEG), 25 real scans, 10 legacy-font and 10 garbled
pages scored by syllable validity. Token F1 is order-insensitive; CER median
is reported because reading-order differences inflate the mean.

**Iterations and results** (digital token F1 / degraded token F1):

1. Tesseract (v1/v2 engine): 0.712 / 0.683.
2. PaddleOCR-VL whole page, 1.6 MP: 0.767; mean CER 0.69 because some pages
   looped (5–7× the page's text) and tone marks were lost to downscaling.
3. Whole page at 4 MP: median CER 0.124 but still loops; slow; some 400s.
4. Layout regions + PaddleOCR-VL per crop: 0.877 after fixing a blank-detection
   bug (8× downscale erased thin grey strokes, which emptied regions and grey
   scans; ink is now measured relative to the page background).
5. + orientation classifier (PP-LCNet; rotated landscape pages had recall ≈0)
   and table-cell newline fix: **0.893 / 0.859**, scan validity 0.996.
6. SenOCR-Vi in the same pipeline: 0.890 / 0.855, slower (0.76–1.0 pages/s).

**Decision:** layout + PaddleOCR-VL-1.6 regions. SenOCR-Vi is within noise and
slower; the official model is Apache-2.0 and natively BF16. GLM-OCR was not
tested: lower OmniDocBench score and different prompt/table formats.

**Throughput:** region concurrency was the bottleneck (32 in flight); at 96
crops in flight and `--max-num-seqs 128` the GPU runs 94–99% busy and OCR
reaches ~1.7 OCR pages/s. Mixed documents (native pages skip OCR) ran at
3–4 pages/s in the pilot.

---

## 2026-11-28 — Text build v3 production design

`vn-reports build-text` (`src/vn_report_pipeline/textbuild.py`), per page:

1. Native text layer if it is valid (≥100 non-space chars, syllable validity
   ≥0.90, printable/replacement checks). Exact and free.
2. Else TCVN3/VNI transcoding (`vietnamese.py`) if that makes it valid. On
   legacy documents validity goes from ~0.2–0.3 to ~0.99; VNT_2010 (VNI font
   not embedded, so even OCR read garbage) converts cleanly.
3. Else render (200 DPI, ≤16 MP) → orientation → layout → region OCR
   (text `OCR:`, tables `Table Recognition:` → tab-separated rows; pictures,
   charts, seals skipped; headers/footers/page numbers kept apart as
   `furniture`). Looping output is retried with a higher repetition penalty,
   then read by Tesseract; truncated output gets a larger token budget.
4. OCR wins unless the rejected native layer is clearly more valid.

Robustness: per-document atomic outputs and a single-transaction commit; an
attempt is counted before work starts (a crash cannot loop forever; stale
RUNNING rows at their last attempt become FAILED); OCR-server outages refund
the attempt and restart the container; Ctrl+C releases rows; a file lock stops
two concurrent builds; MuPDF/PDFium calls share one lock (not thread-safe).

PDF recovery chain: MuPDF → PDFium → page-tree rebuild from surviving `/Page`
objects (keeps whichever finds more pages). Recovered 22 of the 26 PDFs that v1
could not open (1,093 pages). BSQ_2019, HDG_2011, KLB_2019, KSB_2019 are
truncated in the Zenodo source itself (checksums match the manifest) and remain
permanent failures.

**Independent code review (2026-11-28)** found 13 issues, all fixed: crash-loop
cap for stale RUNNING rows; endless re-queue on per-document server errors;
concurrent lazy model loading (it caused the pilot's "meta tensor" failures);
white-on-dark pages read as blank; garbage text layers accepted when nothing
was scorable; native fallback not validated; picture-only pages sent to
whole-page OCR; sibling region requests not cancelled; Ctrl+C semantics;
non-atomic commit; dot leaders flagged as loops; merged table cells shifting
columns; normalization collapsing empty table cells.

**Pilot (13 hand-picked hard documents, run twice with the same command):**
12 built, validity 0.994–0.9998; KLB_2019 fails (truncated source). Retries,
resume, page-tree repair, transcoding (HBC, SDC, VNT), re-OCR of garbled layers
(MCC), unknown legacy font (PVX, via OCR) and blank-page handling (PIV) all
verified.

**Open items:**
- Full corpus run (~13,870 documents; estimated 2–3 days).
- Ambiguous OCR syllable joins ("tổchức") remain rare but possible.
- Decorative title fonts sometimes lose tone marks ("loi cam on").
- SEC: generate clean-v2 for runs 4 and 6; 2026 10-K discovery for fiscal 2025.

---

## 2026-11-28 — SEC upgrade completed; Vietnam full build started

- 10-K clean-v2: 149,154 built, 3 failed (known blank/stub/image-only filings).
- Filer headers: 1,085,312 filings, 0 failures. Multiple filers: 10-K 2.3%,
  10-Q 1.5%, 8-K 1.9%. 98.8% of 10-Ks have an SIC code on the first filer.
- Vietnam `build-text --run-id 1` started 08:31 local, detached (PID 10484);
  ~2.1 pages/s while sharing the disk with the SEC job. At 14% (1,978
  documents) the only failure was BSQ_2019, a truncated source PDF.

---

## 2026-11-30 — SEC clean-v2 complete for all forms

- 10-Q clean-v2: 375,984 built, 5 failed; 8-K clean-v2: 560,164 built,
  2 failed. Same blank/stub filings that fail clean-v1. `clean-v2` is now the
  NLP text for every SEC form.
- Vietnam text build at 59% (8,237 documents); its only failures are the four
  truncated source PDFs (BSQ_2019, HDG_2011, KLB_2019, KSB_2019).

---

## 2026-11-30 – 2026-12-03 — Full Vietnam text build and post-build fixes

**Throughput tuning.** With 3 documents in flight the GPU idled between page
chunks (median 82% busy, minimum 39%). Raising documents in flight 3→6, pages
per chunk 8→12, region requests 96→160, and vLLM sequences 128→192 lifted OCR
from 1.17 to 1.46 pages/s. These are now the defaults.

**Native crash handling.** SSH_2024 corrupts the heap inside MuPDF
(0xC0000374), killing the process (the same file crashed the v1 Tesseract
stage). Added: `build-text` supervises a worker process and restarts it after a
crash; documents in flight at a crash are re-run one at a time first, so only
the culprit spends attempts; such documents, and any whose previous build used
PDFium, are read through PDFium instead of MuPDF. SSH_2024 builds via PDFium.
Two later crashes healed without intervention.

**Audit gaps found after the first full pass** (PASS 3,963 / WARN 9,523 /
EXCLUDE 398):

1. `extreme_line_length` flagged 9,224 documents: v3 writes one paragraph per
   line, so the v1 padding check no longer applies. Disabled for text-v3.
2. Old embedded OCR layers with stripped diacritics ("Cong ty co phan") passed
   syllable validity, because toneless syllables are well-formed. Native text
   must now also pass the legacy/diacritics detector. 975 documents affected.
3. Short text layers over large images: a digital-signature stamp over a
   scanned letter, or a heading over a table pasted as an image. In a sample of
   40 such pages OCR found more than twice the text on 15. Native pages under
   800 characters with ≥50% image coverage are now also OCR'd; OCR is kept only
   if it reads ≥1.3× the characters and is valid.
4. Wingdings/Symbol bullets appeared as private-use code points (117k in 2,137
   documents); normalization maps them to "•".

`build-text --recheck` re-tests built documents against current rules and
requeues failures (6,340 documents for item 3, 975 for item 2). Rebuilds reuse
the previous OCR result of every page that went through OCR before, so only
newly routed pages use the GPU: 180k pages were not re-OCR'd, and 7,124
documents rebuilt in about 10 hours instead of an estimated 2 days.
`build-text --renormalize` rewrites TXT from page JSONL without OCR.

**Final result:** 13,880 of 13,884 documents built (BSQ_2019, HDG_2011,
KLB_2019, KSB_2019 are truncated in the source). 730,374 pages, of which 398,214
were OCR'd. Audit: PASS 13,187, WARN 686, EXCLUDE 11.

- WARN: median validity 0.998; mostly financial-table pages (symbols/numbers),
  plus 172 documents with a very degraded scan the model read without tone marks.
- EXCLUDE: the 4 missing documents and 7 low-validity documents (mostly
  page-tree-repaired PDFs with legacy fonts).
- Accepted limitations: pages that are photos, ads, or section dividers produce
  no text (layout treats their display text as part of the picture); about
  2,700 U+FFFD characters remain across 730k pages.

---

## 2026-12-03 — Fiscal 2025 10-Ks and whole-system recheck

**2026 10-K run (run 7).** 6,927 filings discovered on 2026-12-03 (Q1 5,253,
Q2 993, Q3 424, Q4 to date 257), all acquired (one HTTP 502 retried), verified,
clean-v2 text and headers built. Report periods: 5,886 fiscal 2025, 982 fiscal
2026, 58 earlier. Q4 was incomplete at discovery; `discover --refresh` (new)
appends later filings to the same run.

**Integrity.** Vietnam full-checksum verify: 13,884/13,884 documents
consistent. SEC: all 1,085,302 clean-v2 files present with recorded sizes; a
1,500-filing sample per form had no empty output, HTML residue, or control
characters (one U+FFFD in the 10-K sample). All 27,760 text-v3 artifacts match.

**Independent review findings fixed:**

- SEC: only the first EX-13 part was appended and a PDF copy could be appended
  as garbage → all text parts appended, binary copies skipped; one cp1252
  exhibit forced the whole submission through cp1252 → per-document decoding;
  a hidden void element (`<img style="display:none">`) swallowed following
  text; discovery ordinals advanced for already-present filings, so a replay
  could silently drop new ones → ordinals assigned to new filings only.
  Affected clean-v2 filings were re-extracted: 2,683 10-Ks with EX-13 and 11
  filings with mojibake (2,694 total, 0 failures). Clean-v2 now holds
  1,092,229 filings (runs 2, 4, 6, 7); the 10 failures are blank/stub filings.
- Vietnam: native pages were hard-wrapped (median 31 characters per line) with
  inline page numbers, unlike OCR pages → paragraph joins and edge page-number
  removal (median 60), applied with `--renormalize`; audit then PASS 13,180,
  WARN 693, EXCLUDE 11. Also: supervisor Ctrl+C now lets the worker release its
  rows; verified native records and render failures are no longer reused when
  rules change; recheck takes the run lock, requeues in batches, honours
  `--document-id`, survives a crash, and measures image coverage on PDFium;
  the audit ignores stale TXT of requeued documents that failed; five
  consecutive generation failures on a healthy-looking server abort the run.

---

## 2026-12-22 – 2026-12-23 — AI-disclosure measure: banks, then all sectors

**Question:** Can keyword matching plus a local LLM label give a firm-year AI
measure that separates use, plans, risk talk and boilerplate, for banks and
then for every 10-K filer?

**Setup.** `ai-measure`: Stage 1 keyword scan of clean-v2 10-K text, Stage 2
sentence labels (`is_ai`, content, specificity) from Qwen2.5-14B-Instruct-AWQ on
local vLLM (temperature 0), Stage 3 firm-year panel. Fiscal years 2009–2026;
fiscal 2026 is partial. Outputs are in `SEC_DATA/derived/ai-measure-v1/`.

**Bank scan (`--sample sic-banks`).** 8,328 filings from 1,027 CIKs, 5,575
matched sentences, 0 missing files. The first scanner ran at 1.2 filings/s;
with the document prefilter and process pool (`ca281bd`) it ran at 53.9
filings/s (8,308 filings in 2 min 34 s).

**Bank labels, prompt v1 → v2.** v1 labelled all 5,575 sentences with 0 failures
(4,807 AI, 707 filings), but QA of the output found:

| Finding in v1 | Action |
| --- | --- |
| `specificity = 2` was never assigned | Calibrated prompt v2 (`d1ac798`) |
| Some sentences had the wrong content label | Calibrated prompt v2 (`d1ac798`) |
| Panel CSV had two `ai_sent_other` columns | Section count renamed `ai_sent_sec_other` (`d1ac798`) |
| First v2 run: 10 of 5,575 sentences exceeded the 2,048-token limit | `max_model_len` 3072 (`f8fec9c`); all 10 passed on retry |

Final bank v2 panel: 5,575/5,575 labelled, 4,694 validated AI sentences in 693
filings, backed up in `panel_banks_v2/`. `specificity = 2` is now used (30
sentences: 20 actual use, 10 risk/governance).

**Bank crosswalk.** With SEC `company_tickers.json`, 243 of 645 `BANK_ID`s
matched (240 CIKs), giving 3,567 bank-years. That file lists current tickers
only, so delisted and acquired banks are mostly missing: survivorship bias.
Three CIKs are each shared by two `BANK_ID`s.

**Full-corpus scan (`--sample all`).** 128,362 company-years, 18,722 CIKs, 125,222
unique filings, 205,318 matched sentences, 0 missing files, 21 min (91.4
filings/s, 12 processes).

**Non-bank QA before the full run.** The `--limit 200` pilot (200 succeeded, 173
AI) was all AMD, because rows are taken in accession order. A separate random
and keyword-stratified probe, not saved to the database, was therefore read by
Claude: of 157 sentences labelled AI in a random 200, about 1–2 were clear false
positives (typically "AI" in a company name), below the 15% stop rule. The 60
longest inputs fitted the context limit. This was not a human-coded validation
and did not measure recall.

**Full-corpus labels and panel.** 199,543/199,543 remaining sentences succeeded,
0 failures, 4 h 06 m 44 s (13.5 sentences/s), with the same v2 prompt as the banks
(`prompt_sha256` `0c00d1a6…`). The panel has 128,362 company-years, 16,496 with
validated AI, and 170,001 validated AI sentences out of 207,548. These sentence
totals count a filing once per co-filing company, so they exceed the unique
count of 205,318.

| Content | Specificity 0 | 1 | 2 |
| --- | ---: | ---: | ---: |
| Actual use | 390 | 37,715 | 9,891 |
| Plan/investment | 6,690 | 13,786 | 741 |
| Risk/governance | 32,616 | 38,518 | 445 |
| Generic boilerplate | 29,209 | 0 | 0 |

**Share of company-years with `ai_any = 1`.** Banks are the SIC-code sample, which
is also included in all sectors.

| Fiscal year | All sectors, n | All sectors, % | Banks, n | Banks, % |
| --- | ---: | ---: | ---: | ---: |
| 2009 | 9,178 | 0.8 | 723 | 0.0 |
| 2010 | 8,747 | 0.9 | 683 | 0.0 |
| 2011 | 8,369 | 1.0 | 657 | 0.0 |
| 2012 | 8,072 | 1.1 | 587 | 0.0 |
| 2013 | 7,952 | 1.3 | 554 | 0.0 |
| 2014 | 7,811 | 1.5 | 536 | 0.0 |
| 2015 | 7,521 | 1.8 | 505 | 0.0 |
| 2016 | 7,259 | 2.6 | 473 | 0.0 |
| 2017 | 7,037 | 5.0 | 453 | 0.2 |
| 2018 | 6,875 | 7.6 | 444 | 1.6 |
| 2019 | 6,723 | 9.4 | 429 | 2.6 |
| 2020 | 6,935 | 12.3 | 411 | 4.1 |
| 2021 | 7,647 | 16.9 | 398 | 6.0 |
| 2022 | 7,336 | 18.5 | 382 | 7.9 |
| 2023 | 6,838 | 35.6 | 374 | 32.1 |
| 2024 | 6,606 | 51.1 | 359 | 57.7 |
| 2025 | 6,518 | 63.2 | 341 | 77.4 |

**Open items:**
- Crosswalk: needs the WRDS `permco -> cik` link to recover delisted banks.
- Outside banks, `actual_use` includes selling AI products (e.g. AMD chips), so it
  is not a measure of AI adoption.
- `example_sentences.md` follows accession order, so all its examples are AMD and
  do not represent the corpus.
- Possible false negatives: the three AMD sentences shown there as `not_ai` look
  like real AI mentions. The rate is unknown.
- Labels still need hand-coding on a random sample that includes rejected
  sentences.
