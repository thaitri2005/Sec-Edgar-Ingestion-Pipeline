from __future__ import annotations

import html
import logging
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any

from sec_edgar_pipeline.config import AppConfig
from sec_edgar_pipeline.metadata import MetadataRepository
from sec_edgar_pipeline.models import Status
from sec_edgar_pipeline.storage import LocalStorageBackend


# clean-v2 differs from clean-v1 in three ways: HTML source line wrapping is
# treated as ordinary whitespace (v1 kept it, splitting sentences across
# lines), each document is decoded on its own (cp1252 when not UTF-8), and a 10-K's
# Exhibit 13 parts (PDF copies skipped) follow <<<EXHIBIT EX-13...>>> markers
# because some registrants incorporate MD&A and business discussion from it.
PROFILE = "clean-v2"
_TEXT_RE = re.compile(r"<TEXT>(.*?)</TEXT>", re.IGNORECASE | re.DOTALL)
_DOCUMENT_BYTES_RE = re.compile(rb"<DOCUMENT>(.*?)</DOCUMENT>", re.IGNORECASE | re.DOTALL)
_TYPE_BYTES_RE = re.compile(rb"<TYPE>\s*([^\r\n<]+)", re.IGNORECASE)
_TEXT_BYTES_RE = re.compile(rb"<TEXT>(.*?)</TEXT>", re.IGNORECASE | re.DOTALL)
_FILENAME_RE = re.compile(rb"<FILENAME>\s*([^\r\n<]+)", re.IGNORECASE)
# Legacy plain-text filings use SGML-style <PAGE>, <TABLE>, <S> and <C> tags, so
# the presence of a tag does not by itself mean the document is HTML.
_HTML_RE = re.compile(
    r"<(?:html|body|div|p|font|br|span|td|tr|b|i|a)(?:\s[^>]*)?/?>", re.IGNORECASE
)
_WHITESPACE_RE = re.compile(r"\s+")
_ANNUAL_REPORT_EXHIBIT = "EX-13"


@dataclass(frozen=True, slots=True)
class ProcessingResult:
    accession_number: str
    status: Status
    local_path: str | None = None
    file_size: int | None = None
    checksum: str | None = None
    error: str | None = None


