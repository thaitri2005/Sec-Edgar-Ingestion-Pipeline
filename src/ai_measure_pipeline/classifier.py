from __future__ import annotations

import logging
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from ai_measure_pipeline.config import AiMeasureConfig
from ai_measure_pipeline.database import AiMeasureStore, utc_now
from ai_measure_pipeline.io_utils import ProcessLock, write_jsonl_atomic
from ai_measure_pipeline.llm_client import LlmClient, LlmParseError, LlmServerError
from ai_measure_pipeline.logging_config import log_event
from ai_measure_pipeline.models import (
    ClassificationRecord,
    ClassificationStatus,
    MatchedSentence,
)
from ai_measure_pipeline.prompts import (
    CLASSIFICATION_JSON_SCHEMA,
    build_messages,
    prompt_sha256,
)


class ClassificationAborted(RuntimeError):
    """Raised when repeated server errors abort a classification run cleanly."""


class ClassificationService:
    """Resumable Stage 2 worker pool backed by ai_measure.db."""

    def __init__(self, config: AiMeasureConfig, logger: logging.Logger) -> None:
        self.config = config
        self.logger = logger

    def run(
        self,
        *,
        ciks: set[str] | None = None,
        prompt_version: str | None = None,
        workers: int | None = None,
        limit: int | None = None,
        retry_failed: bool = False,
        client_override: LlmClient | None = None,
    ) -> dict[str, Any]:
        p_ver = prompt_version or self.config.llm.prompt_version
        p_hash = prompt_sha256(p_ver)
        model_id = self.config.llm.model_id
        n_workers = workers if workers is not None else self.config.llm.max_workers
        owns_client = client_override is None
        client = client_override or LlmClient(self.config.llm, CLASSIFICATION_JSON_SCHEMA)

        try:
            with ProcessLock(self.config.lock_path), AiMeasureStore(self.config.measure_db_path) as store:
                store.initialize()
                store.set_metadata(f"prompt_sha256:{p_ver}", p_hash)
                store.set_metadata("last_model_id", model_id)
                store.set_metadata("last_prompt_version", p_ver)

                pending = store.pending_sentences_for_classification(
                    model_id=model_id,
                    prompt_version=p_ver,
                    ciks=ciks,
                    retry_failed=retry_failed,
                    limit=limit,
                )
                total = len(pending)
                if total == 0:
                    log_event(
                        self.logger,
                        logging.INFO,
                        "classify_nothing_pending",
                        f"No pending sentences for model={model_id}, prompt={p_ver}",
                        model_id=model_id,
                        prompt_version=p_ver,
                    )
                    export_classified_sentences(
                        store,
                        self.config.paths.output_root / "classify" / "classified_sentences.jsonl",
                        model_id=model_id,
                        prompt_version=p_ver,
                        ciks=ciks,
                    )
                    return {
                        "model_id": model_id,
                        "prompt_version": p_ver,
                        "pending": 0,
                        "succeeded": 0,
                        "failed": 0,
                        "aborted": False,
                    }

                log_event(
                    self.logger,
                    logging.INFO,
                    "classify_started",
                    f"Classifying {total:,} sentences with model={model_id}, prompt={p_ver}, workers={n_workers}",
                    total=total,
                    model_id=model_id,
                    prompt_version=p_ver,
                    prompt_sha256=p_hash,
                    workers=n_workers,
                )

                started = time.monotonic()
                succeeded = 0
                failed = 0
                is_ai_yes = 0
                consecutive_server_errors = 0
                aborted = False
                buffer: list[ClassificationRecord] = []
                max_in_flight = max(1, n_workers * 2)
                pending_iter = iter(pending)

                def _classify_one(
                    sentence: MatchedSentence, prior_attempts: int
                ) -> tuple[ClassificationRecord, bool]:
                    messages = build_messages(
                        sentence,
                        prompt_version=p_ver,
                        max_sentence_chars=self.config.scan.max_sentence_chars,
                        max_context_chars=self.config.scan.max_context_chars,
                    )
                    try:
                        parsed = client.classify(messages)
                        return (
                            ClassificationRecord(
                                sentence_uid=sentence.sentence_uid,
                                model_id=model_id,
                                prompt_version=p_ver,
                                status=ClassificationStatus.SUCCESS.value,
                                is_ai=parsed.is_ai,
                                content_type=parsed.content_type,
                                specificity=parsed.specificity,
                                raw_response=parsed.raw_response,
                                error=None,
                                attempts=prior_attempts + 1,
                                updated_at=utc_now(),
                            ),
                            False,
                        )
                    except LlmServerError as exc:
                        return (
                            ClassificationRecord(
                                sentence_uid=sentence.sentence_uid,
                                model_id=model_id,
                                prompt_version=p_ver,
                                status=ClassificationStatus.FAILED.value,
                                is_ai=None,
                                content_type=None,
                                specificity=None,
                                raw_response=None,
                                error=str(exc)[:500],
                                attempts=prior_attempts + 1,
                                updated_at=utc_now(),
                            ),
                            True,
                        )
                    except LlmParseError as exc:
                        return (
                            ClassificationRecord(
                                sentence_uid=sentence.sentence_uid,
                                model_id=model_id,
                                prompt_version=p_ver,
                                status=ClassificationStatus.FAILED.value,
                                is_ai=None,
                                content_type=None,
                                specificity=None,
                                raw_response=None,
                                error=f"parse_error: {exc}"[:500],
                                attempts=prior_attempts + 1,
                                updated_at=utc_now(),
                            ),
                            False,
                        )

                in_flight: set[Future[tuple[ClassificationRecord, bool]]] = set()
                exhausted = False
                with ThreadPoolExecutor(max_workers=n_workers, thread_name_prefix="cls") as pool:
                    try:
                        while in_flight or not exhausted:
                            while not exhausted and len(in_flight) < max_in_flight:
                                try:
                                    sent, prior = next(pending_iter)
                                except StopIteration:
                                    exhausted = True
                                    break
                                in_flight.add(pool.submit(_classify_one, sent, prior))

                            if not in_flight:
                                break
                            done, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                            for fut in done:
                                record, is_server_err = fut.result()
                                buffer.append(record)
                                if record.status == ClassificationStatus.SUCCESS.value:
                                    succeeded += 1
                                    consecutive_server_errors = 0
                                    if record.is_ai == 1:
                                        is_ai_yes += 1
                                else:
                                    failed += 1
                                    if is_server_err:
                                        consecutive_server_errors += 1
                                    else:
                                        consecutive_server_errors = 0

                                processed = succeeded + failed
                                if len(buffer) >= self.config.llm.commit_batch_size:
                                    store.save_classification_batch(buffer)
                                    buffer.clear()

                                if (
                                    processed % self.config.logging.progress_every == 0
                                    or processed == total
                                ):
                                    elapsed = max(0.001, time.monotonic() - started)
                                    rate = processed / elapsed
                                    eta = (total - processed) / rate if rate > 0 else 0.0
                                    pct = 100.0 * processed / total
                                    ai_pct = 100.0 * is_ai_yes / max(1, succeeded)
                                    log_event(
                                        self.logger,
                                        logging.INFO,
                                        "classify_progress",
                                        (
                                            f"Classify {processed:,}/{total:,} ({pct:.1f}%) | "
                                            f"{rate:.1f} sent/s | ETA {eta:.0f}s | "
                                            f"is_ai=1: {ai_pct:.1f}% | failed={failed:,}"
                                        ),
                                        processed=processed,
                                        total=total,
                                        succeeded=succeeded,
                                        failed=failed,
                                        rate=round(rate, 2),
                                        ai_share_pct=round(ai_pct, 2),
                                    )

                                if consecutive_server_errors >= self.config.llm.max_consecutive_server_errors:
                                    aborted = True
                                    for remaining_fut in in_flight:
                                        remaining_fut.cancel()
                                    if buffer:
                                        store.save_classification_batch(buffer)
                                        buffer.clear()
                                    raise ClassificationAborted(
                                        f"Aborted after {consecutive_server_errors} consecutive server errors. "
                                        "Check LLM server health and rerun the same command with --retry-failed."
                                    )
                    except KeyboardInterrupt:
                        for remaining_fut in in_flight:
                            remaining_fut.cancel()
                        if buffer:
                            store.save_classification_batch(buffer)
                            buffer.clear()
                        raise

                if buffer:
                    store.save_classification_batch(buffer)
                    buffer.clear()

                export_classified_sentences(
                    store,
                    self.config.paths.output_root / "classify" / "classified_sentences.jsonl",
                    model_id=model_id,
                    prompt_version=p_ver,
                    ciks=ciks,
                )
                return {
                    "model_id": model_id,
                    "prompt_version": p_ver,
                    "prompt_sha256": p_hash,
                    "pending": total,
                    "succeeded": succeeded,
                    "failed": failed,
                    "is_ai_yes": is_ai_yes,
                    "aborted": aborted,
                }
        finally:
            if owns_client:
                client.close()


