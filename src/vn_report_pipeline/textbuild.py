"""Text build v3: one restartable command that turns every report PDF into
high-quality Vietnamese page text.

Per page, the cheapest exact source wins when it is good:

1. the PDF's own text layer, if it is valid Unicode Vietnamese/English;
2. the text layer transcoded from TCVN3/VNI legacy fonts, if that makes it valid;
3. otherwise the rendered page is read by layout-aware PaddleOCR-VL
   (``vlm_ocr.PageRecognizer``) served by vLLM in Docker.

A document is processed end to end and committed atomically (page JSONL, then
normalized TXT, then its SQLite row), so rerunning the same command resumes.
Every attempt is counted before work starts; a document that keeps failing,
even by crashing the process, stops being retried after ``max_attempts``.
"""

from __future__ import annotations

import json
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from vn_report_pipeline.config import AppConfig, VlmOcrConfig
from vn_report_pipeline.metadata import MetadataRepository
from vn_report_pipeline.models import ArtifactKind
from vn_report_pipeline.processing import _normalize_pages, _quality
from vn_report_pipeline.storage import LocalStorage
from vn_report_pipeline.vietnamese import detect_legacy_encoding, syllable_validity, transcode_legacy
from vn_report_pipeline.vlm_ocr import OcrServerError, PageOcr, VlmClient


# MuPDF and PDFium are not thread-safe; every call into either goes through this.
PDF_LOCK = threading.RLock()
logger = logging.getLogger("vn_report_pipeline")


class BuildAborted(RuntimeError):
    """The run cannot continue (OCR server unavailable); rerun to resume."""


# --------------------------------------------------------------------------- OCR server