class _TextExtractor(HTMLParser):
    _BLOCKS = {
        "address", "article", "aside", "blockquote", "br", "caption", "div",
        "dl", "dt", "dd", "figcaption", "footer", "h1", "h2", "h3", "h4",
        "h5", "h6", "header", "hr", "li", "main", "p", "pre", "section",
        "table", "tr", "ul", "ol",
    }
    # Do not suppress the whole <head>: many legacy EDGAR filings place the
    # visible report there or open a second <head> around body content.
    _SKIP = {"title", "script", "style", "svg", "ix:header"}
    _VOID = {
        "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
        "meta", "param", "source", "track", "wbr",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip_depth = 0
        self.pre_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if self.skip_depth:
            # A substantial number of legacy SEC filings open <head> but never
            # close it before <body>. Body is an unambiguous recovery boundary.
            if tag == "body":
                self.skip_depth = 0
                self.parts.append("\n")
                return
            if tag not in self._VOID:
                self.skip_depth += 1
            return
        attributes = {key.lower(): value or "" for key, value in attrs}
        style = attributes.get("style", "").replace(" ", "").lower()
        if tag in self._SKIP or "display:none" in style or "visibility:hidden" in style:
            # A hidden void element (<img style="display:none">) has no end tag;
            # skipping from it would swallow the following visible text.
            if tag not in self._VOID:
                self.skip_depth = 1
            return
        if tag == "pre":
            self.pre_depth += 1
        if tag in {"td", "th"}:
            self.parts.append("\t")
        elif tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if self.skip_depth:
            self.skip_depth -= 1
            return
        tag = tag.lower()
        if tag == "pre" and self.pre_depth:
            self.pre_depth -= 1
        if tag in self._BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        # A newline in HTML source is ordinary whitespace; only block elements
        # and <br> end a line. <pre> keeps its layout.
        self.parts.append(data if self.pre_depth else _WHITESPACE_RE.sub(" ", data))


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        # Older filings are often Windows-1252 (curly quotes, dashes, NBSP).
        return data.decode("cp1252", errors="replace")


def _is_binary_copy(document: bytes) -> bool:
    """A PDF or uuencoded copy of a document, not its text."""
    filename = _FILENAME_RE.search(document)
    if filename and filename.group(1).strip().lower().endswith(b".pdf"):
        return True
    text = _TEXT_BYTES_RE.search(document)
    head = (text.group(1) if text else document)[:200].lstrip().lower()
    return head.startswith((b"<pdf>", b"begin 6", b"%pdf"))


def extract_primary_text(submission: bytes, filing_type: str) -> str:
    matches: list[tuple[str, str]] = []
    # Each document is decoded on its own: a cp1252 exhibit must not force a
    # UTF-8 primary document through cp1252 (which would produce mojibake).
    for document in _DOCUMENT_BYTES_RE.findall(submission):
        type_match = _TYPE_BYTES_RE.search(document)
        if not type_match or _is_binary_copy(document):
            continue
        document_type = type_match.group(1).decode("latin-1").strip().upper()
        text_match = _TEXT_BYTES_RE.search(document)
        body = _decode(text_match.group(1) if text_match else document)
        matches.append((document_type, body))
    requested = filing_type.strip().upper()
    body = next((value for kind, value in matches if kind == requested), None)
    if body is None:
        body = next(
            (value for kind, value in matches if kind.startswith(requested + ".")),
            None,
        )
    if body is None and requested.endswith("/A"):
        body = next((value for kind, value in matches if kind == requested[:-2]), None)
    if body is None and not requested.endswith("/A"):
        body = next(
            (
                value
                for kind, value in matches
                if kind == requested + "/A" or kind.startswith(requested + "/A.")
            ),
            None,
        )
    if body is None:
        available = ", ".join(kind for kind, _ in matches[:10]) or "none"
        raise ValueError(f"Primary {requested} document not found; available types: {available}")

    text = _normalize(_document_text(body))
    if requested.startswith("10-K"):
        # Banks often split the annual report into EX-13.1, EX-13.2, ...;
        # append every text part in filing order.
        for kind, exhibit in matches:
            if kind == _ANNUAL_REPORT_EXHIBIT or kind.startswith(_ANNUAL_REPORT_EXHIBIT + "."):
                try:
                    text += f"\n\n<<<EXHIBIT {kind}>>>\n\n" + _normalize(_document_text(exhibit))
                except ValueError:
                    continue
    return text


def _document_text(body: str) -> str:
    if _HTML_RE.search(body):
        parser = _TextExtractor()
        parser.feed(body)
        parser.close()
        return "".join(parser.parts)
    # Plain text keeps its line layout; drop SGML tags such as <PAGE> and <S>.
    return html.unescape(re.sub(r"<[^>]+>", " ", body))


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch) != "Cc")
    lines = []
    for line in text.splitlines():
        line = re.sub(r"[ \t\u00a0]+", " ", line).strip()
        lines.append(line)
    text = "\n".join(lines)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(re.sub(r"\s+", "", text)) < 20:
        raise ValueError("Primary document produced too little clean text")
    return text


