from __future__ import annotations

import csv
import json
import logging
import math
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from ai_measure_pipeline.config import AiMeasureConfig
from ai_measure_pipeline.database import AiMeasureStore, utc_now
from ai_measure_pipeline.io_utils import (
    sha256_file,
    write_csv_atomic,
    write_json_atomic,
    write_text_atomic,
)
from ai_measure_pipeline.logging_config import log_event
from ai_measure_pipeline.models import (
    CONTENT_COLUMN_MAP,
    ClassificationStatus,
    MatchedSentence,
    SECTIONS,
    SUBCATEGORIES,
)
from ai_measure_pipeline.prompts import prompt_sha256


class IncompleteClassificationError(RuntimeError):
    """Raised when matched sentences lack SUCCESS classifications and allow_incomplete is False."""


def _git_revision() -> str | None:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return res.stdout.strip() if res.returncode == 0 and res.stdout.strip() else None
    except (OSError, subprocess.SubprocessError):
        return None


def _fmt_float(value: float | None, decimals: int = 6) -> str:
    if value is None:
        return ""
    return f"{value:.{decimals}f}"


def _panel_fieldnames() -> list[str]:
    sub_lowers = [s.lower() for s in SUBCATEGORIES]
    fields = [
        "cik",
        "company_name",
        "sic",
        "fiscal_year",
        "fiscal_year_source",
        "accession_number",
        "filing_date",
        "report_date",
        "filing_type",
        "n_sentences",
        "n_words",
        "n_matched_sentences",
        "n_classified_sentences",
        "n_failed_classifications",
        "ai_any",
        "ai_sent_count",
        "ai_sent_per_1k",
        "log_ai_sent",
    ]
    for sub in sub_lowers:
        fields.extend([f"ai_any_{sub}", f"ai_sent_{sub}"])
    for sec in SECTIONS:
        fields.append(f"ai_sent_sec_{sec}")
    fields.extend(["ai_sent_business_mda", "ai_sent_risk"])
    for col in ("actual_use", "plan", "risk_gov", "generic"):
        fields.append(f"ai_sent_{col}")
    for col in ("actual_use", "plan", "risk_gov", "generic"):
        fields.append(f"ai_share_{col}")
    fields.extend(
        [
            "ai_actual_use_any",
            "ai_spec_mean",
            "ai_spec_high_count",
            "ai_spec_weighted_per_1k",
            "cheap_talk_ratio",
            "raw_ai_any",
            "raw_ai_sent_count",
        ]
    )
    for sub in sub_lowers:
        fields.append(f"raw_ai_sent_{sub}")
    if len(fields) != len(set(fields)):
        seen: set[str] = set()
        dups = [f for f in fields if f in seen or seen.add(f)]
        raise AssertionError(f"Duplicate panel fieldnames detected: {dups}")
    return fields


