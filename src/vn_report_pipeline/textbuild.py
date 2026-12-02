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
import re
import logging
import math
import os
import shutil
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from vn_report_pipeline.config import AppConfig, VlmOcrConfig
from vn_report_pipeline.metadata import MetadataRepository
from vn_report_pipeline.models import ArtifactKind
from vn_report_pipeline.processing import _normalize_pages, _quality
from vn_report_pipeline.storage import LocalStorage
from vn_report_pipeline.textcheck import vietnamese_issues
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

    def __init__(self, path: Path, prefer_pdfium: bool = False) -> None:
        self.path = path
        self.engine = ""
        self._mupdf = None
        self._pdfium = None
        with PDF_LOCK:
            if prefer_pdfium:
                # MuPDF crashed natively on this document before (heap
                # corruption kills the process); PDFium is independent code.
                import pypdfium2

                try:
                    document = pypdfium2.PdfDocument(str(path))
                    if len(document) > 0:
                        self._pdfium, self.engine = document, "pdfium"
                        return
                    document.close()
                except Exception:
                    pass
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

    def image_coverage(self, index: int) -> float:
        """Share of the page area covered by raster images (MuPDF only)."""
        with PDF_LOCK:
            if self._mupdf is None:
                return self._pdfium_image_coverage(index)
            try:
                import pymupdf

                page = self._mupdf[index]
                area = page.rect.width * page.rect.height
                covered = sum(
                    (pymupdf.Rect(info["bbox"]) & page.rect).get_area()
                    for info in page.get_image_info()
                )
                return min(1.0, covered / area) if area else 0.0
            except Exception:
                return 0.0

    def _pdfium_image_coverage(self, index: int) -> float:
        try:
            import pypdfium2.raw as pdfium_c

            page = self._pdfium[index]
            try:
                width, height = page.get_size()
                covered = 0.0
                for item in page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]):
                    left, bottom, right, top = item.get_pos()
                    covered += max(0.0, min(right, width) - max(left, 0)) * max(
                        0.0, min(top, height) - max(bottom, 0)
                    )
                return min(1.0, covered / (width * height)) if width and height else 0.0
            finally:
                page.close()
        except Exception:
            return 0.0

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
    verified: bool = False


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
        # Toneless syllables ("Cong ty co phan") are well-formed, so validity
        # alone accepts an old OCR layer with its diacritics stripped.
        and not vietnamese_issues(text)
    )
    return text, method, validity, accepted


def _is_native_method(method: str) -> bool:
    """A page kept from the PDF's text layer by the acceptance rules."""
    return method == "native" or (
        method.startswith("transcoded")
        and not method.endswith(("-fallback", "-preferred", "-render-failed"))
    )


_PAGE_NUMBER_LINE = re.compile(
    r"^\s*(?:trang|page)?\s*[-–—|]?\s*\d{1,4}\s*(?:/\s*\d{1,4})?\s*[-–—|]?\s*$",
    re.IGNORECASE,
)
_LIST_START = re.compile(r"^(?:[-–•*+▪●○◦]|\d{1,3}[.)]|[a-zđ][.)]|[ivx]{1,4}[.)])\s", re.IGNORECASE)
_TERMINAL = ("." , ":", ";", "!", "?", "…", "\"", "”", ")")


def unwrap_native(text: str) -> str:
    """Give native text the same shape as OCR text: drop bare page-number
    lines at the page edges and join hard-wrapped lines of a paragraph.

    A line is joined to the previous one only when both are prose (no tab
    cells), the previous one does not end a sentence, and the next one starts
    with a lowercase letter and is not a list item.
    """
    lines = text.split("\n")
    content = [index for index, line in enumerate(lines) if line.strip()]
    for index in content[:1] + content[-1:]:
        if _PAGE_NUMBER_LINE.match(lines[index]):
            lines[index] = ""
    lengths = sorted(len(line.strip()) for line in lines if line.strip())
    # A line close to the page's full measure ended at the margin, not at the
    # end of its paragraph; that is how wraps before capitals are recognised.
    full = lengths[int(len(lengths) * 0.9)] if len(lengths) >= 5 else 10**6
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        previous = out[-1].strip() if out else ""
        if (
            previous and stripped
            and "\t" not in out[-1] and "\t" not in line
            and not previous.endswith(_TERMINAL)
            and not _LIST_START.match(stripped)
            and (
                stripped[0].islower()
                or (len(previous) >= 0.75 * full and not stripped.isupper())
            )
        ):
            out[-1] = out[-1].rstrip() + " " + stripped
        else:
            out.append(line)
    return "\n".join(out)