class TextProcessingService:
    def __init__(
        self,
        config: AppConfig,
        repository: MetadataRepository,
        storage: LocalStorageBackend,
        logger: logging.Logger,
    ) -> None:
        self.config = config
        self.repository = repository
        self.storage = storage
        self.logger = logger

    def run(
        self,
        run_id: int,
        workers: int | None = None,
        limit: int | None = None,
        retry_failed: bool = False,
    ) -> tuple[int, int]:
        if retry_failed:
            reset = self.repository.reset_failed_text_processing(run_id, PROFILE)
            self.logger.info("Reset %s failed clean-text artifacts", f"{reset:,}")
        self.logger.info("Preparing SEC clean-text work list for run %s", run_id)
        if limit is not None:
            target = len(
                self.repository.text_processing_items(run_id, PROFILE, limit)
            )
        else:
            counts = self.repository.text_processing_counts(run_id, PROFILE)
            target = counts["pending"]
        self.logger.info(
            "SEC clean-text processing started: %s pending filings for run %s",
            f"{target:,}",
            run_id,
        )
        if target == 0:
            return 0, 0

        started = time.monotonic()
        last_progress = started
        successful = failed = processed = 0
        last_ordinal = -1
        worker_count = workers or self.config.download.max_workers
        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            while processed < target:
                batch_limit = min(1000, target - processed)
                # The ordinal cursor keeps each batch from rescanning finished rows.
                items = self.repository.text_processing_items(
                    run_id, PROFILE, batch_limit, last_ordinal
                )
                if not items:
                    break
                last_ordinal = int(items[-1]["ordinal"])
                self.repository.mark_text_processing_running(
                    [item["accession_number"] for item in items], PROFILE
                )
                for item, result in zip(items, executor.map(self._process_one, items)):
                    self.repository.save_text_processing_result(
                        result.accession_number,
                        PROFILE,
                        result.status,
                        result.local_path,
                        result.file_size,
                        result.checksum,
                        result.error,
                    )
                    processed += 1
                    if result.status == Status.SUCCESS:
                        successful += 1
                    else:
                        failed += 1
                        self.logger.error(
                            "SEC clean-text failed for %s: %s",
                            result.accession_number,
                            result.error,
                        )
                    now = time.monotonic()
                    if (
                        processed == 1
                        or processed == target
                        or processed % self.config.logging.progress_every == 0
                        or now - last_progress >= 30
                    ):
                        elapsed = now - started
                        rate = processed / elapsed if elapsed else 0.0
                        eta = (target - processed) / rate if rate else 0.0
                        self.logger.info(
                            "SEC clean-text progress: %s/%s (%.1f%%), successful %s, "
                            "failed %s, %.2f filings/s, elapsed %s, ETA %s; last %s",
                            f"{processed:,}", f"{target:,}", 100 * processed / target,
                            f"{successful:,}", f"{failed:,}", rate,
                            _duration(elapsed), _duration(eta), item["accession_number"],
                        )
                        last_progress = now
        return successful, failed

    def _process_one(self, item: dict[str, Any]) -> ProcessingResult:
        accession = str(item["accession_number"])
        try:
            source = PurePosixPath(str(item["source_path"]))
            with self.storage.open_binary(source) as handle:
                clean = extract_primary_text(handle.read(), str(item["filing_type"]))
            year = int(str(item["filing_date"])[:4])
            relative = self.storage.processed_text_path(
                PROFILE,
                str(item["base_form"]),
                str(item["cik"]),
                year,
                accession,
            )
            header = (
                f"<<<ACCESSION {accession}>>>\n"
                f"<<<FORM {item['filing_type']}>>>\n"
                f"<<<FILING_DATE {item['filing_date']}>>>\n"
                f"<<<REPORT_DATE {item['report_date'] or ''}>>>\n\n"
            )
            stored = self.storage.write_atomic(
                relative,
                ((header + clean + "\n").encode("utf-8"),),
                "sha256",
            )
            return ProcessingResult(
                accession,
                Status.SUCCESS,
                relative.as_posix(),
                stored.file_size,
                stored.checksum,
            )
        except Exception as error:
            return ProcessingResult(
                accession, Status.FAILED, error=f"{type(error).__name__}: {error}"
            )


def _duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}h {minutes:02d}m {secs:02d}s" if hours else f"{minutes}m {secs:02d}s"
