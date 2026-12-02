from __future__ import annotations

import json
import logging
import multiprocessing
import os
import queue
import re
import sys
import time
import unicodedata
from collections import Counter
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from vn_report_pipeline.config import AppConfig
from vn_report_pipeline.logging_config import log_event
from vn_report_pipeline.metadata import MetadataRepository
from vn_report_pipeline.models import ArtifactKind, Stage, StageStatus
from vn_report_pipeline.storage import LocalStorage
from vn_report_pipeline.textcheck import split_glued_syllables, vietnamese_issues


class ProcessingService:
    def __init__(
        self, config: AppConfig, repository: MetadataRepository, storage: LocalStorage
    ) -> None:
        self.config = config
        self.repository = repository
        self.storage = storage
        self.logger = logging.getLogger("vn_report_pipeline")

    def extract(self, run_id: int, limit: int | None = None) -> tuple[int, int]:
        self.repository.recover_stale(run_id)
        rows = [
            r
            for r in self.repository.documents(run_id, Stage.EXTRACTION)
            if r["download_status"] == StageStatus.SUCCESS
            and r["extraction_status"] == StageStatus.PENDING
        ]
        return self._run_documents(
            run_id, Stage.EXTRACTION, rows[:limit] if limit else rows, self._extract_one
        )

    def ocr(self, run_id: int, limit: int | None = None) -> tuple[int, int]:
        self.repository.recover_stale(run_id)
        if not self.config.ocr.enabled:
            raise ValueError("OCR is disabled in configuration")
        rows = [
            r
            for r in self.repository.documents(run_id, Stage.OCR)
            if r["ocr_status"] == StageStatus.PENDING
        ]
        return self._run_documents(
            run_id, Stage.OCR, rows[:limit] if limit else rows, self._ocr_one
        )

    def normalize(self, run_id: int, limit: int | None = None) -> tuple[int, int]:
        self.repository.recover_stale(run_id)
        rows = [
            r
            for r in self.repository.documents(run_id, Stage.NORMALIZATION)
            if r["extraction_status"] in {StageStatus.SUCCESS, StageStatus.NEEDS_OCR}
            and r["ocr_status"] in {StageStatus.SUCCESS, StageStatus.NOT_REQUIRED}
            and r["normalization_status"] != StageStatus.SUCCESS
        ]
        return self._run_documents(
            run_id,
            Stage.NORMALIZATION,
            rows[:limit] if limit else rows,
            self._normalize_one,
        )

    def _run_documents(
        self, run_id: int, stage: Stage, rows, operation
    ) -> tuple[int, int]:
        total = len(rows)
        label = "OCR" if stage == Stage.OCR else stage.value.capitalize()
        success = failed = 0
        started = time.monotonic()
        last_progress = started
        self.logger.info(
            "%s started: %s pending documents for run %s", label, total, run_id
        )
        if not total:
            return 0, 0
        for index, row in enumerate(rows, 1):
            document_started = time.monotonic()
            execution = self.repository.record_stage_start(
                run_id,
                row["document_id"],
                stage,
                self._profile(stage),
                self.config.snapshot(),
            )
            try:
                result = operation(row)
                status = result.pop("status", StageStatus.SUCCESS)
                self.repository.record_stage_result(
                    execution, row["document_id"], stage, status, **result
                )
                success += 1
            except Exception as error:
                message = f"{type(error).__name__}: {error}".rstrip(": ")
                self.repository.record_stage_result(
                    execution, row["document_id"], stage, StageStatus.FAILED, message
                )
                failed += 1
                log_event(
                    self.logger,
                    logging.ERROR,
                    f"{label} failed for {row['document_id']}: {message}",
                    run_id=run_id,
                    stage=stage.value,
                    document_id=row["document_id"],
                    ticker=row["ticker"],
                    report_year=row["report_year"],
                    error=message,
                    duration_seconds=round(time.monotonic() - document_started, 3),
                )
            now = time.monotonic()
            if (
                index == 1
                or index == total
                or index % self.config.logging.progress_every == 0
                or now - last_progress >= 30
            ):
                elapsed = max(now - started, 0.001)
                rate = index / elapsed
                eta = (total - index) / rate if rate else 0
                message = (
                    "%s progress: %s/%s (%.1f%%), successful %s, failed %s, "
                    "%.2f documents/s, elapsed %s, ETA %s; last %s %s (%s)"
                    % (
                        label,
                        f"{index:,}",
                        f"{total:,}",
                        index / total * 100,
                        f"{success:,}",
                        f"{failed:,}",
                        rate,
                        _duration(elapsed),
                        _duration(eta),
                        row["ticker"],
                        row["report_year"],
                        row["document_id"],
                    )
                )
                log_event(
                    self.logger,
                    logging.INFO,
                    message,
                    run_id=run_id,
                    stage=stage.value,
                    processed=index,
                    total=total,
                    successful=success,
                    failed=failed,
                    percent=round(index / total * 100, 3),
                    elapsed_seconds=round(elapsed, 3),
                    rate_documents_per_second=round(rate, 4),
                    eta_seconds=round(eta, 3),
                    document_id=row["document_id"],
                    ticker=row["ticker"],
                    report_year=row["report_year"],
                )
                last_progress = now
        return success, failed

    def _extract_one(self, row: dict[str, Any]) -> dict[str, Any]:
        pymupdf = _pymupdf()
        pdf = self.repository.artifact(row["document_id"], ArtifactKind.PDF)
        if pdf is None:
            raise ValueError("Verified PDF artifact is missing")
        pages: list[dict[str, Any]] = []
        with pymupdf.open(self.storage.resolve(pdf["local_path"])) as document:
            if document.page_count < 1:
                raise ValueError("PDF has no pages")
            last_page_progress = time.monotonic()
            for index, page in enumerate(document):
                text = _page_text(page)
                quality = _quality(
                    text, self.config.extraction.minimum_characters_per_page
                )
                pages.append(
                    _page_dict(row, index + 1, text, "native", page.rect, quality)
                )
                now = time.monotonic()
                if now - last_page_progress >= 30:
                    self.logger.info(
                        "Extraction document %s: page %s/%s",
                        row["document_id"],
                        index + 1,
                        document.page_count,
                    )
                    last_page_progress = now
        relative = self.storage.pages_path(
            self.config.extraction.native_profile,
            row["ticker"],
            row["report_year"],
            row["document_id"],
        )
        stored = self.storage.write_atomic(relative, _jsonl_chunks(pages))
        self.repository.save_artifact(
            row["document_id"],
            ArtifactKind.PAGES_NATIVE,
            self.config.extraction.native_profile,
            relative.as_posix(),
            stored.file_size,
            stored.checksum,
        )
        self.repository.save_pages(
            row["document_id"], self.config.extraction.native_profile, pages
        )
        low = sum(bool(page["needs_ocr"]) for page in pages)
        status = StageStatus.NEEDS_OCR if low else StageStatus.SUCCESS
        return {"status": status, "page_count": len(pages), "low_quality_pages": low}

    def _ocr_one(self, row: dict[str, Any]) -> dict[str, Any]:
        pdf = self.repository.artifact(row["document_id"], ArtifactKind.PDF)
        native = self.repository.artifact(
            row["document_id"],
            ArtifactKind.PAGES_NATIVE,
            self.config.extraction.native_profile,
        )
        if pdf is None or native is None:
            raise ValueError("PDF or native page artifact is missing")
        pages = _read_jsonl(self.storage.resolve(native["local_path"]))
        ocr_total = sum(bool(page["needs_ocr"]) for page in pages)
        self.logger.info(
            "OCR document %s (%s %s): %s pages require OCR",
            row["document_id"],
            row["ticker"],
            row["report_year"],
            ocr_total,
        )
        relative = self.storage.pages_path(
            self.config.ocr.profile,
            row["ticker"],
            row["report_year"],
            row["document_id"],
        )
        job = {
            "document": {
                "document_id": row["document_id"],
                "ticker": row["ticker"],
                "report_year": int(row["report_year"]),
            },
            "pdf_path": str(self.storage.resolve(pdf["local_path"])),
            "native_path": str(self.storage.resolve(native["local_path"])),
            "storage_root": str(self.storage.root),
            "output_relative": relative.as_posix(),
            "languages": "+".join(self.config.ocr.languages),
            "dpi": self.config.ocr.dpi,
            "tessdata": str(self.config.ocr.tessdata)
            if self.config.ocr.tessdata
            else None,
            "minimum_characters": self.config.extraction.minimum_characters_per_page,
        }
        result = _run_isolated_ocr(
            job,
            lambda processed, total: self.logger.info(
                "OCR document %s: %s/%s OCR pages completed",
                row["document_id"],
                processed,
                total,
            ),
        )
        selected = _read_jsonl(self.storage.resolve(relative))
        self.repository.save_artifact(
            row["document_id"],
            ArtifactKind.PAGES_OCR,
            self.config.ocr.profile,
            relative.as_posix(),
            int(result["file_size"]),
            str(result["checksum"]),
        )
        self.repository.save_pages(
            row["document_id"], self.config.ocr.profile, selected
        )
        unresolved = int(result["unresolved"])
        if unresolved:
            self.logger.warning(
                "OCR completed for %s with %s unresolved blank or sparse pages",
                row["document_id"],
                unresolved,
            )
        return {"low_quality_pages": unresolved}

    def _normalize_one(self, row: dict[str, Any]) -> dict[str, Any]:
        artifact = self.repository.artifact(
            row["document_id"], ArtifactKind.PAGES_OCR, self.config.ocr.profile
        ) or self.repository.artifact(
            row["document_id"],
            ArtifactKind.PAGES_NATIVE,
            self.config.extraction.native_profile,
        )
        if artifact is None:
            raise ValueError("No page JSONL artifact is available")
        pages = _read_jsonl(self.storage.resolve(artifact["local_path"]))
        texts = [str(page["text"]) for page in pages]
        normalized = _normalize_pages(texts, self.config)
        chunks = []
        for number, text in enumerate(normalized, 1):
            chunks.append(f"<<<PAGE {number}>>>\n{text.strip()}\n\n".encode("utf-8"))
        relative = self.storage.text_path(
            self.config.normalization.profile,
            row["ticker"],
            row["report_year"],
            row["document_id"],
        )
        stored = self.storage.write_atomic(relative, chunks)
        self.repository.save_artifact(
            row["document_id"],
            ArtifactKind.TEXT,
            self.config.normalization.profile,
            relative.as_posix(),
            stored.file_size,
            stored.checksum,
        )
        return {}

    def _profile(self, stage: Stage) -> str:
        return {
            Stage.DOWNLOAD: "",
            Stage.EXTRACTION: self.config.extraction.native_profile,
            Stage.OCR: self.config.ocr.profile,
            Stage.NORMALIZATION: self.config.normalization.profile,
        }[stage]