def normalize_document(pages: list[dict[str, Any]], config: Any) -> list[str]:
    texts = [
        unwrap_native(page["text"]) if _is_native_method(str(page.get("method", ""))) else page["text"]
        for page in pages
    ]
    return _normalize_pages(texts, config)


VERIFY_MAX_CHARACTERS = 800
VERIFY_MIN_IMAGE_COVERAGE = 0.5


def needs_verification(text: str, image_coverage: float) -> bool:
    return (len("".join(text.split())) < VERIFY_MAX_CHARACTERS
            and image_coverage >= VERIFY_MIN_IMAGE_COVERAGE)


def choose_verified(native: tuple[str, str, float], ocr: PageOcr,
                    min_validity: float = 0.9) -> tuple[str, str, list[str], float]:
    """For a valid native layer over a large image, take OCR only when it reads
    clearly more text (the picture holds content); otherwise keep exact text."""
    native_text, native_method, native_validity = native
    native_chars = len("".join(native_text.split()))
    ocr_chars = len("".join(ocr.body.split()))
    ocr_validity = _validity(ocr.body) if ocr.body.strip() else 0.0
    if ocr_chars >= 1.3 * native_chars + 100 and ocr_validity >= min_validity:
        return ocr.body, "ocr-vlm", ocr.furniture, ocr_validity
    return native_text, native_method, [], native_validity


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
            reset = self.repository.reset_text_build_failures(run_id, profile, document_ids)
            logger.info("Reset %s failed %s documents", reset, profile)
        items = self.repository.text_build_items(
            run_id, profile, self.vlm.max_attempts, limit, document_ids
        )
        # Documents left RUNNING were in flight when the process died. One of
        # them may crash native code; run them first and one at a time so only
        # the culprit spends its attempts.
        suspects = {item["document_id"] for item in items if item["text_status"] == "RUNNING"}
        if suspects:
            logger.warning("Re-running %s documents that were in progress when the previous "
                           "process died, one at a time: %s", len(suspects),
                           ", ".join(sorted(suspects)))
            items = ([item for item in items if item["document_id"] in suspects]
                     + [item for item in items if item["document_id"] not in suspects])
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
        consecutive_server_errors = 0
        self._stop.clear()
        executor = ThreadPoolExecutor(max_workers=self.vlm.documents_in_flight,
                                      thread_name_prefix="doc")

        def submit_next() -> bool:
            if not queue:
                return False
            if any(running["document_id"] in suspects for running in pending.values()):
                return False
            if queue[0]["document_id"] in suspects and pending:
                return False
            item = queue.popleft()
            attempt = self.repository.start_text_build(item["document_id"], profile, config_json)
            item = {**item, "attempt": attempt}
            pending[executor.submit(self._process_document, item)] = item
            return True

        def fill() -> None:
            while len(pending) < self.vlm.documents_in_flight and submit_next():
                pass

        def record_failure(item: dict[str, Any], error: BaseException) -> None:
            message = f"{type(error).__name__}: {error}".rstrip(": ")
            final = item["attempt"] >= self.vlm.max_attempts
            self.repository.finish_text_build(item["document_id"], profile, "FAILED", message)
            logger.error("Text build failed for %s (attempt %s/%s%s): %s", item["document_id"],
                         item["attempt"], self.vlm.max_attempts, ", final" if final else "",
                         message)

        try:
            fill()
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
                        if not server_was_down:
                            consecutive_server_errors += 1
                            if consecutive_server_errors >= 5:
                                # Healthy /models but failing generation: stop
                                # before every queued document burns attempts.
                                self.repository.release_text_build(document_id, profile, str(error))
                                raise BuildAborted(
                                    "OCR server answers health checks but keeps failing "
                                    f"requests ({error}); restart it and rerun"
                                )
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
                        fill()
                        continue
                    except Exception as error:
                        failed += 1
                        record_failure(item, error)
                        fill()
                        continue
                    try:
                        self._commit(outcome, profile)
                    except Exception as error:
                        failed += 1
                        record_failure(item, error)
                        fill()
                        continue
                    successful += 1
                    consecutive_server_errors = 0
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
                    fill()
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

    def recheck(self, run_id: int, document_ids: list[str] | None = None) -> int:
        """Re-test pages kept from a document's own text layer against the
        current acceptance rules; return documents with a failing page to
        PENDING so the next build replaces those pages. Requeues are written in
        batches, so a crash part-way keeps what was found."""
        profile = self.vlm.profile
        with RunLock(self.storage.resolve(f"tmp/build-text-{profile}.lock")):
            return self._recheck(run_id, profile, document_ids)

    def _recheck(self, run_id: int, profile: str, document_ids: list[str] | None) -> int:
        stale: list[str] = []
        queued = 0
        built = self.repository.text_build_successes(run_id, profile)
        if document_ids:
            wanted = set(document_ids)
            built = [row for row in built if row["document_id"] in wanted]
        last_log = time.monotonic()
        for position, row in enumerate(built, 1):
            if time.monotonic() - last_log >= 30:
                logger.info("Recheck progress: %s/%s documents, %s queued so far",
                            f"{position:,}", f"{len(built):,}", f"{len(stale):,}")
                last_log = time.monotonic()
            path = self.storage.resolve(row["pages_path"])
            short: list[int] = []
            failing = False
            engine = None
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    page = json.loads(line)
                    if not _is_native_method(page["method"]):
                        continue
                    if not native_candidate(page["text"], self.vlm)[3]:
                        failing = True
                        break
                    if not page.get("verified") and page["characters"] < VERIFY_MAX_CHARACTERS:
                        short.append(page["page_number"] - 1)
                    engine = page.get("pdf_engine")
            if not failing and short and row.get("pdf_path"):
                try:
                    # Documents that needed PDFium before must not reopen in MuPDF.
                    pdf = PdfPages(self.storage.resolve(row["pdf_path"]),
                                   prefer_pdfium=engine == "pdfium")
                except Exception:
                    pdf = None
                if pdf is not None:
                    try:
                        failing = any(
                            pdf.image_coverage(index) >= VERIFY_MIN_IMAGE_COVERAGE
                            for index in short if index < len(pdf)
                        )
                    finally:
                        pdf.close()
            if failing:
                stale.append(row["document_id"])
                if len(stale) >= 200:
                    queued += self.repository.requeue_text_build(run_id, profile, stale)
                    stale = []
        if stale:
            queued += self.repository.requeue_text_build(run_id, profile, stale)
        logger.info("Recheck: %s built documents have pages that no longer pass; queued",
                    queued)
        return queued

    # ------------------------------------------------------------------ one document

    def _process_document(self, item: dict[str, Any]) -> DocumentOutcome:
        document_id = item["document_id"]
        # A document that was in flight when the process died, or whose last
        # error was that death, is read through PDFium instead of MuPDF.
        suspect = (
            item.get("text_status") == "RUNNING"
            or str(item.get("last_error") or "").startswith("process died")
            or self._previous_engine(item) == "pdfium"
        )
        pdf = PdfPages(self.storage.resolve(item["pdf_path"]), prefer_pdfium=suspect)
        try:
            count = len(pdf)
            records: list[PageRecord | None] = [None] * count
            natives: dict[int, tuple[str, str, float]] = {}
            verify: set[int] = set()
            needs_ocr: list[int] = []
            previous = self._previous_ocr_pages(item, count)
            for index in range(count):
                try:
                    raw = pdf.text(index)
                except Exception as error:  # a corrupt page object: OCR the render instead
                    raw = ""
                    logger.info("%s page %s text layer unreadable: %s", document_id, index + 1, error)
                text, method, validity, accepted = native_candidate(raw, self.vlm)
                if accepted and needs_verification(text, pdf.image_coverage(index)):
                    # A short text layer over a large picture: often a signature
                    # stamp on a scanned letter or a heading over a table image.
                    natives[index] = (text, method, validity)
                    verify.add(index)
                    needs_ocr.append(index)
                elif accepted:
                    records[index] = PageRecord(
                        index + 1, method, text, [], validity, len("".join(text.split())),
                    )
                else:
                    natives[index] = (text, method, validity)
                    needs_ocr.append(index)
            # A rebuilt document keeps the OCR results of pages that went through
            # OCR last time and would again; only newly routed pages hit the GPU.
            # A verified native record is reusable only while the page still
            # passes the native rules (it is in ``verify``), never when the
            # stricter rules now send the page to OCR.
            reused = [
                index for index in needs_ocr
                if index in previous
                and (index in verify or not _is_native_method(previous[index].method))
            ]
            for index in reused:
                records[index] = previous[index]
            needs_ocr = [index for index in needs_ocr if index not in set(reused)]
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
                    if index in verify:
                        text, method, furniture, validity = choose_verified(
                            native, ocr, self.vlm.native_min_validity
                        )
                    else:
                        text, method, furniture, validity = choose(
                            native, ocr, self.vlm.native_min_validity
                        )
                    fallback = sum(1 for region in ocr.regions if region.method == "tesseract")
                    records[index] = PageRecord(
                        index + 1, method, text, furniture, validity,
                        len("".join(text.split())), native_validity=native[2],
                        native_method=native[1], rotation=ocr.rotation,
                        layout_regions=ocr.layout_regions, fallback_regions=fallback,
                        verified=index in verify,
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

    def _previous_engine(self, item: dict[str, Any]) -> str | None:
        """PDF engine of this document's previous build; PDFium there means
        MuPDF had to be avoided, so a rebuild keeps avoiding it."""
        relative = item.get("previous_pages_path")
        if not relative:
            return None
        try:
            with self.storage.resolve(relative).open(encoding="utf-8") as handle:
                return json.loads(handle.readline()).get("pdf_engine")
        except (OSError, ValueError):
            return None

    def renormalize(self, run_id: int) -> int:
        """Rewrite every built document's TXT from its page JSONL with the
        current normalization; no PDF or OCR work."""
        profile = self.vlm.profile
        with RunLock(self.storage.resolve(f"tmp/build-text-{profile}.lock")):
            return self._renormalize(run_id, profile)

    def _renormalize(self, run_id: int, profile: str) -> int:
        built = self.repository.text_build_successes(run_id, profile)
        for position, row in enumerate(built, 1):
            path = self.storage.resolve(row["pages_path"])
            with path.open(encoding="utf-8") as handle:
                pages = [json.loads(line) for line in handle]
            normalized = normalize_document(pages, self.config)
            first = pages[0]
            relative = self.storage.text_path(profile, first["ticker"], first["report_year"],
                                              row["document_id"])
            stored = self.storage.write_atomic(
                relative,
                [f"<<<PAGE {number}>>>\n{text.strip()}\n\n".encode("utf-8")
                 for number, text in enumerate(normalized, 1)],
            )
            self.repository.update_text_artifact(
                row["document_id"], profile, relative.as_posix(),
                stored.file_size, str(stored.checksum),
            )
            if position % 1000 == 0:
                logger.info("Renormalize progress: %s/%s", f"{position:,}", f"{len(built):,}")
        return len(built)

    def _previous_ocr_pages(self, item: dict[str, Any], count: int) -> dict[int, PageRecord]:
        """OCR-derived page records from this profile's previous build of the
        document, keyed by page index; empty when unusable."""
        relative = item.get("previous_pages_path")
        if not relative:
            return {}
        path = self.storage.resolve(relative)
        if not path.exists():
            return {}
        names = {field.name for field in fields(PageRecord)}
        records: dict[int, PageRecord] = {}
        try:
            with path.open(encoding="utf-8") as handle:
                rows = [json.loads(line) for line in handle]
        except (OSError, ValueError):
            return {}
        if len(rows) != count:
            return {}  # a different page count (e.g. another PDF engine): start over
        for row in rows:
            method = str(row.get("method", ""))
            if row.get("error"):
                continue  # a render failure may be transient: try again
            if _is_native_method(method) and not row.get("verified"):
                continue  # kept text layer, re-evaluated under current rules
            records[int(row["page_number"]) - 1] = PageRecord(
                **{key: value for key, value in row.items() if key in names}
            )
        return records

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
        normalized = normalize_document([asdict(page) for page in pages], self.config)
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

