from __future__ import annotations

import json
import logging
import random
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ai_measure_pipeline.config import AiMeasureConfig
from ai_measure_pipeline.database import AiMeasureStore, SecReadOnlyRepository, utc_now
from ai_measure_pipeline.io_utils import (
    ProcessLock,
    sha256_text,
    write_csv_atomic,
    write_json_atomic,
    write_jsonl_atomic,
)
from ai_measure_pipeline.keywords import KeywordMatcher
from ai_measure_pipeline.logging_config import log_event
from ai_measure_pipeline.models import (
    SUBCATEGORIES,
    SECTIONS,
    MatchedSentence,
    ScannedFilingRecord,
    SelectedFiling,
)
from ai_measure_pipeline.text_splitter import split_and_tag_document


_WORKER_MATCHER: KeywordMatcher | None = None
_WORKER_SEC_ROOT: Path | None = None
_WORKER_SAMPLE_TAG: str = ""


def _init_scan_worker(keywords_csv: str, sec_data_root: str, sample_tag: str) -> None:
    global _WORKER_MATCHER, _WORKER_SEC_ROOT, _WORKER_SAMPLE_TAG
    _WORKER_MATCHER = KeywordMatcher.from_csv(Path(keywords_csv))
    _WORKER_SEC_ROOT = Path(sec_data_root)
    _WORKER_SAMPLE_TAG = sample_tag


def _scan_one_worker(
    filing: SelectedFiling,
) -> tuple[SelectedFiling, tuple[ScannedFilingRecord, list[MatchedSentence]] | None, str | None]:
    assert _WORKER_MATCHER is not None and _WORKER_SEC_ROOT is not None
    try:
        return filing, _scan_one_filing(filing, _WORKER_SEC_ROOT, _WORKER_MATCHER, _WORKER_SAMPLE_TAG), None
    except FileNotFoundError as exc:
        return filing, None, str(exc)


def _resolve_clean_text_path(sec_data_root: Path, relpath: str) -> Path:
    normalized = relpath.replace("\\", "/").lstrip("/")
    candidate = sec_data_root / normalized
    if candidate.exists():
        return candidate
    # Support clean_text_relpath stored relative to parent or absolute.
    raw = Path(relpath)
    if raw.is_absolute() and raw.exists():
        return raw
    return candidate


def _scan_one_filing(
    filing: SelectedFiling,
    sec_data_root: Path,
    matcher: KeywordMatcher,
    sample_tag: str,
) -> tuple[ScannedFilingRecord, list[MatchedSentence]]:
    text_path = _resolve_clean_text_path(sec_data_root, filing.clean_text_relpath)
    text = text_path.read_text(encoding="utf-8")
    digest = sha256_text(text)
    tagged, n_words = split_and_tag_document(text)

    raw_subcat_counts: dict[str, int] = {sub: 0 for sub in SUBCATEGORIES}
    raw_section_counts: dict[str, int] = {sec: 0 for sec in SECTIONS}
    matched: list[MatchedSentence] = []

    candidates = matcher.candidate_patterns_for_document(text)
    n_sentences = len(tagged)
    if candidates:
        for pos, (sentence_idx, section, sent_text) in enumerate(tagged):
            keywords, subcats, tiers = matcher.match_sentence_with_candidates(sent_text, candidates)
            if not keywords:
                continue
            prev_sent = tagged[pos - 1][2] if pos > 0 else ""
            next_sent = tagged[pos + 1][2] if pos + 1 < n_sentences else ""
            uid = f"{filing.accession_number}:{sentence_idx}"
            matched.append(
                MatchedSentence(
                    sentence_uid=uid,
                    accession_number=filing.accession_number,
                    cik=filing.cik,
                    fiscal_year=filing.fiscal_year,
                    sentence_idx=sentence_idx,
                    section=section,
                    prev_sentence=prev_sent,
                    sentence=sent_text,
                    next_sentence=next_sent,
                    matched_keywords=keywords,
                    matched_subcategories=subcats,
                    matched_tiers=tiers,
                )
            )
            for sub in subcats:
                raw_subcat_counts[sub] = raw_subcat_counts.get(sub, 0) + 1
            raw_section_counts[section] = raw_section_counts.get(section, 0) + 1

    record = ScannedFilingRecord(
        accession_number=filing.accession_number,
        cik=filing.cik,
        company_name=filing.company_name,
        sic=filing.sic,
        fiscal_year=filing.fiscal_year,
        fiscal_year_source=filing.fiscal_year_source,
        filing_date=filing.filing_date,
        report_date=filing.report_date,
        filing_type=filing.filing_type,
        n_sentences=n_sentences,
        n_words=n_words,
        n_raw_ai_sentences=len(matched),
        raw_subcat_counts=raw_subcat_counts,
        raw_section_counts=raw_section_counts,
        sample_tag=sample_tag,
        text_sha256=digest,
        scanned_at=utc_now(),
    )
    return record, matched


