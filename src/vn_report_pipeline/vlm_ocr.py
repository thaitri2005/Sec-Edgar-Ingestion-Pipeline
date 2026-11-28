"""Layout-aware page OCR with a vision-language model served by vLLM.

Pipeline per page: render -> PP-DocLayoutV3 region detection with reading
order -> each text/table region is cropped at full render resolution and sent
to PaddleOCR-VL with its task prompt -> degenerate (looping) outputs are retried
and, as a last resort, recognized with Tesseract -> regions are assembled in
reading order. Recognizing regions instead of whole pages keeps small Vietnamese
diacritics legible (a whole page is downscaled to the model's pixel budget) and
bounds each generation, which prevents runaway repetition.

Heavy dependencies (torch, transformers, Pillow, OpenCV) are imported lazily so
the rest of the package works without the ``ocr`` extra installed.
"""

from __future__ import annotations

import base64
import io
import logging
import random
import re
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests


LAYOUT_MODEL = "PaddlePaddle/PP-DocLayoutV3_safetensors"
ORIENTATION_MODEL = "PaddlePaddle/PP-LCNet_x1_0_doc_ori_safetensors"
PROMPT_TEXT = "OCR:"
PROMPT_TABLE = "Table Recognition:"
PROMPT_FORMULA = "Formula Recognition:"
# Body text in reading order.
TEXT_LABELS = frozenset({
    "abstract", "algorithm", "aside_text", "content", "doc_title", "figure_title",
    "footnote", "paragraph_title", "reference", "reference_content", "text",
    "vision_footnote",
})
# Running headers, footers, and page numbers: recognized but kept out of the
# body so repeated page furniture does not pollute document text.
FURNITURE_LABELS = frozenset({"header", "footer", "number", "formula_number"})
TABLE_LABELS = frozenset({"table"})
FORMULA_LABELS = frozenset({"formula"})
# Pictures, charts, and stamps carry no running text for NLP.
SKIPPED_LABELS = frozenset({"image", "chart", "seal"})
_OTSL_CELL = re.compile(r"<(fcel|ecel|lcel|ucel|xcel|ched|rhed|srow)>")
_LEADERS = re.compile(r"([.\-_=·…*~])\1{2,}")

logger = logging.getLogger("vn_report_pipeline")


class OcrServerError(RuntimeError):
    """The OCR server is unreachable or keeps failing; the document should be retried later."""


@dataclass(frozen=True, slots=True)
class Region:
    label: str
    box: tuple[int, int, int, int]
    score: float
    order: int


@dataclass(slots=True)
class RegionText:
    label: str
    box: tuple[int, int, int, int]
    text: str
    method: str  # vlm, vlm-retry, tesseract, empty


@dataclass(slots=True)
class PageOcr:
    body: str
    furniture: list[str]
    regions: list[RegionText] = field(default_factory=list)
    layout_regions: int = 0
    rotation: int = 0


# --------------------------------------------------------------------------- text helpers


def otsl_to_text(otsl: str) -> str:
    """Convert PaddleOCR-VL's OTSL table markup to tab-separated rows."""
    rows = []
    for raw_row in otsl.split("<nl>"):
        if not raw_row.strip():
            continue
        cells = []
        parts = _OTSL_CELL.split(raw_row)
        # split() yields [prefix, tag, content, tag, content, ...]
        for index in range(1, len(parts), 2):
            tag, content = parts[index], parts[index + 1] if index + 1 < len(parts) else ""
            if tag in {"lcel", "ucel", "xcel"}:
                # A merged cell's text lives in its anchor cell; keep an empty
                # placeholder so later cells stay in their columns.
                cells.append("")
                continue
            # Line breaks inside a cell arrive as a literal backslash-n.
            cells.append(" ".join(content.replace("\\n", " ").split()))
        if not cells and raw_row.strip():
            cells = [" ".join(raw_row.split())]
        if any(cells):
            rows.append("\t".join(cells))
    return "\n".join(rows)


