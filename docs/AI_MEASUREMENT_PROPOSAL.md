# Measuring Bank AI Disclosure in SEC 10-K Filings (Revised Proposal v2)

Last updated: 2026-12-22

## 1. Objective and Scope

This study needs a clean, defensible, firm-year panel of bank AI usage and
disclosure variables to plug into empirical banking regressions. The previous
methodology proposal was too heavy for v1: it required sentence embeddings,
year-over-year cosine similarity ($\text{sim}_i^{\text{prev}}$), cross-peer
similarity ($\text{peer}_i$), novelty weights ($w_i$), and a composite index
($\text{AIDQ}_f$) whose parameters are hard to interpret in regressions.

Following team feedback, **v1 focuses on three transparent, directly
interpretable dimensions**:

1. **Extent** — whether and how much a bank discusses AI, broken down by the
   seven technology subcategories in `AI_keyword_2026.csv` and by 10-K section.
2. **Content** — whether an AI sentence reflects actual deployment, planned
   investment, risk/governance, or generic boilerplate.
3. **Specificity** — how concrete and verifiable the AI disclosure is (`0–2`).

A simple **cheap-talk ratio** is derived directly from Content and Specificity
at zero extra compute cost. Embedding-based novelty weights ($w_i$,
$\text{AIDQ}_f$) and quarterly/current filings (10-Q, 8-K) are deferred to an
optional v2 extension.

**Priority order:**

1. **US Banks (2009–2026)** — matched to `Bank_Ticker.xlsx` (645 unique
   `BANK_ID`s, including delisted banks). Target delivery: end of week.
2. **All SEC Sectors (2009–2026)** — exact same pipeline without the bank CIK
   filter, run immediately after the bank panel is delivered.

---

## 2. Corpus and Sample Construction

### 2.1 Existing Text Corpus

All inputs are already acquired, verified, and cleaned in `SEC_DATA`:

- **Clean text:** `SEC_DATA/processed/text/clean-v2/10-K/{cik}/{year}/{accession}.txt`
  (149,154 filings from 2009–2025 in Run 2 + 6,927 filings from 2026 in Run 7 =
  156,081 10-Ks). Paragraph wraps are repaired and Exhibit 13 (`EX-13`) annual
  report text is appended after `<<<EXHIBIT EX-13>>>` (critical for banks,
  1–3% of which place MD&A in Exhibit 13).
- **Metadata & co-registrants:** `SEC_DATA/metadata/metadata.db`, joining
  `filings`, `processed_artifacts` (`profile = 'clean-v2'`, `status = 'SUCCESS'`),
  and `filing_entities` (every co-registrant CIK, SIC code, state, and fiscal
  year end).

### 2.2 Bank Sample Crosswalk (`Bank_Ticker.xlsx` → SEC `CIK`)

`Bank_Ticker.xlsx` contains 690 rows covering 645 unique `BANK_ID`s (FRB RSSD
IDs), 633 unique `permco`/`permno`, and 668 unique `ticker`s across 2009–2026,
including delisted banks. Forty-two `BANK_ID`s have multiple tickers over time
(e.g., `BBT`/`TFC`, `OZRK`/`OZK`) and 20 tickers appear under more than one
`BANK_ID`. Because `Bank_Ticker.xlsx` has no `CIK` column and SEC's live ticker
file omits delisted firms, the crosswalk is built explicitly and audited:

1. **Primary link (recommended):** Obtain `cik` (or `gvkey`–`cik`) from the
   same CRSP/Compustat/NY Fed bank dataset used to construct `Bank_Ticker.xlsx`.
2. **Deterministic fallback & audit:** Cross-check against `filing_entities`
   filtered to banking SIC codes (`6021, 6022, 6029, 6035, 6036, 6711, 6712,
   6141, 6159, 6162, 6163`), SEC historical ticker mappings, and normalized
   company names. Any ticker-only match resolving to a non-bank SIC is rejected
   to prevent recycled-ticker contamination.
3. **Audit output & immediate path:** Save `bank_cik_crosswalk.csv` recording
   `(BANK_ID, permco, permno, ticker, cik, match_source, status, note)` plus
   `bank_unmatched.csv` so no bank is dropped silently. Before a WRDS link file
   is supplied, `--sample sic-banks` runs immediately across all active and
   delisted core-SIC banks (`6021, 6022, 6029, 6035, 6036, 6712`).