def _run_isolated_ocr(
    job: dict[str, Any],
    on_progress: Callable[[int, int], None],
    worker_target: Callable[[dict[str, Any], Any], None] | None = None,
) -> dict[str, Any]:
    context = multiprocessing.get_context("spawn")
    messages = context.Queue()
    process = context.Process(
        target=worker_target or _ocr_worker,
        args=(job, messages),
        name=f"ocr-{job.get('document', {}).get('document_id', 'unknown')}",
    )
    result: dict[str, Any] | None = None
    worker_error: str | None = None

    def receive(message: dict[str, Any]) -> None:
        nonlocal result, worker_error
        kind = message.get("kind")
        if kind == "progress":
            on_progress(int(message["processed"]), int(message["total"]))
        elif kind == "result":
            result = message
        elif kind == "error":
            worker_error = str(message["error"])

    process.start()
    try:
        while process.is_alive():
            try:
                receive(messages.get(timeout=1))
            except queue.Empty:
                continue
        process.join()
        while True:
            try:
                receive(messages.get_nowait())
            except queue.Empty:
                break
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        messages.close()
        messages.join_thread()

    if process.exitcode != 0:
        unsigned = (process.exitcode or 0) & 0xFFFFFFFF
        raise RuntimeError(
            f"isolated OCR worker crashed with exit code {process.exitcode} "
            f"(0x{unsigned:08X})"
        )
    if worker_error:
        raise RuntimeError(worker_error)
    if result is None:
        raise RuntimeError("isolated OCR worker exited without a result")
    return result