class OcrServer:
    """Manage the vLLM container that serves the OCR model."""

    def __init__(self, config: VlmOcrConfig) -> None:
        self.config = config
        self.client = VlmClient(config.server_url, config.served_model_name, retries=0)

    def healthy(self) -> bool:
        return self.client.healthy()

    def docker_command(self) -> list[str]:
        c = self.config
        serve = (
            "pip uninstall -y -q torchcodec >/dev/null 2>&1; "  # broken audio extension in cu129 image
            f"exec vllm serve {c.model} --revision {c.model_revision} "
            f"--served-model-name {c.served_model_name} --max-model-len 24576 "
            f"--gpu-memory-utilization {c.gpu_memory_utilization} --max-num-seqs {c.max_num_seqs} "
            "--trust-request-mm-kwargs "
            "--mm-processor-kwargs '{\"max_pixels\": 4000000}' "
            "--limit-mm-per-prompt '{\"image\": 1}'"
        )
        return [
            "docker", "run", "-d", "--name", c.container_name, "--gpus", "all", "--ipc=host",
            "--restart", "unless-stopped",
            "-p", f"127.0.0.1:{c.host_port}:8000",
            "-v", "vn-ocr-hf:/root/.cache/huggingface",
            "--entrypoint", "bash", c.docker_image, "-c", serve,
        ]

    def ensure_running(self, timeout: float = 1800) -> None:
        if self.healthy():
            return
        self._ensure_docker()
        state = _docker(["inspect", "-f", "{{.State.Status}}", self.config.container_name], check=False)
        if state.returncode == 0 and state.stdout.strip() == "running":
            logger.info("OCR server container is running; waiting for it to become ready")
        else:
            if state.returncode == 0:
                _docker(["rm", "-f", self.config.container_name], check=False)
            logger.info("Starting OCR server container %s (%s)", self.config.container_name,
                        self.config.model)
            _docker(self.docker_command()[1:])
        deadline = time.monotonic() + timeout
        restarting = 0
        while time.monotonic() < deadline:
            if self.healthy():
                logger.info("OCR server is ready at %s", self.config.server_url)
                return
            state = _docker(["inspect", "-f", "{{.State.Status}}", self.config.container_name],
                            check=False)
            restarting = restarting + 1 if state.stdout.strip() == "restarting" else 0
            if state.stdout.strip() in {"exited", "dead"} or restarting >= 6:
                logs = _docker(["logs", "--tail", "30", self.config.container_name], check=False)
                raise BuildAborted(f"OCR server container exited:\n{logs.stdout}{logs.stderr}")
            time.sleep(10)
        raise BuildAborted(f"OCR server did not become ready within {timeout:.0f}s")

    def stop(self) -> None:
        _docker(["rm", "-f", self.config.container_name], check=False)

    @staticmethod
    def _ensure_docker(timeout: float = 300) -> None:
        if _docker(["info"], check=False).returncode == 0:
            return
        executable = shutil.which("docker")
        desktop = None
        if executable:
            # .../DockerDesktop/resources/bin/docker.exe -> .../DockerDesktop/Docker Desktop.exe
            candidate = Path(executable).resolve().parents[2] / "Docker Desktop.exe"
            desktop = candidate if candidate.exists() else None
        for fallback in (Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Docker/Docker/Docker Desktop.exe",):
            if desktop is None and fallback.exists():
                desktop = fallback
        if desktop is None:
            raise BuildAborted("Docker is not running and Docker Desktop was not found; start Docker")
        logger.info("Starting Docker Desktop")
        subprocess.Popen([str(desktop)], close_fds=True)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if _docker(["info"], check=False).returncode == 0:
                return
            time.sleep(5)
        raise BuildAborted("Docker Desktop did not start; start it and rerun")


def _docker(arguments: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True,
                            encoding="utf-8", errors="replace")
    if check and result.returncode != 0:
        raise BuildAborted(f"docker {arguments[0]} failed: {result.stderr.strip()[:500]}")
    return result


# --------------------------------------------------------------------------- PDF access


class PdfPages:
    """Page text and rendering via PyMuPDF, falling back to PDFium for files
    MuPDF cannot open or whose page tree it cannot read."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.engine = ""
        self._mupdf = None
        self._pdfium = None
        with PDF_LOCK:
            try:
                import pymupdf

                pymupdf.TOOLS.mupdf_display_errors(False)
                pymupdf.TOOLS.mupdf_display_warnings(False)
                document = pymupdf.open(path)
                if document.needs_pass:
                    document.close()
                    raise ValueError("PDF is password-protected")
                try:
                    pages = document.page_count
                    # A looped page tree only fails when pages are loaded.
                    for index in range(pages):
                        document.load_page(index)
                except Exception:
                    pages = 0
                if pages > 0:
                    self._mupdf, self.engine = document, "pymupdf"
                    return
                document.close()
            except ValueError:
                raise
            except Exception as error:  # fall through to PDFium
                logger.info("MuPDF cannot open %s (%s); trying PDFium", path.name, error)
            import pypdfium2

            pdfium_error = "no pages"
            document = None
            try:
                document = pypdfium2.PdfDocument(str(path))
            except Exception as error:
                pdfium_error = str(error)
            # A looped or truncated page tree makes PDFium stop early; the
            # object-level rebuild can find more pages. Keep whichever has more.
            repaired = _rebuild_page_tree(path)
            pdfium_pages = len(document) if document is not None else 0
            if repaired is not None and repaired.page_count > pdfium_pages:
                if document is not None:
                    document.close()
                logger.info("Rebuilt the page tree of %s (%s pages)", path.name,
                            repaired.page_count)
                self._mupdf, self.engine = repaired, "pymupdf-repaired"
                return
            if repaired is not None:
                repaired.close()
            if pdfium_pages > 0:
                self._pdfium, self.engine = document, "pdfium"
                return
            if document is not None:
                document.close()
            raise ValueError(f"PDF unreadable by MuPDF, PDFium, and page-tree repair "
                             f"(PDFium: {pdfium_error})")

    def __len__(self) -> int:
        with PDF_LOCK:
            return self._mupdf.page_count if self._mupdf is not None else len(self._pdfium)

    def close(self) -> None:
        with PDF_LOCK:
            if self._mupdf is not None:
                self._mupdf.close()
            if self._pdfium is not None:
                self._pdfium.close()

    def text(self, index: int) -> str:
        with PDF_LOCK:
            if self._mupdf is not None:
                return self._mupdf[index].get_text("text", sort=False)
            page = self._pdfium[index]
            try:
                textpage = page.get_textpage()
                try:
                    return textpage.get_text_range()
                finally:
                    textpage.close()
            finally:
                page.close()

    def render(self, index: int, dpi: int, max_pixels: int) -> Any:
        from PIL import Image

        with PDF_LOCK:
            if self._mupdf is not None:
                page = self._mupdf[index]
                width, height = page.rect.width, page.rect.height
            else:
                page = self._pdfium[index]
                width, height = page.get_size()
            scale = dpi / 72
            pixels = width * scale * height * scale
            if pixels > max_pixels:  # oversized posters and fold-outs
                scale *= math.sqrt(max_pixels / pixels)
            if self._mupdf is not None:
                import pymupdf

                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
                return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)
            try:
                return page.render(scale=scale).to_pil().convert("RGB")
            finally:
                page.close()


def _rebuild_page_tree(path: Path) -> Any:
    """Recover a PDF whose page tree is missing, looped, or truncated by
    pointing a fresh /Pages node at every surviving /Page object.

    Page order follows object numbers, which is the writing order of nearly
    all producers; the page JSONL records ``pdf_engine`` so these documents
    can be reviewed. Caller holds PDF_LOCK.
    """
    import pymupdf

    try:
        document = pymupdf.open(path)
    except Exception:
        return None
    try:
        pages = []
        for xref in range(1, document.xref_length()):
            try:
                if document.xref_get_key(xref, "Type") == ("name", "/Page"):
                    pages.append(xref)
            except Exception:
                continue  # a damaged object; skip it
        if not pages:
            return None
        node = document.get_new_xref()
        document.update_object(
            node,
            "<</Type/Pages/Count %d/Kids[%s]>>" % (len(pages), " ".join(f"{p} 0 R" for p in pages)),
        )
        for xref in pages:
            document.xref_set_key(xref, "Parent", f"{node} 0 R")
        document.xref_set_key(document.pdf_catalog(), "Pages", f"{node} 0 R")
        repaired = pymupdf.open("pdf", document.tobytes(garbage=0))
        if repaired.page_count == 0:
            repaired.close()
            return None
        return repaired
    except Exception:
        return None
    finally:
        document.close()


# --------------------------------------------------------------------------- page decisions


@dataclass(slots=True)
class PageRecord:
    page_number: int
    method: str
    text: str
    furniture: list[str]
    validity: float
    characters: int
    native_validity: float | None = None
    native_method: str | None = None
    rotation: int = 0
    layout_regions: int = 0
    fallback_regions: int = 0
    error: str | None = None


def _validity(text: str) -> float:
    result = syllable_validity(text)
    scored = int(result["vietnamese_valid"]) + int(result["invalid"])
    if scored >= 10:
        return float(result["ratio"])
    compact = "".join(text.split())
    digits = sum(ch.isdigit() for ch in compact)
    # Little to score: fine for short text, English, or a page of figures; a
    # long run of symbols or consonant soup from a broken font map is not.
    if len(compact) < 100 or int(result["ascii_word"]) >= 10 or digits >= 0.3 * len(compact):
        return 1.0
    return 0.0


def native_candidate(text: str, config: VlmOcrConfig) -> tuple[str, str, float, bool]:
    """Return (text, method, validity, accepted) for a page's own text layer."""
    method = "native"
    # Some producers separate every word with NO-BREAK SPACE; downstream
    # tokenizers would read whole lines as single words.
    text = text.replace(" ", " ").replace(" ", " ")
    encoding = detect_legacy_encoding(text) if text.strip() else None
    if encoding:
        text = transcode_legacy(text, encoding)
        method = f"transcoded-{encoding}"
    compact = len("".join(text.split()))
    validity = _validity(text) if compact else 0.0
    quality = _quality(text, config.native_min_characters)
    accepted = (
        compact >= config.native_min_characters
        and validity >= config.native_min_validity
        and quality["printable_ratio"] >= 0.85
        and quality["replacement_ratio"] <= 0.02
    )
    return text, method, validity, accepted


def choose(native: tuple[str, str, float], ocr: PageOcr,
           min_validity: float = 0.9) -> tuple[str, str, list[str], float]:
    """Pick OCR unless the rejected native layer is clearly better."""
    native_text, native_method, native_validity = native
    ocr_text = ocr.body
    if not ocr_text.strip():
        # OCR found no body text (e.g. a short caption page): keep a native
        # layer only if it is valid text that was rejected for being short.
        if native_text.strip() and native_validity >= min_validity:
            return native_text, f"{native_method}-fallback", [], native_validity
        return "", "blank", ocr.furniture, 1.0
    ocr_validity = _validity(ocr_text)
    native_chars = len("".join(native_text.split()))
    ocr_chars = len("".join(ocr_text.split()))
    if native_validity - ocr_validity > 0.10 and native_chars >= 0.8 * ocr_chars:
        return native_text, f"{native_method}-preferred", [], native_validity
    return ocr_text, "ocr-vlm", ocr.furniture, ocr_validity


# --------------------------------------------------------------------------- service


@dataclass(frozen=True, slots=True)
class DocumentOutcome:
    document_id: str
    pages: int
    native_pages: int
    transcoded_pages: int
    ocr_pages: int
    blank_pages: int
    fallback_regions: int
    validity: float
    pages_path: str
    text_path: str
    text_checksum: str
    engine: str


class TextBuildService:
    def __init__(self, config: AppConfig, repository: MetadataRepository, storage: LocalStorage,
                 recognizer_factory: Any = None, server: OcrServer | None = None) -> None:
        self.config = config
        self.vlm = config.vlm_ocr
        self.repository = repository
        self.storage = storage
        self.server = server or OcrServer(self.vlm)
        self._recognizer_factory = recognizer_factory or self._default_recognizer
        self._recognizer = None
        self._stop = threading.Event()

    def _default_recognizer(self) -> Any:
        from vn_report_pipeline.vlm_ocr import (
            LayoutDetector, OrientationClassifier, PageRecognizer,
        )

        tessdata = str(self.config.ocr.tessdata) if self.config.ocr.tessdata else None
        return PageRecognizer(
            VlmClient(self.vlm.server_url, self.vlm.served_model_name, retries=6),
            LayoutDetector(self.vlm.layout_model, revision=self.vlm.layout_revision),
            tessdata,
            concurrency=self.vlm.region_concurrency,
            orientation=OrientationClassifier(self.vlm.orientation_model,
                                              revision=self.vlm.orientation_revision),
            pdf_lock=PDF_LOCK,
        )

    @property
    def recognizer(self) -> Any:
        if self._recognizer is None:
            raise RuntimeError("recognizer is created in run() before work starts")
        return self._recognizer

    def close(self) -> None:
        if self._recognizer is not None and hasattr(self._recognizer, "close"):
            self._recognizer.close()

    # ------------------------------------------------------------------ run

    def run(self, run_id: int, limit: int | None = None, retry_failed: bool = False,
            document_ids: list[str] | None = None) -> tuple[int, int]:
        profile = self.vlm.profile
        with RunLock(self.storage.resolve(f"tmp/build-text-{profile}.lock")):
            return self._run_locked(run_id, profile, limit, retry_failed, document_ids)

    def _run_locked(self, run_id: int, profile: str, limit: int | None, retry_failed: bool,
                    document_ids: list[str] | None) -> tuple[int, int]:
        died = self.repository.fail_exhausted_running(run_id, profile, self.vlm.max_attempts)
        if died:
            logger.warning("%s documents were in progress when the process died on their final "
                           "attempt; marked FAILED", died)
        if retry_failed:
            reset = self.repository.reset_text_build_failures(run_id, profile)
            logger.info("Reset %s failed %s documents", reset, profile)
        items = self.repository.text_build_items(
            run_id, profile, self.vlm.max_attempts, limit, document_ids
        )
        total_pages = sum(int(item["page_count"] or 0) for item in items)
        logger.info("Text build %s: %s documents (~%s pages) to process for run %s",
                    profile, f"{len(items):,}", f"{total_pages:,}", run_id)
        if not items:
            return 0, 0
        self.server.ensure_running()
        if self._recognizer is None:
            # Load the layout/orientation models once, on this thread, before
            # any document starts; a failure here must not spend attempts.
            try:
                self._recognizer = self._recognizer_factory()
            except Exception as error:
                raise BuildAborted(f"Cannot load OCR models: {type(error).__name__}: {error}") from error
        config_json = json.dumps({"vlm_ocr": asdict(self.vlm),
                                  "normalization": asdict(self.config.normalization)},
                                 sort_keys=True)
        successful = failed = done_pages = 0
        started = time.monotonic()
        last_log = 0.0
        pending: dict[Future, dict[str, Any]] = {}
        queue: deque[dict[str, Any]] = deque(items)
        refunds: dict[str, int] = {}
        self._stop.clear()
        executor = ThreadPoolExecutor(max_workers=self.vlm.documents_in_flight,
                                      thread_name_prefix="doc")

        def submit_next() -> bool:
            if not queue:
                return False
            item = queue.popleft()
            attempt = self.repository.start_text_build(item["document_id"], profile, config_json)
            item = {**item, "attempt": attempt}
            pending[executor.submit(self._process_document, item)] = item
            return True

        def record_failure(item: dict[str, Any], error: BaseException) -> None:
            message = f"{type(error).__name__}: {error}".rstrip(": ")
            final = item["attempt"] >= self.vlm.max_attempts
            self.repository.finish_text_build(item["document_id"], profile, "FAILED", message)
            logger.error("Text build failed for %s (attempt %s/%s%s): %s", item["document_id"],
                         item["attempt"], self.vlm.max_attempts, ", final" if final else "",
                         message)

        try:
            for _ in range(self.vlm.documents_in_flight):
                if not submit_next():
                    break
            while pending:
                # A timeout keeps Ctrl+C responsive on Windows.
                finished, _ = wait(pending, timeout=1.0, return_when=FIRST_COMPLETED)
                for future in finished:
                    item = pending.pop(future)
                    document_id = item["document_id"]
                    try:
                        outcome = future.result()
                    except OcrServerError as error:
                        # Refund the attempt only when the server itself was down;
                        # a request that keeps failing on a healthy server is this
                        # document's problem and must count.
                        server_was_down = not self.server.healthy()
                        if server_was_down and refunds.get(document_id, 0) < 3:
                            refunds[document_id] = refunds.get(document_id, 0) + 1
                            self.repository.release_text_build(document_id, profile, str(error))
                            logger.warning("OCR server unavailable while processing %s; "
                                           "restarting it", document_id)
                            self.server.ensure_running(timeout=900)
                            queue.appendleft({k: v for k, v in item.items() if k != "attempt"})
                        else:
                            failed += 1
                            record_failure(item, error)
                        submit_next()
                        continue
                    except Exception as error:
                        failed += 1
                        record_failure(item, error)
                        submit_next()
                        continue
                    try:
                        self._commit(outcome, profile)
                    except Exception as error:
                        failed += 1
                        record_failure(item, error)
                        submit_next()
                        continue
                    successful += 1
                    done_pages += outcome.pages
                    now = time.monotonic()
                    if now - last_log >= 30 or not pending:
                        elapsed = max(1e-6, now - started)
                        rate = done_pages / elapsed
                        remaining = max(0, total_pages - done_pages)
                        logger.info(
                            "Text build progress: %s/%s documents (%.1f%%), failed %s, "
                            "%.2f pages/s, elapsed %s, ETA %s; last %s (%s pages, %s OCR, "
                            "validity %.3f)",
                            f"{successful + failed:,}", f"{len(items):,}",
                            100 * (successful + failed) / len(items), failed, rate,
                            _duration(elapsed), _duration(remaining / rate if rate else 0),
                            document_id, outcome.pages, outcome.ocr_pages, outcome.validity,
                        )
                        last_log = now
                    submit_next()
        except BaseException as error:
            # Release rows first so a second Ctrl+C cannot leave them RUNNING
            # with an attempt spent, then stop workers between page chunks.
            for item in pending.values():
                self.repository.release_text_build(item["document_id"], profile,
                                                   f"interrupted: {type(error).__name__}")
            self._stop.set()
            for future in pending:
                future.cancel()
            executor.shutdown(wait=False, cancel_futures=True)
            raise
        executor.shutdown(wait=True)
        return successful, failed

    # ------------------------------------------------------------------ one document

    def _process_document(self, item: dict[str, Any]) -> DocumentOutcome:
        document_id = item["document_id"]
        pdf = PdfPages(self.storage.resolve(item["pdf_path"]))
        try:
            count = len(pdf)
            records: list[PageRecord | None] = [None] * count
            natives: dict[int, tuple[str, str, float]] = {}
            needs_ocr: list[int] = []
            for index in range(count):
                try:
                    raw = pdf.text(index)
                except Exception as error:  # a corrupt page object: OCR the render instead
                    raw = ""
                    logger.info("%s page %s text layer unreadable: %s", document_id, index + 1, error)
                text, method, validity, accepted = native_candidate(raw, self.vlm)
                if accepted:
                    records[index] = PageRecord(
                        index + 1, method, text, [], validity, len("".join(text.split())),
                    )
                else:
                    natives[index] = (text, method, validity)
                    needs_ocr.append(index)
            for start in range(0, len(needs_ocr), self.vlm.pages_per_chunk):
                if self._stop.is_set():
                    raise InterruptedError("build stopped")
                chunk = needs_ocr[start:start + self.vlm.pages_per_chunk]
                images, rendered = [], []
                for index in chunk:
                    try:
                        images.append(pdf.render(index, self.vlm.dpi, self.vlm.max_page_pixels))
                        rendered.append(index)
                    except Exception as error:
                        text, method, validity = natives[index]
                        records[index] = PageRecord(
                            index + 1, f"{method}-render-failed", text, [], validity,
                            len("".join(text.split())), error=f"{type(error).__name__}: {error}",
                        )
                results = self.recognizer.recognize_pages(images) if images else []
                for index, ocr in zip(rendered, results):
                    native = natives[index]
                    text, method, furniture, validity = choose(
                        native, ocr, self.vlm.native_min_validity
                    )
                    fallback = sum(1 for region in ocr.regions if region.method == "tesseract")
                    records[index] = PageRecord(
                        index + 1, method, text, furniture, validity,
                        len("".join(text.split())), native_validity=native[2],
                        native_method=native[1], rotation=ocr.rotation,
                        layout_regions=ocr.layout_regions, fallback_regions=fallback,
                    )
            pages = [record for record in records if record is not None]
            if len(pages) != count:
                raise RuntimeError(f"{count - len(pages)} pages were not processed")
            errors = sum(1 for page in pages if page.error)
            if errors > max(2, count // 2):
                raise RuntimeError(f"{errors} of {count} pages could not be rendered")
            return self._write(item, pages, pdf.engine)
        finally:
            pdf.close()

    def _write(self, item: dict[str, Any], pages: list[PageRecord], engine: str) -> DocumentOutcome:
        profile = self.vlm.profile
        ticker, year, document_id = item["ticker"], item["report_year"], item["document_id"]
        pages_relative = self.storage.pages_path(profile, ticker, year, document_id)
        rows = []
        for page in pages:
            row = asdict(page)
            row.update(document_id=document_id, ticker=ticker, report_year=int(year),
                       profile=profile, pdf_engine=engine)
            rows.append(row)
        self.storage.write_atomic(
            pages_relative,
            ((json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
             for row in rows),
        )
        normalized = _normalize_pages([page.text for page in pages], self.config)
        text_relative = self.storage.text_path(profile, ticker, year, document_id)
        chunks = [f"<<<PAGE {number}>>>\n{text.strip()}\n\n".encode("utf-8")
                  for number, text in enumerate(normalized, 1)]
        text_stored = self.storage.write_atomic(text_relative, chunks)
        methods = [page.method for page in pages]
        return DocumentOutcome(
            document_id=document_id,
            pages=len(pages),
            native_pages=sum(m.startswith("native") and "render-failed" not in m for m in methods),
            transcoded_pages=sum(m.startswith("transcoded") for m in methods),
            ocr_pages=sum(m == "ocr-vlm" for m in methods),
            blank_pages=sum(m == "blank" for m in methods),
            fallback_regions=sum(page.fallback_regions for page in pages),
            validity=_validity("\n".join(normalized)),
            pages_path=pages_relative.as_posix(),
            text_path=text_relative.as_posix(),
            text_checksum=str(text_stored.checksum),
            engine=engine,
        )

    def _commit(self, outcome: DocumentOutcome, profile: str) -> None:
        self.repository.commit_text_build(
            outcome.document_id, profile,
            [
                (ArtifactKind.PAGES_OCR, outcome.pages_path,
                 self.storage.size(outcome.pages_path), self.storage.checksum(outcome.pages_path)),
                (ArtifactKind.TEXT, outcome.text_path,
                 self.storage.size(outcome.text_path), outcome.text_checksum),
            ],
            page_count=outcome.pages, native_pages=outcome.native_pages,
            transcoded_pages=outcome.transcoded_pages, ocr_pages=outcome.ocr_pages,
            blank_pages=outcome.blank_pages, fallback_regions=outcome.fallback_regions,
            validity=round(outcome.validity, 6), pages_path=outcome.pages_path,
            text_path=outcome.text_path, text_checksum=outcome.text_checksum,
        )


class RunLock:
    """Exclusive per-profile lock so two build-text processes never share work.
    The OS releases it when the process exits, even after a crash."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle = None

    def __enter__(self) -> RunLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+")
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            self.handle.close()
            raise BuildAborted("another build-text process is already running") from error
        return self

    def __exit__(self, *_: object) -> None:
        if self.handle is not None:
            try:
                if os.name == "nt":
                    import msvcrt

                    self.handle.seek(0)
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            self.handle.close()


def _duration(seconds: float) -> str:
    total = max(0, int(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    if days:
        return f"{days}d {hours:02d}h {minutes:02d}m"
    return f"{hours}h {minutes:02d}m {secs:02d}s" if hours else f"{minutes}m {secs:02d}s"