class ScanService:
    """Stage 1 deterministic scanner over clean-v2 SEC 10-K filings."""

    def __init__(self, config: AiMeasureConfig, logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger

    def run(
        self,
        *,
        sample_tag: str,
        ciks: set[str] | None,
        start_year: int | None = None,
        end_year: int | None = None,
        workers: int | None = None,
        limit: int | None = None,
        rescan: bool = False,
    ) -> dict[str, Any]:
        yr_start = start_year if start_year is not None else self.config.scan.start_year
        yr_end = end_year if end_year is not None else self.config.scan.end_year
        n_workers = workers if workers is not None else self.config.scan.max_workers

        matcher = KeywordMatcher.from_csv(self.config.paths.keywords_csv)
        with SecReadOnlyRepository(self.config.sec_metadata_db) as sec_repo:
            selected, funnel = sec_repo.select_10k_filings(
                ciks=ciks,
                start_year=yr_start,
                end_year=yr_end,
                text_profile=self.config.scan.text_profile,
                include_amendments_fallback=self.config.scan.include_amendments_fallback,
            )

        log_event(
            self.logger,
            logging.INFO,
            "scan_selected",
            f"Selected {len(selected):,} 10-K filings for sample '{sample_tag}' ({yr_start}-{yr_end})",
            sample=sample_tag,
            start_year=yr_start,
            end_year=yr_end,
            funnel=funnel,
        )

        with ProcessLock(self.config.lock_path), AiMeasureStore(self.config.measure_db_path) as store:
            store.initialize()
            store.set_metadata("last_scan_funnel", funnel)
            store.set_metadata("last_scan_sample", sample_tag)
            store.set_metadata("keywords_csv", str(self.config.paths.keywords_csv))
            store.set_metadata("config_snapshot", self.config.snapshot())

            already_done = set() if rescan else store.already_scanned_accessions()
            pending_by_acc: dict[str, SelectedFiling] = {}
            for f in selected:
                if f.accession_number not in already_done and f.accession_number not in pending_by_acc:
                    pending_by_acc[f.accession_number] = f
            pending = list(pending_by_acc.values())
            if limit is not None:
                pending = pending[:limit]

            total_unique_selected = len({f.accession_number for f in selected})
            skipped = total_unique_selected - len(pending_by_acc)
            total_pending = len(pending)
            started = time.monotonic()
            completed = 0
            total_hits = 0
            missing_files = 0
            batch_buffer: list[tuple[ScannedFilingRecord, list[MatchedSentence]]] = []
            commit_every = max(50, min(200, self.config.logging.progress_every))

            if total_pending > 0:
                use_processes = n_workers > 1 and total_pending >= 16
                log_event(
                    self.logger,
                    logging.INFO,
                    "scan_started",
                    (
                        f"Scanning {total_pending:,} pending unique filings ({skipped:,} already scanned) "
                        f"with {n_workers} {'processes' if use_processes else 'threads'}"
                    ),
                    pending=total_pending,
                    skipped=skipped,
                    workers=n_workers,
                    mode="process" if use_processes else "thread",
                )

                def _record_result(
                    filing: SelectedFiling,
                    result: tuple[ScannedFilingRecord, list[MatchedSentence]] | None,
                    missing_err: str | None,
                ) -> None:
                    nonlocal completed, total_hits, missing_files
                    if missing_err is not None or result is None:
                        missing_files += 1
                        log_event(
                            self.logger,
                            logging.WARNING,
                            "scan_missing_file",
                            f"Clean text file missing for {filing.accession_number}: {missing_err}",
                            accession_number=filing.accession_number,
                            relpath=filing.clean_text_relpath,
                        )
                        return
                    batch_buffer.append(result)
                    total_hits += len(result[1])
                    completed += 1

                    if len(batch_buffer) >= commit_every:
                        store.upsert_scan_batch(batch_buffer)
                        batch_buffer.clear()

                    if completed % self.config.logging.progress_every == 0 or completed == total_pending:
                        elapsed = max(0.001, time.monotonic() - started)
                        rate = completed / elapsed
                        eta = (total_pending - completed) / rate if rate > 0 else 0.0
                        pct = 100.0 * completed / total_pending
                        log_event(
                            self.logger,
                            logging.INFO,
                            "scan_progress",
                            (
                                f"Scan {completed:,}/{total_pending:,} ({pct:.1f}%) | "
                                f"{rate:.1f} filings/s | ETA {eta:.0f}s | hits={total_hits:,}"
                            ),
                            completed=completed,
                            total=total_pending,
                            rate=round(rate, 2),
                            hits=total_hits,
                        )

                try:
                    if use_processes:
                        with ProcessPoolExecutor(
                            max_workers=n_workers,
                            initializer=_init_scan_worker,
                            initargs=(
                                str(self.config.paths.keywords_csv),
                                str(self.config.paths.sec_data_root),
                                sample_tag,
                            ),
                        ) as pool:
                            for filing, result, missing_err in pool.map(
                                _scan_one_worker, pending, chunksize=4
                            ):
                                _record_result(filing, result, missing_err)
                    else:
                        with ThreadPoolExecutor(max_workers=n_workers, thread_name_prefix="scan") as pool:
                            futures = [
                                (
                                    filing,
                                    pool.submit(
                                        _scan_one_filing,
                                        filing,
                                        self.config.paths.sec_data_root,
                                        matcher,
                                        sample_tag,
                                    ),
                                )
                                for filing in pending
                            ]
                            for filing, future in futures:
                                try:
                                    res = future.result()
                                except FileNotFoundError as exc:
                                    _record_result(filing, None, str(exc))
                                    continue
                                _record_result(filing, res, None)
                except BaseException:
                    if batch_buffer:
                        store.upsert_scan_batch(batch_buffer)
                        batch_buffer.clear()
                    raise
                if batch_buffer:
                    store.upsert_scan_batch(batch_buffer)
                    batch_buffer.clear()

            scanned_accessions = store.already_scanned_accessions()
            selected_scanned = [f for f in selected if f.accession_number in scanned_accessions]
            store.upsert_filing_cik_links(selected_scanned, sample_tag)

            export_scan_artifacts(store, self.config.paths.output_root / "scan", ciks=ciks)

        return {
            "sample": sample_tag,
            "selected": len(selected),
            "unique_accessions_selected": total_unique_selected,
            "skipped_already_scanned": skipped,
            "scanned_now": completed,
            "missing_files": missing_files,
            "new_matched_sentences": total_hits,
            "funnel": funnel,
        }


def export_scan_artifacts(
    store: AiMeasureStore,
    scan_dir: Path,
    *,
    ciks: set[str] | None = None,
) -> None:
    """Atomically export Stage 1 filing index, raw subcategory counts, and matched sentences."""
    filings = store.fetch_scanned_filings(ciks=ciks)
    index_fields = (
        "accession_number", "cik", "company_name", "sic", "fiscal_year",
        "fiscal_year_source", "filing_date", "report_date", "filing_type",
        "n_sentences", "n_words", "n_raw_ai_sentences", "sample_tag",
    )
    write_csv_atomic(
        scan_dir / "filing_index.csv",
        index_fields,
        [{k: r[k] if r[k] is not None else "" for k in index_fields} for r in filings],
    )

    sub_cols = [f"raw_sent_{sub.lower()}" for sub in SUBCATEGORIES]
    sec_cols = [f"raw_sent_{sec}" for sec in SECTIONS]
    extent_fields = (
        "accession_number", "cik", "fiscal_year", "n_sentences", "n_words",
        "raw_ai_any", "raw_ai_sent_count", *sub_cols, *sec_cols,
    )
    extent_rows: list[dict[str, Any]] = []
    for r in filings:
        sub_counts = json.loads(r["raw_subcat_counts_json"])
        sec_counts = json.loads(r["raw_section_counts_json"])
        row: dict[str, Any] = {
            "accession_number": r["accession_number"],
            "cik": r["cik"],
            "fiscal_year": r["fiscal_year"],
            "n_sentences": r["n_sentences"],
            "n_words": r["n_words"],
            "raw_ai_any": 1 if int(r["n_raw_ai_sentences"]) > 0 else 0,
            "raw_ai_sent_count": int(r["n_raw_ai_sentences"]),
        }
        for sub in SUBCATEGORIES:
            row[f"raw_sent_{sub.lower()}"] = int(sub_counts.get(sub, 0))
        for sec in SECTIONS:
            row[f"raw_sent_{sec}"] = int(sec_counts.get(sec, 0))
        extent_rows.append(row)
    write_csv_atomic(scan_dir / "filing_extent_raw.csv", extent_fields, extent_rows)

    sentences = store.fetch_matched_sentences(ciks=ciks)
    write_jsonl_atomic(
        scan_dir / "matched_sentences.jsonl",
        [
            {
                "sentence_uid": s.sentence_uid,
                "accession_number": s.accession_number,
                "cik": s.cik,
                "fiscal_year": s.fiscal_year,
                "sentence_idx": s.sentence_idx,
                "section": s.section,
                "prev_sentence": s.prev_sentence,
                "sentence": s.sentence,
                "next_sentence": s.next_sentence,
                "matched_keywords": list(s.matched_keywords),
                "matched_subcategories": list(s.matched_subcategories),
                "matched_tiers": list(s.matched_tiers),
            }
            for s in sentences
        ],
    )


def generate_audit_report(
    store: AiMeasureStore,
    keywords_csv: Path,
    output_dir: Path,
    *,
    top_keywords: int = 40,
    sample_per_keyword: int = 5,
    seed: int = 42,
    ciks: set[str] | None = None,
) -> dict[str, Any]:
    """Generate keyword_audit.csv and subcategory_by_year.csv for Day-1 review."""
    matcher = KeywordMatcher.from_csv(keywords_csv)
    kw_meta: dict[str, tuple[str, str]] = {}
    for entry in matcher.entries:
        kw_meta.setdefault(entry.keyword, (entry.tier.value, entry.subcategory))

    filings = store.fetch_scanned_filings(ciks=ciks)
    sentences = store.fetch_matched_sentences(ciks=ciks)
    rng = random.Random(seed)

    # Keyword-level stats
    kw_total: Counter[str] = Counter()
    kw_pre2023: Counter[str] = Counter()
    kw_2023p: Counter[str] = Counter()
    kw_filings: dict[str, set[str]] = defaultdict(set)
    kw_samples: dict[str, list[str]] = defaultdict(list)

    for sent in sentences:
        snippet = sent.sentence[:350]
        for kw in sent.matched_keywords:
            kw_total[kw] += 1
            kw_filings[kw].add(sent.accession_number)
            if sent.fiscal_year < 2023:
                kw_pre2023[kw] += 1
            else:
                kw_2023p[kw] += 1
            # Deterministic reservoir sampling.
            bucket = kw_samples[kw]
            seen = kw_total[kw]
            if len(bucket) < sample_per_keyword:
                bucket.append(f"[{sent.fiscal_year}|{sent.section}] {snippet}")
            else:
                pos = rng.randint(0, seen - 1)
                if pos < sample_per_keyword:
                    bucket[pos] = f"[{sent.fiscal_year}|{sent.section}] {snippet}"

    sample_cols = [f"sample_{i}" for i in range(1, sample_per_keyword + 1)]
    audit_fields = (
        "keyword", "tier", "subcategory", "total_hits", "unique_filings",
        "hits_pre_2023", "hits_2023_plus", *sample_cols,
    )
    audit_rows: list[dict[str, Any]] = []
    for kw, count in kw_total.most_common():
        tier_str, subcat = kw_meta.get(kw, ("unknown", "Other"))
        row: dict[str, Any] = {
            "keyword": kw,
            "tier": tier_str,
            "subcategory": subcat,
            "total_hits": count,
            "unique_filings": len(kw_filings[kw]),
            "hits_pre_2023": kw_pre2023[kw],
            "hits_2023_plus": kw_2023p[kw],
        }
        samples = kw_samples[kw]
        for i in range(sample_per_keyword):
            row[f"sample_{i + 1}"] = samples[i] if i < len(samples) else ""
        audit_rows.append(row)

    write_csv_atomic(output_dir / "keyword_audit.csv", audit_fields, audit_rows)

    # Subcategory surge by fiscal year (answers pre-2022 coverage question directly).
    by_year: dict[int, dict[str, Any]] = {}
    for r in filings:
        fy = int(r["fiscal_year"])
        entry = by_year.setdefault(
            fy,
            {
                "fiscal_year": fy,
                "n_filings": 0,
                "n_any_ai": 0,
                **{f"n_{sub.lower()}": 0 for sub in SUBCATEGORIES},
            },
        )
        entry["n_filings"] += 1
        sub_counts = json.loads(r["raw_subcat_counts_json"])
        if int(r["n_raw_ai_sentences"]) > 0:
            entry["n_any_ai"] += 1
        for sub in SUBCATEGORIES:
            if int(sub_counts.get(sub, 0)) > 0:
                entry[f"n_{sub.lower()}"] += 1

    surge_fields = (
        "fiscal_year", "n_filings", "n_any_ai", "pct_any_ai",
        *[col for sub in SUBCATEGORIES for col in (f"n_{sub.lower()}", f"pct_{sub.lower()}")],
    )
    surge_rows: list[dict[str, Any]] = []
    for fy in sorted(by_year):
        e = by_year[fy]
        denom = max(1, e["n_filings"])
        row = {
            "fiscal_year": fy,
            "n_filings": e["n_filings"],
            "n_any_ai": e["n_any_ai"],
            "pct_any_ai": round(100.0 * e["n_any_ai"] / denom, 2),
        }
        for sub in SUBCATEGORIES:
            key = sub.lower()
            row[f"n_{key}"] = e[f"n_{key}"]
            row[f"pct_{key}"] = round(100.0 * e[f"n_{key}"] / denom, 2)
        surge_rows.append(row)

    write_csv_atomic(output_dir / "subcategory_by_year.csv", surge_fields, surge_rows)

    summary = {
        "scanned_filings": len(filings),
        "matched_sentences": len(sentences),
        "active_keywords": len(audit_rows),
        "top_keywords": audit_rows[:top_keywords],
        "subcategory_by_year": surge_rows,
    }
    write_json_atomic(output_dir / "audit_summary.json", summary)
    return summary