def is_degenerate(text: str, width: int, height: int) -> bool:
    """Detect generation loops: repeated output or more text than the crop can hold."""
    compact = "".join(text.split())
    if len(compact) < 120:
        return False
    # A 200-DPI line of body text is ~40 px tall and a character ~12 px wide;
    # allow generous headroom for small print before calling it a runaway.
    capacity = max(200, int(width * height / 150))
    if len(compact) > capacity:
        return True
    # Dot leaders in tables of contents, rules, and OTSL cell tags compress
    # extremely well without being a generation loop; measure the rest.
    content = _LEADERS.sub("", _OTSL_CELL.sub("", compact.replace("<nl>", "")))
    if len(content) < 120:
        return False
    encoded = content.encode("utf-8")
    return len(zlib.compress(encoded)) / len(encoded) < 0.12


def _max_tokens(label: str, width: int, height: int) -> int:
    estimate = int(width * height / 300)
    if label in TABLE_LABELS:
        estimate *= 2  # OTSL tags cost tokens too
    return max(128, min(estimate, 8000))


# --------------------------------------------------------------------------- components


class VlmClient:
    """OpenAI-compatible chat client for a vLLM OCR server with bounded retries."""

    def __init__(self, base_url: str, model: str, timeout: float = 900, retries: int = 4) -> None:
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.models_url = base_url.rstrip("/") + "/models"
        self.model = model
        self.timeout = timeout
        self.retries = retries
        self._local = threading.local()

    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = requests.Session()
        return session

    def healthy(self) -> bool:
        try:
            return self._session().get(self.models_url, timeout=5).status_code == 200
        except requests.RequestException:
            return False

    def recognize(self, png: bytes, prompt: str, max_tokens: int,
                  repetition_penalty: float = 1.05) -> tuple[str, str]:
        """Return (text, finish_reason); finish_reason "length" means truncated."""
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}},
                {"type": "text", "text": prompt},
            ]}],
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "repetition_penalty": repetition_penalty,
        }
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                response = self._session().post(self.url, json=payload, timeout=self.timeout)
                if response.status_code == 200:
                    choice = response.json()["choices"][0]
                    return choice["message"]["content"] or "", str(choice.get("finish_reason") or "")
                if response.status_code == 400:
                    # Deterministic input rejection (e.g. image too large); do not retry.
                    raise ValueError(f"OCR server rejected region: {response.text[:300]}")
                last_error = OcrServerError(f"HTTP {response.status_code}: {response.text[:300]}")
            except requests.RequestException as error:
                last_error = error
            if attempt < self.retries:
                time.sleep(min(60, 2 ** attempt + random.random()))
        raise OcrServerError(f"OCR server failed after {self.retries + 1} attempts: {last_error}")


class LayoutDetector:
    """PP-DocLayoutV3 region detection with reading order (GPU when available)."""

    def __init__(self, model: str = LAYOUT_MODEL, threshold: float = 0.45,
                 device: str | None = None, revision: str | None = None) -> None:
        import torch
        from transformers import AutoImageProcessor, AutoModelForObjectDetection

        self.torch = torch
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.processor = AutoImageProcessor.from_pretrained(model, revision=revision)
        self.model = AutoModelForObjectDetection.from_pretrained(
            model, revision=revision
        ).to(self.device).eval()
        self.labels = self.model.config.id2label
        self.threshold = threshold
        self._lock = threading.Lock()

    def detect(self, images: list[Any]) -> list[list[Region]]:
        with self._lock, self.torch.inference_mode():
            inputs = self.processor(images=images, return_tensors="pt").to(self.device)
            outputs = self.model(**inputs)
            results = self.processor.post_process_object_detection(
                outputs, threshold=self.threshold,
                target_sizes=[image.size[::-1] for image in images],
            )
        pages = []
        for image, result in zip(images, results):
            width, height = image.size
            order = result.get("order_seq")
            regions = []
            for index in range(len(result["scores"])):
                x0, y0, x1, y1 = (int(round(float(v))) for v in result["boxes"][index])
                x0, y0 = max(0, x0), max(0, y0)
                x1, y1 = min(width, x1), min(height, y1)
                if x1 - x0 < 4 or y1 - y0 < 4:
                    continue
                regions.append(Region(
                    label=str(self.labels[int(result["labels"][index])]),
                    box=(x0, y0, x1, y1),
                    score=float(result["scores"][index]),
                    order=int(order[index]) if order is not None else index,
                ))
            pages.append(_deduplicate(sorted(regions, key=lambda region: region.order)))
        return pages