def export_classified_sentences(
    store: AiMeasureStore,
    output_path: Path,
    *,
    model_id: str,
    prompt_version: str,
    ciks: set[str] | None = None,
) -> int:
    """Export joined sentence metadata + Stage 2 classifications to JSONL atomically."""
    sentences = store.fetch_matched_sentences(ciks=ciks)
    cls_map = store.fetch_classifications(
        model_id=model_id, prompt_version=prompt_version, ciks=ciks
    )
    records: list[dict[str, Any]] = []
    for sent in sentences:
        cls_row = cls_map.get(sent.sentence_uid)
        records.append(
            {
                "sentence_uid": sent.sentence_uid,
                "accession_number": sent.accession_number,
                "cik": sent.cik,
                "fiscal_year": sent.fiscal_year,
                "sentence_idx": sent.sentence_idx,
                "section": sent.section,
                "prev_sentence": sent.prev_sentence,
                "sentence": sent.sentence,
                "next_sentence": sent.next_sentence,
                "matched_keywords": list(sent.matched_keywords),
                "matched_subcategories": list(sent.matched_subcategories),
                "matched_tiers": list(sent.matched_tiers),
                "model_id": model_id,
                "prompt_version": prompt_version,
                "status": str(cls_row["status"]) if cls_row else "PENDING",
                "is_ai": int(cls_row["is_ai"]) if cls_row and cls_row["is_ai"] is not None else None,
                "content_type": str(cls_row["content_type"]) if cls_row and cls_row["content_type"] is not None else None,
                "specificity": int(cls_row["specificity"]) if cls_row and cls_row["specificity"] is not None else None,
                "error": str(cls_row["error"]) if cls_row and cls_row["error"] is not None else None,
            }
        )
    write_jsonl_atomic(output_path, records)
    return len(records)