def _ocr_worker(job: dict[str, Any], messages: Any) -> None:
    try:
        pymupdf = _pymupdf()
        row = dict(job["document"])
        pages = _read_jsonl(Path(job["native_path"]))
        by_page = {int(page["page_number"]): page for page in pages}
        ocr_total = sum(bool(page["needs_ocr"]) for page in pages)
        with pymupdf.open(Path(job["pdf_path"])) as document:
            if document.page_count != len(pages):
                raise ValueError("PDF and native JSONL page counts differ")
            ocr_processed = 0
            last_page_progress = time.monotonic()
            for index, page in enumerate(document):
                current = by_page[index + 1]
                if not current["needs_ocr"]:
                    continue
                with _silence_native_stderr():
                    textpage = page.get_textpage_ocr(
                        language=str(job["languages"]),
                        dpi=int(job["dpi"]),
                        full=True,
                        tessdata=job.get("tessdata"),
                    )
                text = _page_text(page, textpage)
                quality = _quality(text, int(job["minimum_characters"]))
                replacement = _page_dict(
                    row, index + 1, text, "ocr", page.rect, quality
                )
                if replacement["quality_score"] >= current["quality_score"]:
                    by_page[index + 1] = replacement
                ocr_processed += 1
                now = time.monotonic()
                if now - last_page_progress >= 30 or ocr_processed == ocr_total:
                    messages.put(
                        {
                            "kind": "progress",
                            "processed": ocr_processed,
                            "total": ocr_total,
                        }
                    )
                    last_page_progress = now
        selected = [by_page[number] for number in sorted(by_page)]
        storage = LocalStorage(Path(job["storage_root"]))
        stored = storage.write_atomic(
            PurePosixPath(job["output_relative"]), _jsonl_chunks(selected)
        )
        messages.put(
            {
                "kind": "result",
                "file_size": stored.file_size,
                "checksum": stored.checksum,
                "unresolved": sum(bool(page["needs_ocr"]) for page in selected),
            }
        )
    except Exception as error:
        messages.put(
            {
                "kind": "error",
                "error": f"{type(error).__name__}: {error}",
            }
        )