def _render_examples_markdown(
    sentences: list[MatchedSentence],
    cls_map: dict[str, Any],
    *,
    model_id: str,
    prompt_version: str,
    per_bucket: int = 3,
) -> str:
    buckets: list[tuple[str, str, list[tuple[MatchedSentence, Any]]]] = [
        ("Concrete / Verifiable Actual Use (`actual_use`, specificity = 2)", "actual_use_2", []),
        ("Functional Actual Use (`actual_use`, specificity = 1)", "actual_use_1", []),
        ("Concrete / Functional Plan (`plan_investment`, specificity >= 1)", "plan_12", []),
        ("Cheap Talk — Generic Plan (`plan_investment`, specificity = 0)", "plan_0", []),
        ("Risk & Governance (`risk_governance`)", "risk_gov", []),
        ("Cheap Talk — Generic Boilerplate (`generic_boilerplate`, specificity = 0)", "generic_0", []),
        ("Filtered False Positives (`is_ai = 0`, `not_ai`)", "not_ai", []),
    ]
    by_key = {key: items for _, key, items in buckets}
    seen_ciks: dict[str, set[str]] = {key: set() for key in by_key}
    overflow: dict[str, list[tuple[MatchedSentence, Any]]] = {key: [] for key in by_key}

    for sent in sentences:
        cls_row = cls_map.get(sent.sentence_uid)
        if cls_row is None or cls_row["status"] != ClassificationStatus.SUCCESS.value:
            continue
        is_ai = int(cls_row["is_ai"])
        ct = str(cls_row["content_type"])
        spec = int(cls_row["specificity"])
        if is_ai == 0:
            key = "not_ai"
        elif ct == "actual_use" and spec == 2:
            key = "actual_use_2"
        elif ct == "actual_use" and spec == 1:
            key = "actual_use_1"
        elif ct == "plan_investment" and spec >= 1:
            key = "plan_12"
        elif ct == "plan_investment" and spec == 0:
            key = "plan_0"
        elif ct == "risk_governance":
            key = "risk_gov"
        elif ct == "generic_boilerplate":
            key = "generic_0"
        else:
            continue
        if len(by_key[key]) < per_bucket:
            if sent.cik not in seen_ciks[key]:
                seen_ciks[key].add(sent.cik)
                by_key[key].append((sent, cls_row))
            elif len(overflow[key]) < per_bucket:
                overflow[key].append((sent, cls_row))

    for key, items in by_key.items():
        if len(items) < per_bucket and overflow[key]:
            items.extend(overflow[key][: per_bucket - len(items)])

    lines = [
        "# Example Labeled AI Disclosure Sentences",
        "",
        f"- **Model:** `{model_id}`",
        f"- **Prompt version:** `{prompt_version}`",
        "- **Cheap-talk numerator:** `generic_boilerplate` + `plan_investment` with `specificity == 0`",
        "",
    ]
    for title, key, items in buckets:
        lines.append(f"## {title}")
        lines.append("")
        if not items:
            lines.append("_No examples found in this bucket._")
            lines.append("")
            continue
        for sent, cls_row in items:
            kws = ", ".join(sent.matched_keywords)
            excerpt = sent.sentence[:450]
            lines.append(
                f"- **FY {sent.fiscal_year} | `{sent.section}` | keywords: `{kws}` | "
                f"is_ai={cls_row['is_ai']}, content=`{cls_row['content_type']}`, "
                f"specificity={cls_row['specificity']}`** (`{sent.sentence_uid}`)"
            )
            lines.append(f"  > {excerpt}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _load_crosswalk_bank_mapping(
    crosswalk_csv: Path,
) -> tuple[dict[str, list[dict[str, str]]], dict[str, Any]]:
    """Map resolved CIK -> unique BANK_ID entries (recording conflicts explicitly)."""
    by_cik_bank: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)
    bank_to_ciks: dict[str, set[str]] = defaultdict(set)
    bank_tickers: dict[str, list[str]] = defaultdict(list)

    with crosswalk_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            if (row.get("status") or "").strip() != "MATCHED":
                continue
            cik = (row.get("cik") or "").strip().zfill(10)
            bank_id = (row.get("BANK_ID") or "").strip()
            ticker = (row.get("ticker") or "").strip().upper()
            if not cik or not bank_id:
                continue
            if ticker and ticker not in bank_tickers[bank_id]:
                bank_tickers[bank_id].append(ticker)
            bank_to_ciks[bank_id].add(cik)
            # Keep first permco/permno per (cik, bank_id), aggregate tickers later.
            by_cik_bank[cik].setdefault(
                bank_id,
                {
                    "BANK_ID": bank_id,
                    "permco": (row.get("permco") or "").strip(),
                    "permno": (row.get("permno") or "").strip(),
                    "ticker": ticker,
                },
            )

    mapping: dict[str, list[dict[str, str]]] = {}
    multi_cik_banks = {bid: sorted(cs) for bid, cs in bank_to_ciks.items() if len(cs) > 1}
    shared_ciks: dict[str, list[str]] = {}
    for cik, bank_map in sorted(by_cik_bank.items()):
        entries = []
        for bank_id in sorted(bank_map):
            entry = dict(bank_map[bank_id])
            # Deterministic ticker list preserves all historical tickers for multi-ticker banks.
            entry["ticker"] = ";".join(bank_tickers[bank_id])
            entries.append(entry)
        mapping[cik] = entries
        if len(entries) > 1:
            shared_ciks[cik] = [e["BANK_ID"] for e in entries]

    audit = {
        "crosswalk_csv": str(crosswalk_csv),
        "unique_matched_ciks": len(mapping),
        "unique_matched_bank_ids": len(bank_to_ciks),
        "multi_cik_bank_ids": multi_cik_banks,
        "shared_ciks_across_bank_ids": shared_ciks,
    }
    return mapping, audit