### 2.3 One Filing per `(cik, fiscal_year)`

- **Measurement window:** Scan all 2009–2026 filings (Run 2 + Run 7). Because
  most US banks have December 31 fiscal year-ends, FY 2025 10-Ks (filed
  Feb–Mar 2026) are already captured, yielding a complete **FY 2009–2025**
  bank-year regression panel (early non-calendar FY 2026 filings included when
  present).
- **Amendments:** Use original `filing_type = '10-K'` filings. Only fall back
  to `10-K/A` if a bank has no original `10-K` for that fiscal year (most
  `10-K/A` filings only amend Part III proxy disclosures).
- **Fiscal year:** Assign `fiscal_year` from `filings.report_date` (year of
  fiscal period end). If `report_date` is null, infer from `filing_date` (year
  minus 1 if filed Jan–Apr, else filing year).
- **Multi-filer deduplication:** Join via `filing_entities.cik` so subsidiary
  and co-registrant banks are not missed; if a bank files multiple 10-Ks for
  the same fiscal year, keep the latest non-amendment `10-K` by `filing_date`.

---

## 3. Stage 1 — Deterministic Keyword Scan and Subcategory Extent

### 3.1 Dictionary (`AI_keyword_2026.csv`)

We use the team's 510-keyword dictionary (`AI_keyword_2026.csv`), which covers
both classical and modern AI across seven subcategories:

| Subcategory | Keywords | Examples |
| --- | ---: | --- |
| `ML` | 202 | `machine learning`, `ML`, `neural net`, `random forest`, `pytorch` |
| `NLP` | 96 | `natural language processing`, `NLP`, `BERT`, `topic modeling` |
| `GenAI` | 68 | `generative ai`, `large language model`, `LLM`, `gpt-4`, `RAG` |
| `GeneralAI` | 48 | `artificial intelligence`, `AI`, `explainable ai`, `AI risk` |
| `Other` | 44 | `ai/ml`, `ml/ai`, `hugging face`, `vertex ai`, `semantic search` |
| `CV` | 37 | `computer vision`, `image recognition`, `opencv` |
| `Agent` | 15 | `ai agent`, `agentic ai`, `langchain`, `copilot studio` |

Tracking all seven subcategories separately directly addresses the concern about
zero pre-ChatGPT disclosure: it lets the team observe empirically whether `ML`,
`NLP`, or `GeneralAI` produce usable bank variation prior to 2022–2023, and
pinpoint when each group surges.

### 3.2 Exact Tier Matching Rules

Each keyword is compiled strictly according to its `tier` in the CSV:

- **`tier1` (43 keywords):** Case-sensitive, whole-token match — cannot be part
  of a longer alphanumeric word (`(?<![A-Za-z0-9_])KEYWORD(?![A-Za-z0-9_])`).
- **`tier2` (192 keywords):** Case-insensitive, whole-token match.
- **`tier3` (275 keywords):** Case-insensitive substring match (can appear within
  a longer word, e.g., `machine learning`, `standard ml librar`).

### 3.3 Sentence Segmentation and Section Tagging

- Split `clean-v2` paragraphs into sentences using a deterministic financial-text
  sentence splitter (protecting abbreviations such as `Inc.`, `Corp.`, `U.S.`,
  `No.`, `Jan.`, `N.A.`, `LL.M.`, and decimal numbers).
- Tag each sentence with its approximate 10-K section using lightweight heading
  detection:
  - `item1_business` (Item 1 — Business)
  - `item1a_risk` (Item 1A — Risk Factors)
  - `item7_mda` (Item 7 — MD&A, including `EX-13` MD&A when present)
  - `other` (all other items / unmapped)
- Record `n_sentences` and `n_words` for every filing, and extract every
  matched sentence along with its immediately preceding and following sentence
  (`prev_sentence`, `sentence`, `next_sentence`) for Stage 2.

### 3.4 Mandatory Pilot False-Positive Audit

Short `tier1` acronyms in `AI_keyword_2026.csv` are known to collide with
banking terminology:

- `ML` → **Merrill Lynch** (e.g., broker-dealer, underwriting, Bank of America)
- `LLM` → **Master of Laws (`LL.M.` / `LLM`)** in executive/director biographies
- `LDA` → **Loss Distribution Approach** (Basel II/III operational risk)
- `BERT`, `LUIS` → ALL-CAPS personal names in signature blocks or exhibits
- `AI` → standalone acronym in tables, footnotes, or non-AI abbreviations

Before running Stage 2, Stage 1 emits a **keyword audit table** (total hits,
bank-year hits, pre-2023 vs. post-2023 hits, and 5 random example sentences for
each top-hit keyword). Obvious mechanical false positives (e.g., `LL.M.` degree
strings) can be noted and documented, while ambiguous hits are resolved
cleanly by the Stage 2 classifier.

---

## 4. Stage 2 — Single-Pass LLM Classification (Disambiguation, Content, Specificity)

Because AI mentions are sparse in bank 10-Ks (roughly 0.2 per filing in 2023
and ~4 in 2026), Stage 1 narrows ~10,000+ bank 10-Ks down to a manageable set
of matched sentences (estimated 10,000–30,000 sentences total).

Each matched sentence is classified **once** with its `±1` sentence context and
`section` label into a strict JSON object (**zero leakage**: `company_name`,
`ticker`, `cik`, `BANK_ID`, `fiscal_year`, `filing_date`, and `report_date` are
intentionally withheld from the prompt to prevent entity halo bias and temporal
prior leakage):

```json
{
  "is_ai": 1,
  "content_type": "actual_use",
  "specificity": 2
}
```

### 4.1 Classification Rubric

1. **`is_ai` (`0` or `1`) — Disambiguation**
   - `1`: The matched term genuinely refers to artificial intelligence, machine
     learning, NLP, computer vision, generative AI, or AI agents.
   - `0`: False positive (e.g., `ML` = Merrill Lynch, `LLM` = Master of Laws,
     `LDA` = Loss Distribution Approach, personal name `BERT`/`LUIS`, unrelated
     acronym, or table artifact). When `is_ai = 0`, set
     `content_type = "not_ai"` and `specificity = 0`.

2. **`content_type` (mutually exclusive when `is_ai = 1`)**
   - `actual_use`: The bank currently deploys or uses AI in internal operations,
     products, customer service, underwriting, fraud/AML, or trading.
   - `plan_investment`: The bank plans to adopt, pilot, develop, hire for, or
     invest in AI in the future.
   - `risk_governance`: Discussion of AI-related risks, cybersecurity/fraud
     threats from AI, regulatory/compliance exposure, model risk management, or
     AI governance/ethics policies.
   - `generic_boilerplate`: General industry commentary, macro trends, or
     mentions of competitors/third parties using AI with no concrete firm
     deployment, plan, or governance action.

3. **`specificity` (`0`, `1`, or `2` when `is_ai = 1`)**
   - `0` (**Generic**): Vague statement with no concrete use case, business
     line, tool, or metric.
     - *Example:* "Rapid advances in artificial intelligence may reshape the
       financial services industry and affect our competitive position."
       → `generic_boilerplate`, `specificity = 0`.
   - `1` (**Functional**): Names a concrete banking function, process, or
     application (e.g., fraud detection, credit underwriting, AML monitoring,
     customer-service chatbot, loan document processing, call-center support).
     - *Example:* "We use machine learning models to detect anomalous card
       transactions and support anti-money laundering monitoring."
       → `actual_use`, `specificity = 1`.
   - `2` (**Concrete / Verifiable**): Names a specific internal system, product,
     vendor/model, organizational unit, measurable dollar/headcount investment,
     or concrete quantitative outcome.
     - *Example:* "In 2025 we deployed our proprietary generative AI assistant
       Erica/LLM Suite to 45,000 commercial bankers, reducing credit memo
       drafting time by 30%."
       → `actual_use`, `specificity = 2`.

### 4.2 Optional Post-Delivery Validation Protocol (Paper Appendix)

No manual data annotation is required to train or run the pipeline. For
delivery, a quick 15-minute spot check of `keyword_audit.csv` and
`example_sentences.md` verifies false-positive removal. When preparing the
paper appendix for referees, `eval-gold` supports an optional **150-sentence
stratified gold set** (50 from 2009–2022, 100 from 2023–2026) reporting:

- `is_ai`: precision, recall, F1 (target ≥ 0.92 F1)
- `content_type`: accuracy and macro-F1 (target ≥ 0.80 macro-F1)
- `specificity`: exact accuracy and quadratic-weighted Cohen's $\kappa$
  (target ≥ 0.75)

---

## 5. Stage 3 — Final Bank-Year Variables

The deliverable is a single analysis-ready table (`bank_ai_panel_2009_2026.csv`
and `.parquet`) at the `(BANK_ID, permco, permno, cik, fiscal_year)` level.

Let $N_f$ be the total number of sentences in filing $f$, and let
$N_f^{\text{AI}}$ be the number of validated (`is_ai = 1`) AI sentences.

| Dimension | Variable | Formula / Definition |
| --- | --- | --- |
| **Identifiers** | `BANK_ID`, `permco`, `permno`, `ticker`, `cik`, `fiscal_year`, `accession_number`, `filing_date`, `report_date`, `filing_type`, `n_sentences`, `n_words` | Panel keys and filing size controls |
| **Extent (Overall)** | `ai_any` | $\mathbb{1}(N_f^{\text{AI}} > 0)$ (extensive margin) |
| | `ai_sent_count` | $N_f^{\text{AI}}$ (validated AI sentences) |
| | `ai_sent_per_1k` | $1000 \times N_f^{\text{AI}} / N_f$ (disclosure intensity) |
| | `log_ai_sent` | $\ln(1 + N_f^{\text{AI}})$ |
| **Extent (Subcategories)** | `ai_any_{sub}`, `ai_sent_{sub}` | Validated (`is_ai = 1`) indicator & sentence count for each of `GeneralAI`, `ML`, `GenAI`, `NLP`, `CV`, `Agent`, `Other` |
| **Extent (Section)** | `ai_sent_business_mda` | Validated AI sentences in Item 1 (Business) + Item 7 (MD&A) |
| | `ai_sent_risk` | Validated AI sentences in Item 1A (Risk Factors) |
| **Content** | `ai_sent_actual_use`, `ai_sent_plan`, `ai_sent_risk_gov`, `ai_sent_generic` | Validated sentence counts per content bucket |
| | `ai_share_actual_use`, `ai_share_plan`, `ai_share_risk_gov`, `ai_share_generic` | Share of $N_f^{\text{AI}}$ (`NaN` when $N_f^{\text{AI}} = 0$) |
| | `ai_actual_use_any` | $\mathbb{1}(\text{ai\_sent\_actual\_use} > 0)$ |
| **Specificity** | `ai_spec_mean` | Mean `specificity` (`0–2`) over validated AI sentences (`NaN` when $N_f^{\text{AI}} = 0$) |
| | `ai_spec_high_count` | Count of validated AI sentences with `specificity == 2` |
| | `ai_spec_weighted_per_1k` | $1000 \times \frac{1}{N_f} \sum_{i \in \text{AI}} \frac{1 + s_i}{3}$ (specificity-weighted intensity, $0$ when no AI) |
| **Optional Bonus** | `cheap_talk_ratio` | $\frac{N_f^{\text{generic}} + N_f^{\text{plan}, s=0}}{N_f^{\text{AI}}}$ (`NaN` when $N_f^{\text{AI}} = 0$) |

**Robustness companion columns:** Include `raw_ai_any`, `raw_ai_sent_count`,
and `raw_ai_sent_{sub}` (pre-LLM dictionary counts) in a companion file (or
prefixed columns) so the team can verify that regression results hold with and
without LLM disambiguation.

---

## 6. Deferred v2 Extensions (Not Required for End-of-Week Delivery)

- **All-sector panel:** Run the identical pipeline with `--all-firms` over all
  156,081 10-Ks once the bank panel is verified and delivered.
- **Novelty weights ($w_i$, $\text{sim}_i^{\text{prev}}$, $\text{peer}_i$):**
  Only if referees or co-authors later request boilerplate-adjusted persistence
  measures; can be computed downstream directly from `classified_sentences.jsonl`
  without re-scanning or re-classifying.
- **10-Q and 8-K expansion:** Add quarterly/event-study frequency using the
  already-cleaned `clean-v2` 10-Q and 8-K corpora.