class OrientationClassifier:
    """PP-LCNet document orientation (0/90/180/270) so rotated pages read upright."""

    def __init__(self, model: str = ORIENTATION_MODEL, min_confidence: float = 0.6,
                 device: str | None = None, revision: str | None = None) -> None:
        import torch
        from transformers import AutoImageProcessor, AutoModelForImageClassification

        self.torch = torch
        self.device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        self.processor = AutoImageProcessor.from_pretrained(model, revision=revision)
        self.model = AutoModelForImageClassification.from_pretrained(
            model, revision=revision
        ).to(self.device).eval()
        self.labels = self.model.config.id2label
        self.min_confidence = min_confidence
        self._lock = threading.Lock()

    def angles(self, images: list[Any]) -> list[int]:
        with self._lock, self.torch.inference_mode():
            inputs = self.processor(images=images, return_tensors="pt").to(self.device)
            # PP-LCNet's classification head returns logits as last_hidden_state.
            probabilities = self.model(**inputs).last_hidden_state.softmax(-1)
        angles = []
        for row in probabilities:
            confidence, index = float(row.max()), int(row.argmax())
            angles.append(int(self.labels[index]) if confidence >= self.min_confidence else 0)
        return angles


def upright(image: Any, angle: int) -> Any:
    # The classifier reports how far the page is rotated; PIL rotates
    # counter-clockwise by the same angle to undo it (verified on rotated scans).
    return image.rotate(angle, expand=True) if angle else image


def _deduplicate(regions: list[Region]) -> list[Region]:
    """Drop a recognizable region mostly contained in a higher-scoring one, so
    nested detections (a paragraph inside a text block) are not read twice."""
    recognizable = TEXT_LABELS | FURNITURE_LABELS | TABLE_LABELS | FORMULA_LABELS
    kept: list[Region] = []
    for region in sorted(regions, key=lambda item: -item.score):
        if region.label in recognizable:
            area = _area(region.box)
            if any(
                other.label in recognizable and _intersection(region.box, other.box) > 0.8 * area
                for other in kept
            ):
                continue
        kept.append(region)
    return sorted(kept, key=lambda item: item.order)


