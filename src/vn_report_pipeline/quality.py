from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Any

from vn_report_pipeline.config import AppConfig
from vn_report_pipeline.metadata import MetadataRepository
from vn_report_pipeline.models import ArtifactKind
from vn_report_pipeline.storage import LocalStorage
from vn_report_pipeline.textcheck import vietnamese_issues


PROFILE = "quality-v2"
WARN_BAD_PAGE_RATIO = 0.05
_PAGE_MARKER = re.compile(r"(?m)^<<<PAGE (\d+)>>>\s*$")
_MOJIBAKE = re.compile(
    r"(?:Ã[\u0080-\u00bf]|Â[\u0080-\u00bf]|â[\u0080-\u00bf]{1,2}|ï¿½|ÐÏ)"
)


@dataclass(frozen=True, slots=True)
class QualitySummary:
    audited: int
    passed: int
    warned: int
    excluded: int
    report_path: str
    summary_path: str


def inspect_normalized_text(
    text: str,
    expected_pages: int | None,
    unresolved_pages: int = 0,
    check_line_length: bool = True,
) -> dict[str, Any]:
    matches = list(_PAGE_MARKER.finditer(text))
    pages = [
        text[match.end() : matches[index + 1].start() if index + 1 < len(matches) else len(text)].strip()
        for index, match in enumerate(matches)
    ]
    flags: Counter[str] = Counter()
    bad_pages = 0
    severe_pages = 0
    for page in pages:
        compact = "".join(ch for ch in page if not ch.isspace())
        length = len(compact)
        alpha = sum(ch.isalpha() for ch in compact) / max(1, length)
        symbols = sum(unicodedata.category(ch)[0] in {"P", "S"} for ch in compact) / max(1, length)
        tokens = re.findall(r"\S+", page)
        single = sum(len(token.strip(".,:;()[]{}")) <= 1 for token in tokens) / max(1, len(tokens))
        # Measure content, not layout padding: v1 text kept runs of thousands of
        # spaces, which made line length flag nearly every OCR document.
        longest_line = max(
            (len(" ".join(line.split())) for line in page.splitlines()), default=0
        )
        page_bad = False
        page_severe = False
        if length < 20:
            flags["sparse_page"] += 1
        if length >= 100 and alpha < 0.35:
            flags["low_alphabetic_ratio"] += 1
            page_bad = True
        if length >= 100 and symbols > 0.30:
            flags["symbol_heavy_page"] += 1
            page_bad = True
        if len(tokens) >= 20 and single > 0.40:
            flags["fragmented_tokens"] += 1
            page_bad = True
        # v1 text kept layout padding, where a 500+ character line meant
        # scrambled columns. text-v3 writes one paragraph per line by design.
        if check_line_length and longest_line > 500:
            flags["extreme_line_length"] += 1
            page_bad = True
            if longest_line > 2000:
                page_severe = True
        if _MOJIBAKE.search(page) or page.count("ÿ") >= 5:
            flags["encoding_or_binary_garbage"] += 1
            page_bad = True
            page_severe = True
        for issue in vietnamese_issues(page):
            # TCVN3/VNI fonts or a diacritic-stripped layer that OCR did not
            # replace; the words cannot be matched against Unicode Vietnamese.
            flags[issue] += 1
            page_bad = True
            page_severe = True
        if page_bad:
            bad_pages += 1
        if page_severe:
            severe_pages += 1

    if not matches:
        flags["missing_page_markers"] += 1
    if expected_pages is not None and len(matches) != expected_pages:
        flags["page_count_mismatch"] += 1
    if expected_pages is not None and expected_pages > 500:
        flags["extreme_document_length"] += 1
    bad_ratio = bad_pages / max(1, len(pages))
    severe_ratio = severe_pages / max(1, len(pages))
    severe = (
        bool(flags["missing_page_markers"] or flags["page_count_mismatch"])
        or bool(expected_pages and expected_pages > 1000)
        or (severe_pages >= 3 and severe_ratio >= 0.50)
        or flags["encoding_or_binary_garbage"] >= 3
    )
    # A single blank or noisy page should not mark a 100-page report; sparse
    # pages (covers, dividers) and unresolved pages are reported as flags.
    unresolved_ratio = unresolved_pages / max(1, len(pages))
    warned = (
        bad_ratio >= WARN_BAD_PAGE_RATIO
        or unresolved_ratio >= WARN_BAD_PAGE_RATIO
        or severe_pages > 0
        or bool(flags["page_count_mismatch"] or flags["extreme_document_length"])
    )
    status = "EXCLUDE" if severe else "WARN" if warned else "PASS"
    return {
        "status": status,
        "page_markers": len(matches),
        "bad_pages": bad_pages,
        "bad_page_ratio": round(bad_ratio, 6),
        "severe_pages": severe_pages,
        "severe_page_ratio": round(severe_ratio, 6),
        "unresolved_pages": unresolved_pages,
        "characters": len(text),
        "flags": dict(sorted(flags.items())),
    }