def _pymupdf():
    try:
        import pymupdf
    except ImportError as error:
        raise RuntimeError(
            "PyMuPDF is required; reinstall the project environment"
        ) from error
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)
    return pymupdf


def _duration(seconds: float) -> str:
    total = max(0, int(seconds + 0.5))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes:d}m {secs:02d}s"
    return f"{secs:d}s"


@contextmanager
def _silence_native_stderr():
    try:
        stderr_fd = sys.stderr.fileno()
        saved_fd = os.dup(stderr_fd)
        null_fd = os.open(os.devnull, os.O_WRONLY)
    except (AttributeError, OSError):
        yield
        return
    try:
        os.dup2(null_fd, stderr_fd)
        yield
    finally:
        os.dup2(saved_fd, stderr_fd)
        os.close(saved_fd)
        os.close(null_fd)


def _strip_edge_lines(text: str, repeated: set[str]) -> str:
    """Drop a repeated header/footer only where it is the page's first or last
    nonblank line, leaving identical sentences in the body untouched."""
    lines = text.splitlines()
    content = [index for index, line in enumerate(lines) if line.strip()]
    drop = {
        index
        for index in (content[:1] + content[-1:])
        if lines[index].strip() in repeated
    }
    return "\n".join(line for index, line in enumerate(lines) if index not in drop)