class AggregateService:
    """Stage 3 panel builder producing CIK-year and bank-year regression datasets."""

    def __init__(self, config: AiMeasureConfig, logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger

    def run(
        self,
        *,
        ciks: set[str] | None = None,
        prompt_version: str | None = None,
        allow_incomplete: bool = False,
        sample_label: str = "custom",
    ) -> dict[str, Any]:
        p_ver = prompt_version or self.config.llm.prompt_version
        model_id = self.config.llm.model_id
        panel_dir = self.config.paths.output_root / "panel"
        panel_dir.mkdir(parents=True, exist_ok=True)

        with AiMeasureStore(self.config.measure_db_path) as store:
            store.initialize()
            filings_all = store.fetch_scanned_filings(ciks=ciks)
            if not filings_all:
                raise ValueError("No scanned filings found for the requested sample.")

            # Enforce strict 1 row per (cik, fiscal_year).
            by_cik_fy: dict[tuple[str, int], list[Any]] = defaultdict(list)
            for row in filings_all:
                by_cik_fy[(str(row["cik"]).zfill(10), int(row["fiscal_year"]))].append(row)

            filings = []
            deduped_count = 0
            for key in sorted(by_cik_fy):
                pool = by_cik_fy[key]
                if len(pool) > 1:
                    deduped_count += len(pool) - 1
                    pool.sort(
                        key=lambda r: (
                            1 if str(r["filing_type"]).upper() == "10-K" else 0,
                            str(r["filing_date"]),
                            str(r["accession_number"]),
                        )
                    )
                filings.append(pool[-1])

            selected_accessions = {str(r["accession_number"]) for r in filings}
            all_sentences = store.fetch_matched_sentences(ciks=ciks)
            sentences = [s for s in all_sentences if s.accession_number in selected_accessions]
            cls_map = store.fetch_classifications(
                model_id=model_id, prompt_version=p_ver, ciks=ciks
            )

            sent_by_acc: dict[str, list[MatchedSentence]] = defaultdict(list)
            missing_cls = 0
            failed_cls = 0
            for sent in sentences:
                sent_by_acc[sent.accession_number].append(sent)
                cls_row = cls_map.get(sent.sentence_uid)
                if cls_row is None or cls_row["status"] == ClassificationStatus.PENDING.value:
                    missing_cls += 1
                elif cls_row["status"] == ClassificationStatus.FAILED.value:
                    failed_cls += 1

            if (missing_cls > 0 or failed_cls > 0) and not allow_incomplete:
                raise IncompleteClassificationError(
                    f"Cannot aggregate with incomplete classifications: "
                    f"{missing_cls:,} pending/missing, {failed_cls:,} failed "
                    f"(model={model_id}, prompt={p_ver}). "
                    "Finish `classify` (or pass --allow-incomplete to export a draft)."
                )
            if missing_cls > 0 or failed_cls > 0:
                log_event(
                    self.logger,
                    logging.WARNING,
                    "aggregate_incomplete_allowed",
                    f"Aggregating draft with {missing_cls:,} missing and {failed_cls:,} failed classifications",
                    missing=missing_cls,
                    failed=failed_cls,
                )

            panel_rows: list[dict[str, Any]] = []
            years_seen: list[int] = []
            total_validated_ai = 0
            total_raw_ai = 0
            filings_with_ai = 0
            content_x_specificity: dict[str, dict[str, int]] = {
                col: {"0": 0, "1": 0, "2": 0} for col in CONTENT_COLUMN_MAP.values()
            }

            for f in filings:
                acc = str(f["accession_number"])
                fy = int(f["fiscal_year"])
                years_seen.append(fy)
                n_sentences = int(f["n_sentences"])
                n_words = int(f["n_words"])
                raw_sub = json.loads(f["raw_subcat_counts_json"])
                raw_count = int(f["n_raw_ai_sentences"])
                total_raw_ai += raw_count

                f_sents = sent_by_acc.get(acc, [])
                n_classified = 0
                n_failed = 0
                ai_count = 0
                sub_counts = {s: 0 for s in SUBCATEGORIES}
                sec_counts = {sec: 0 for sec in SECTIONS}
                content_counts = {col: 0 for col in CONTENT_COLUMN_MAP.values()}
                plan_spec0 = 0
                spec_sum = 0
                spec_high = 0
                spec_weighted_sum = 0.0

                for sent in f_sents:
                    cls_row = cls_map.get(sent.sentence_uid)
                    if cls_row is None:
                        continue
                    status = str(cls_row["status"])
                    if status == ClassificationStatus.FAILED.value:
                        n_failed += 1
                        continue
                    if status != ClassificationStatus.SUCCESS.value:
                        continue
                    n_classified += 1
                    if int(cls_row["is_ai"]) != 1:
                        continue

                    ai_count += 1
                    ct = str(cls_row["content_type"])
                    spec = int(cls_row["specificity"])
                    col = CONTENT_COLUMN_MAP[ct]
                    content_counts[col] += 1
                    content_x_specificity[col][str(spec)] += 1
                    if ct == "plan_investment" and spec == 0:
                        plan_spec0 += 1
                    spec_sum += spec
                    if spec == 2:
                        spec_high += 1
                    spec_weighted_sum += (1.0 + spec) / 3.0
                    sec_counts[sent.section] = sec_counts.get(sent.section, 0) + 1
                    for sub in sent.matched_subcategories:
                        sub_counts[sub] = sub_counts.get(sub, 0) + 1

                total_validated_ai += ai_count
                if ai_count > 0:
                    filings_with_ai += 1

                per_1k = (1000.0 * ai_count / n_sentences) if n_sentences > 0 else 0.0
                weighted_per_1k = (
                    (1000.0 * spec_weighted_sum / n_sentences) if n_sentences > 0 else 0.0
                )
                cheap_talk_num = content_counts["generic"] + plan_spec0

                row: dict[str, Any] = {
                    "cik": str(f["cik"]).zfill(10),
                    "company_name": f["company_name"] or "",
                    "sic": f["sic"] or "",
                    "fiscal_year": fy,
                    "fiscal_year_source": f["fiscal_year_source"],
                    "accession_number": acc,
                    "filing_date": f["filing_date"],
                    "report_date": f["report_date"] or "",
                    "filing_type": f["filing_type"],
                    "n_sentences": n_sentences,
                    "n_words": n_words,
                    "n_matched_sentences": len(f_sents),
                    "n_classified_sentences": n_classified,
                    "n_failed_classifications": n_failed,
                    "ai_any": 1 if ai_count > 0 else 0,
                    "ai_sent_count": ai_count,
                    "ai_sent_per_1k": _fmt_float(per_1k, 6),
                    "log_ai_sent": _fmt_float(math.log1p(ai_count), 6),
                }
                for sub in SUBCATEGORIES:
                    key = sub.lower()
                    c = sub_counts[sub]
                    row[f"ai_any_{key}"] = 1 if c > 0 else 0
                    row[f"ai_sent_{key}"] = c
                for sec in SECTIONS:
                    row[f"ai_sent_sec_{sec}"] = sec_counts[sec]
                row["ai_sent_business_mda"] = (
                    sec_counts["item1_business"] + sec_counts["item7_mda"]
                )
                row["ai_sent_risk"] = sec_counts["item1a_risk"]
                for col in ("actual_use", "plan", "risk_gov", "generic"):
                    row[f"ai_sent_{col}"] = content_counts[col]
                for col in ("actual_use", "plan", "risk_gov", "generic"):
                    row[f"ai_share_{col}"] = (
                        _fmt_float(content_counts[col] / ai_count, 6) if ai_count > 0 else ""
                    )
                row["ai_actual_use_any"] = 1 if content_counts["actual_use"] > 0 else 0
                row["ai_spec_mean"] = (
                    _fmt_float(spec_sum / ai_count, 6) if ai_count > 0 else ""
                )
                row["ai_spec_high_count"] = spec_high
                row["ai_spec_weighted_per_1k"] = _fmt_float(weighted_per_1k, 6)
                row["cheap_talk_ratio"] = (
                    _fmt_float(cheap_talk_num / ai_count, 6) if ai_count > 0 else ""
                )
                row["raw_ai_any"] = 1 if raw_count > 0 else 0
                row["raw_ai_sent_count"] = raw_count
                for sub in SUBCATEGORIES:
                    row[f"raw_ai_sent_{sub.lower()}"] = int(raw_sub.get(sub, 0))

                panel_rows.append(row)

            yr_min, yr_max = min(years_seen), max(years_seen)
            cik_fields = _panel_fieldnames()
            cik_panel_path = panel_dir / f"cik_ai_panel_{yr_min}_{yr_max}.csv"
            write_csv_atomic(cik_panel_path, cik_fields, panel_rows)

            # Optional bank-keyed panel join if crosswalk exists.
            bank_panel_path: Path | None = None
            bank_merge_audit: dict[str, Any] | None = None
            bank_rows_written = 0
            crosswalk_csv = self.config.paths.output_root / "crosswalk" / "bank_cik_crosswalk.csv"
            if crosswalk_csv.exists():
                bank_map, bank_merge_audit = _load_crosswalk_bank_mapping(crosswalk_csv)
                bank_rows: list[dict[str, Any]] = []
                seen_bank_fy: set[tuple[str, int]] = set()
                bank_fy_conflicts: list[dict[str, Any]] = []
                for row in panel_rows:
                    cik = row["cik"]
                    for binfo in bank_map.get(cik, []):
                        key = (binfo["BANK_ID"], int(row["fiscal_year"]))
                        if key in seen_bank_fy:
                            bank_fy_conflicts.append(
                                {
                                    "BANK_ID": binfo["BANK_ID"],
                                    "fiscal_year": int(row["fiscal_year"]),
                                    "skipped_cik": cik,
                                    "accession_number": row["accession_number"],
                                }
                            )
                            continue
                        seen_bank_fy.add(key)
                        merged = dict(binfo)
                        merged.update(row)
                        bank_rows.append(merged)
                bank_rows.sort(key=lambda r: (r["BANK_ID"], int(r["fiscal_year"])))
                bank_fields = ["BANK_ID", "permco", "permno", "ticker", *cik_fields]
                bank_panel_path = panel_dir / f"bank_ai_panel_{yr_min}_{yr_max}.csv"
                write_csv_atomic(bank_panel_path, bank_fields, bank_rows)
                bank_rows_written = len(bank_rows)
                bank_merge_audit["bank_panel_rows"] = bank_rows_written
                bank_merge_audit["bank_fy_conflicts_skipped"] = bank_fy_conflicts
                write_json_atomic(panel_dir / "bank_panel_merge_audit.json", bank_merge_audit)

            examples_md = _render_examples_markdown(
                sentences, cls_map, model_id=model_id, prompt_version=p_ver
            )
            write_text_atomic(panel_dir / "example_sentences.md", examples_md)

            keywords_sha = (
                sha256_file(self.config.paths.keywords_csv)
                if self.config.paths.keywords_csv.exists()
                else None
            )
            manifest: dict[str, Any] = {
                "created_at": utc_now(),
                "sample_label": sample_label,
                "git_revision": _git_revision(),
                "model_id": model_id,
                "prompt_version": p_ver,
                "prompt_sha256": prompt_sha256(p_ver),
                "keywords_csv_sha256": keywords_sha,
                "allow_incomplete": allow_incomplete,
                "config": self.config.snapshot(),
                "summary": {
                    "cik_panel_rows": len(panel_rows),
                    "bank_panel_rows": bank_rows_written,
                    "unique_ciks": len({r["cik"] for r in panel_rows}),
                    "fiscal_year_min": yr_min,
                    "fiscal_year_max": yr_max,
                    "deduplicated_cik_fy_rows": deduped_count,
                    "filings_with_validated_ai": filings_with_ai,
                    "total_raw_ai_sentences": total_raw_ai,
                    "total_validated_ai_sentences": total_validated_ai,
                    "content_x_specificity": content_x_specificity,
                    "missing_classifications": missing_cls,
                    "failed_classifications": failed_cls,
                },
                "outputs": {
                    "cik_panel_csv": str(cik_panel_path),
                    "bank_panel_csv": str(bank_panel_path) if bank_panel_path else None,
                    "example_sentences_md": str(panel_dir / "example_sentences.md"),
                },
            }
            write_json_atomic(panel_dir / "run_manifest.json", manifest)

            log_event(
                self.logger,
                logging.INFO,
                "aggregate_complete",
                (
                    f"Built panel: {len(panel_rows):,} cik-years "
                    f"({filings_with_ai:,} with validated AI; "
                    f"{total_validated_ai:,}/{total_raw_ai:,} matched sentences validated as AI)"
                ),
                **manifest["summary"],
            )
            return manifest