def _area(box: tuple[int, int, int, int]) -> int:
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def _intersection(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> int:
    return _area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def _png(image: Any) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def tesseract_text(image: Any, tessdata: str | None, languages: str = "vie+eng") -> str:
    """Last-resort recognizer for a crop the VLM cannot read without looping."""
    import pymupdf

    with pymupdf.open(stream=_png(image), filetype="png") as picture:
        pdf = pymupdf.open("pdf", picture.convert_to_pdf())
    with pdf:
        page = pdf[0]
        textpage = page.get_textpage_ocr(language=languages, dpi=200, full=True, tessdata=tessdata)
        return page.get_text("text", textpage=textpage, sort=False)


def ink_ratio(image: Any) -> float:
    """Share of pixels clearly darker or lighter than the background; ~0 means blank.

    Measured relative to the median (background) level at modest downscaling:
    grey scans with grey text have no pixel below a fixed threshold, and heavy
    downscaling blurs thin strokes into the background.
    """
    gray = image.convert("L")
    small = gray.resize((max(1, gray.width // 3), max(1, gray.height // 3)))
    histogram = small.histogram()
    total = max(1, small.width * small.height)
    running, median = 0, 255
    for level, count in enumerate(histogram):
        running += count
        if running >= total / 2:
            median = level
            break
    # Dark text on light paper and light text on dark covers both count.
    contrast = sum(histogram[:max(0, median - 60)]) + sum(histogram[min(256, median + 61):])
    return contrast / total


# --------------------------------------------------------------------------- page engine


class PageRecognizer:
    """Recognize rendered page images with layout detection plus region OCR."""

    def __init__(self, client: VlmClient, layout: LayoutDetector, tessdata: str | None,
                 concurrency: int = 32, padding: int = 6,
                 orientation: OrientationClassifier | None = None,
                 pdf_lock: Any = None) -> None:
        self.client = client
        # MuPDF (used by the Tesseract fallback) is not thread-safe.
        self.pdf_lock = pdf_lock or threading.RLock()
        self.layout = layout
        self.orientation = orientation
        self.tessdata = tessdata
        self.padding = padding
        self.pool = ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="vlm")

    def close(self) -> None:
        self.pool.shutdown(wait=True, cancel_futures=True)

    def recognize_pages(self, images: list[Any]) -> list[PageOcr]:
        results: list[PageOcr | None] = [None] * len(images)
        images = list(images)
        inked = [index for index, image in enumerate(images) if ink_ratio(image) >= 0.002]
        rotations: dict[int, int] = {}
        if self.orientation is not None:
            for start in range(0, len(inked), 16):
                batch = inked[start:start + 16]
                for index, angle in zip(batch, self.orientation.angles([images[i] for i in batch])):
                    if angle:
                        rotations[index] = angle
                        images[index] = upright(images[index], angle)
        for index in range(len(images)):
            if index not in inked:
                results[index] = PageOcr(body="", furniture=[])  # blank: nothing to read
        layouts = {}
        for start in range(0, len(inked), 4):
            batch = inked[start:start + 4]
            for index, regions in zip(batch, self.layout.detect([images[i] for i in batch])):
                layouts[index] = regions
        pending = {}
        for index in inked:
            image = images[index]
            regions = [r for r in layouts[index] if r.label not in SKIPPED_LABELS]
            if not layouts[index]:
                # Layout found nothing on an inked page: read it whole. A page of
                # only pictures/charts stays empty rather than invite hallucination.
                regions = [Region("text", (0, 0, image.width, image.height), 0.0, 0)]
            pending[index] = [self.pool.submit(self._region, image, region) for region in regions]
        try:
            collected = {index: [future.result() for future in pending[index]] for index in inked}
        except BaseException:
            for futures in pending.values():
                for future in futures:
                    future.cancel()
            raise
        for index in inked:
            texts = collected[index]
            body = [t.text for t in texts if t.label not in FURNITURE_LABELS and t.text.strip()]
            furniture = [t.text for t in texts if t.label in FURNITURE_LABELS and t.text.strip()]
            results[index] = PageOcr(
                body="\n\n".join(body), furniture=furniture, regions=texts,
                layout_regions=len(layouts[index]), rotation=rotations.get(index, 0),
            )
        return [result for result in results if result is not None]

    def _region(self, image: Any, region: Region) -> RegionText:
        x0, y0, x1, y1 = region.box
        pad = self.padding
        crop = image.crop((max(0, x0 - pad), max(0, y0 - pad),
                           min(image.width, x1 + pad), min(image.height, y1 + pad)))
        if ink_ratio(crop) < 0.001:
            return RegionText(region.label, region.box, "", "empty")
        if region.label in TABLE_LABELS:
            prompt = PROMPT_TABLE
        elif region.label in FORMULA_LABELS:
            prompt = PROMPT_FORMULA
        else:
            prompt = PROMPT_TEXT
        png = _png(crop)
        max_tokens = _max_tokens(region.label, crop.width, crop.height)
        method = "vlm"
        try:
            text, finish = self.client.recognize(png, prompt, max_tokens)
            if finish == "length" and not is_degenerate(text, crop.width, crop.height):
                # Ran out of budget on genuinely dense content: allow more.
                text, finish = self.client.recognize(png, prompt, min(12000, max_tokens * 3))
                method = "vlm-long"
            if is_degenerate(text, crop.width, crop.height):
                method = "vlm-retry"
                text, finish = self.client.recognize(png, prompt, max_tokens,
                                                     repetition_penalty=1.3)
            if is_degenerate(text, crop.width, crop.height):
                raise ValueError("degenerate output")
            if finish == "length":
                method += "-truncated"
        except ValueError:
            method = "tesseract"
            with self.pdf_lock:
                text = tesseract_text(crop, self.tessdata)
        if prompt == PROMPT_TABLE and method != "tesseract":
            text = otsl_to_text(text)
        return RegionText(region.label, region.box, text.strip(), method)


def render_page(document: Any, page_index: int, dpi: int) -> Any:
    from PIL import Image

    pixmap = document[page_index].get_pixmap(dpi=dpi, alpha=False)
    return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples)


def load_image(path: Path) -> Any:
    from PIL import Image

    return Image.open(path).convert("RGB")