def _page_text(page: Any, textpage: Any = None) -> str:
    # sort=True merges every text run at the same height into one line, padded
    # with spaces: on OCR pages and multi-column layouts that interleaves
    # columns into word salad. Content-stream order keeps reading order.
    return page.get_text("text", textpage=textpage, sort=False)


def _quality(text: str, minimum: int) -> dict[str, Any]:
    stripped = "".join(character for character in text if not character.isspace())
    count = len(stripped)
    printable = sum(character.isprintable() for character in stripped) / max(1, count)
    replacement = sum(
        character == "\ufffd" or unicodedata.category(character) == "Cc"
        for character in stripped
    ) / max(1, count)
    length_score = min(1.0, count / max(1, minimum))
    score = max(0.0, min(1.0, length_score * printable * (1 - replacement)))
    issues = vietnamese_issues(text)
    if issues:
        # A legacy-font or diacritic-stripped text layer is unusable even when
        # it has enough characters; OCR of the rendered page recovers Unicode.
        score = min(score, 0.5)
    needs_ocr = (
        count < minimum or printable < 0.85 or replacement > 0.02 or bool(issues)
    )
    return {
        "character_count": count,
        "printable_ratio": printable,
        "replacement_ratio": replacement,
        "quality_score": score,
        "needs_ocr": needs_ocr,
    }


def _page_dict(row, number, text, method, rect, quality) -> dict[str, Any]:
    return {
        "document_id": row["document_id"],
        "ticker": row["ticker"],
        "report_year": int(row["report_year"]),
        "page_number": number,
        "text": text,
        "method": method,
        "character_count": quality["character_count"],
        "printable_ratio": quality["printable_ratio"],
        "replacement_ratio": quality["replacement_ratio"],
        "quality_score": quality["quality_score"],
        "needs_ocr": quality["needs_ocr"],
        "width": float(rect.width),
        "height": float(rect.height),
        "error": None,
    }


def _jsonl_chunks(pages):
    for page in pages:
        yield (
            json.dumps(page, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    pages = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            try:
                page = json.loads(line)
            except json.JSONDecodeError as error:
                raise ValueError(f"Invalid JSONL at line {line_number}") from error
            if int(page.get("page_number", 0)) != line_number:
                raise ValueError("JSONL pages are not unique and sequential")
            pages.append(page)
    if not pages:
        raise ValueError("Page JSONL is empty")
    return pages


_PRIVATE_USE = re.compile("[\ue000-\uf8ff]")


def _normalize_pages(texts: list[str], config: AppConfig) -> list[str]:
    normalized = []
    for text in texts:
        text = unicodedata.normalize(config.normalization.unicode_form, text)
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        # Wingdings/Symbol bullets arrive as Private Use Area code points.
        text = _PRIVATE_USE.sub("\u2022", text)
        text = "".join(
            ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc"
        )
        # Collapse horizontal padding left by PDF layout.
        # Tabs are table-cell separators and stay, empty cells included.
        text = re.sub(r"[  ]{2,}", " ", text)
        if config.normalization.repair_line_wrap_hyphenation:
            # Only English words hyphenate at line ends; Vietnamese syllables
            # do not, and digits ("2014-\n2019") are ranges, not breaks.
            text = re.sub(r"(?<=[A-Za-z])-\n(?=[a-z])", "", text)
        if config.normalization.split_glued_syllables:
            text = split_glued_syllables(text)
        normalized.append(text)
    if config.normalization.remove_repeated_headers_footers and len(normalized) >= 3:
        edge_lines = []
        for text in normalized:
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            edge_lines.append((lines[0] if lines else "", lines[-1] if lines else ""))
        threshold = max(3, int(len(normalized) * 0.6 + 0.999))
        repeated = {
            line
            for line, count in Counter(
                value for pair in edge_lines for value in set(pair) if value
            ).items()
            if count >= threshold
        }
        if repeated:
            normalized = [_strip_edge_lines(text, repeated) for text in normalized]
    return normalized