def audit_run(
    config: AppConfig,
    repository: MetadataRepository,
    storage: LocalStorage,
    run_id: int,
    limit: int | None = None,
    text_profile: str | None = None,
) -> QualitySummary:
    """Classify each document's normalized text. ``text_profile`` audits the
    v3 text build (e.g. ``text-v3``) instead of the configured normalization."""
    logger = logging.getLogger("vn_report_pipeline")
    profile = text_profile or config.normalization.profile
    report_profile = f"quality-{text_profile}" if text_profile else PROFILE
    artifacts = {
        row["document_id"]: row
        for row in repository.artifacts_for_run(run_id)
        if row["kind"] == ArtifactKind.TEXT and row["profile"] == profile
    }
    if text_profile:
        # A requeued document that then failed still has its old TXT on disk;
        # only documents whose current build succeeded are audited as text.
        built = {row["document_id"] for row in repository.text_build_successes(run_id, profile)}
        artifacts = {key: value for key, value in artifacts.items() if key in built}
    # For a v3 text build every downloaded document is audited: one without
    # text (failed permanently) is reported as EXCLUDE, not silently omitted.
    documents = [
        row
        for row in repository.documents(run_id)
        if (row["download_status"] == "SUCCESS" if text_profile
            else row["normalization_status"] == "SUCCESS")
    ]
    if limit is not None:
        documents = documents[:limit]
    logger.info(
        "Quality audit started: %s normalized documents for run %s",
        f"{len(documents):,}",
        run_id,
    )
    started = time.monotonic()
    last_progress = started
    counts = Counter()
    results: list[dict[str, Any]] = []
    for index, document in enumerate(documents, 1):
        document_id = str(document["document_id"])
        artifact = artifacts.get(document_id)
        if artifact is None:
            result = {
                "status": "EXCLUDE",
                "page_markers": 0,
                "bad_pages": 0,
                "bad_page_ratio": 0.0,
                "severe_pages": 0,
                "severe_page_ratio": 0.0,
                "unresolved_pages": int(document["low_quality_pages"] or 0),
                "characters": 0,
                "flags": {"missing_text_artifact": 1},
            }
            local_path = None
        else:
            local_path = str(artifact["local_path"])
            text = storage.resolve(local_path).read_text(encoding="utf-8")
            result = inspect_normalized_text(
                text,
                int(document["page_count"]) if document["page_count"] is not None else None,
                0 if text_profile else int(document["low_quality_pages"] or 0),
                check_line_length=not text_profile,
            )
            if text_profile:
                _apply_validity(result, text)
        record = {
            "document_id": document_id,
            "ticker": document["ticker"],
            "report_year": int(document["report_year"]),
            "ocr_status": document["ocr_status"],
            "text_path": local_path,
            **result,
        }
        results.append(record)
        counts[result["status"]] += 1
        now = time.monotonic()
        if (
            index == 1
            or index == len(documents)
            or index % config.logging.progress_every == 0
            or now - last_progress >= 30
        ):
            elapsed = now - started
            rate = index / elapsed if elapsed else 0.0
            eta = (len(documents) - index) / rate if rate else 0.0
            logger.info(
                "Quality audit progress: %s/%s (%.1f%%), PASS %s, WARN %s, "
                "EXCLUDE %s, %.2f documents/s, elapsed %s, ETA %s; last %s",
                f"{index:,}", f"{len(documents):,}",
                100 * index / len(documents) if documents else 100.0,
                f"{counts['PASS']:,}", f"{counts['WARN']:,}",
                f"{counts['EXCLUDE']:,}", rate, _duration(elapsed), _duration(eta),
                document_id,
            )
            last_progress = now

    report_path = storage.quality_report_path(report_profile, run_id)
    summary_path = storage.quality_summary_path(report_profile, run_id)
    storage.write_atomic(
        report_path,
        (
            (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            for record in results
        ),
    )
    summary_payload = {
        "run_id": run_id,
        "profile": report_profile,
        "normalization_profile": profile,
        "audited": len(results),
        "PASS": counts["PASS"],
        "WARN": counts["WARN"],
        "EXCLUDE": counts["EXCLUDE"],
    }
    storage.write_bytes(
        summary_path,
        (json.dumps(summary_payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )
    logger.info(
        "Quality audit completed: PASS %s, WARN %s, EXCLUDE %s; report %s",
        f"{counts['PASS']:,}", f"{counts['WARN']:,}", f"{counts['EXCLUDE']:,}",
        report_path.as_posix(),
    )
    return QualitySummary(
        len(results), counts["PASS"], counts["WARN"], counts["EXCLUDE"],
        report_path.as_posix(), summary_path.as_posix(),
    )


def _apply_validity(result: dict[str, Any], text: str) -> None:
    """Grade a v3 document by Vietnamese syllable validity: the share of scored
    words that are well-formed syllables. Clean reports score above 0.97."""
    from vn_report_pipeline.vietnamese import syllable_validity

    scores = syllable_validity(_PAGE_MARKER.sub(" ", text))
    scored = int(scores["vietnamese_valid"]) + int(scores["invalid"])
    validity = float(scores["ratio"]) if scored >= 50 else 1.0
    result["validity"] = round(validity, 6)
    if validity < 0.80:
        result["flags"]["low_syllable_validity"] = 1
        result["status"] = "EXCLUDE"
    elif validity < 0.93:
        result["flags"]["reduced_syllable_validity"] = 1
        if result["status"] == "PASS":
            result["status"] = "WARN"


def _duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}h {minutes:02d}m {secs:02d}s" if hours else f"{minutes}m {secs:02d}s"
