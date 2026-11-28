"""Run OCR engines over the evaluation set and score them.

Outputs are cached in results/<engine>/<page id>.txt, so a rerun only processes
missing pages. Engines other than tesseract need the OCR server
(`vn-reports ocr-server start`) and `pip install rapidfuzz` for scoring:

    .venv\\Scripts\\python.exe benchmarks\\vn_ocr\\run_bench.py --engine layout-vlm-c16
    .venv\\Scripts\\python.exe benchmarks\\vn_ocr\\run_bench.py --score
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
HERE = Path(__file__).resolve().parent
EVAL = HERE / "eval_set"
RESULTS = HERE / "results"


# --------------------------------------------------------------------------- engines


class Tesseract:
    """Baseline: the v1/v2 pipeline engine (MuPDF's built-in Tesseract)."""

    def __init__(self, **_: object) -> None:
        import pymupdf

        self.pymupdf = pymupdf
        pymupdf.TOOLS.mupdf_display_errors(False)

    def __call__(self, image: Path) -> str:
        with self.pymupdf.open(image) as document:
            pdf = self.pymupdf.open("pdf", document.convert_to_pdf())
            page = pdf[0]
            textpage = page.get_textpage_ocr(
                language="vie+eng", dpi=200, full=True,
                tessdata=str(ROOT / "VN_DATA" / "tools" / "tessdata"),
            )
            return page.get_text("text", textpage=textpage, sort=False)


class VllmOCR:
    """A model served by vLLM's OpenAI-compatible API (concurrent requests)."""

    concurrency = 24

    def __init__(self, prompt: str, max_tokens: int = 6000, port: int = 8765,
                 detail: dict | None = None, **_: object) -> None:
        import requests

        self.session = requests.Session()
        self.url = f"http://127.0.0.1:{port}/v1/chat/completions"
        self.prompt = prompt
        self.max_tokens = max_tokens
        self.detail = detail or {}

    def __call__(self, image: Path) -> str:
        import base64

        data = base64.b64encode(image.read_bytes()).decode("ascii")
        payload = {
            "model": "ocr",
            "messages": [{"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}},
                {"type": "text", "text": self.prompt},
            ]}],
            "max_tokens": self.max_tokens,
            "temperature": 0.0,
            "repetition_penalty": 1.05,
            **self.detail,
        }
        response = self.session.post(self.url, json=payload, timeout=600)
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"] or ""


class LayoutVlm:
    """Production engine: layout regions + PaddleOCR-VL (src/vn_report_pipeline/vlm_ocr.py)."""

    concurrency = 4  # pages in flight; regions fan out inside PageRecognizer

    def __init__(self, port: int = 8765, **_: object) -> None:
        from vn_report_pipeline.vlm_ocr import (
            LayoutDetector, OrientationClassifier, PageRecognizer, VlmClient,
        )

        self.recognizer = PageRecognizer(
            VlmClient(f"http://127.0.0.1:{port}/v1", "ocr"), LayoutDetector(),
            str(ROOT / "VN_DATA" / "tools" / "tessdata"),
            orientation=OrientationClassifier(), concurrency=getattr(self, "regions", 32),
        )

    def __call__(self, image: Path) -> str:
        from vn_report_pipeline.vlm_ocr import load_image

        page = self.recognizer.recognize_pages([load_image(image)])[0]
        # The gold reference is the whole text layer, page furniture included.
        return "\n\n".join(page.furniture[:1] + [page.body] + page.furniture[1:])


class LayoutVlm16(LayoutVlm):
    concurrency = 16
    regions = 96


ENGINES = {
    "layout-vlm": (LayoutVlm, {}),
    "layout-vlm-c16": (LayoutVlm16, {}),
    "layout-senocr-vi": (LayoutVlm, {}),  # same pipeline; server swapped to SenOCR-Vi
    "tesseract": (Tesseract, {}),
    "vllm-paddleocr-vl": (VllmOCR, {"prompt": "OCR:"}),
    "vllm-paddleocr-vl-fullres": (VllmOCR, {
        "prompt": "OCR:", "detail": {"mm_processor_kwargs": {"max_pixels": 4_000_000}},
    }),
}


# --------------------------------------------------------------------------- scoring


def _clean(text: str) -> str:
    text = unicodedata.normalize("NFC", text)
    # Markdown/HTML structure is not text content.
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[#*|`_>]+", " ", text)
    return " ".join(text.split())


def _tokens(text: str) -> Counter[str]:
    return Counter(re.findall(r"[^\W_]+", _clean(text).lower()))


def _edit_distance(a: str, b: str) -> int:
    from rapidfuzz.distance import Levenshtein

    return Levenshtein.distance(a, b)


def score_gold(prediction: str, reference: str) -> dict[str, float]:
    ref, hyp = _clean(reference), _clean(prediction)
    cer = _edit_distance(hyp, ref) / max(1, len(ref))
    ref_tokens, hyp_tokens = _tokens(reference), _tokens(prediction)
    overlap = sum((ref_tokens & hyp_tokens).values())
    precision = overlap / max(1, sum(hyp_tokens.values()))
    recall = overlap / max(1, sum(ref_tokens.values()))
    f1 = 2 * precision * recall / max(1e-9, precision + recall)
    return {"cer": cer, "token_f1": f1, "token_recall": recall, "token_precision": precision}


def score_hard(prediction: str) -> dict[str, float]:
    try:
        from vn_report_pipeline.vietnamese import syllable_validity
    except ImportError:  # validator not built yet
        return {"chars": len(_clean(prediction))}
    result = syllable_validity(prediction)
    return {"chars": len(_clean(prediction)), "validity": float(result["ratio"])}


# --------------------------------------------------------------------------- driver


def _manifest() -> list[dict]:
    return [json.loads(line) for line in (EVAL / "manifest.jsonl").open(encoding="utf-8")]


def run(engine_name: str, limit: int | None) -> None:
    factory, options = ENGINES[engine_name]
    output_dir = RESULTS / engine_name
    output_dir.mkdir(parents=True, exist_ok=True)
    todo = [item for item in _manifest() if not (output_dir / f"{item['id']}.txt").exists()]
    if limit:
        todo = todo[:limit]
    if not todo:
        print(f"{engine_name}: nothing to do")
        return
    engine = factory(**options)
    from concurrent.futures import ThreadPoolExecutor

    def one(item: dict) -> tuple[dict, str, float]:
        started = time.perf_counter()
        try:
            text = engine(EVAL / item["image"])
        except Exception as error:  # record and continue; a crash is a result too
            text = ""
            print(f"  {item['id']}: {type(error).__name__}: {error}")
        return item, text, time.perf_counter() - started

    wall = time.perf_counter()
    with ThreadPoolExecutor(max_workers=getattr(engine, "concurrency", 1)) as pool:
        for index, (item, text, elapsed) in enumerate(pool.map(one, todo), 1):
            (output_dir / f"{item['id']}.txt").write_text(text, encoding="utf-8")
            with (output_dir / "_timings.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps({"id": item["id"], "seconds": elapsed}) + "\n")
            print(f"{engine_name} {index}/{len(todo)} {item['id']} {elapsed:.1f}s", flush=True)
    wall = time.perf_counter() - wall
    print(f"{engine_name}: {len(todo)} pages in {wall:.0f}s = {len(todo) / wall:.2f} pages/s")
    (output_dir / "_throughput.json").write_text(
        json.dumps({"pages": len(todo), "seconds": wall}), encoding="utf-8"
    )


def score() -> None:
    manifest = _manifest()
    rows = []
    for engine_dir in sorted(path for path in RESULTS.iterdir() if path.is_dir()):
        gold: dict[str, list] = {}
        hard, blank_chars = {}, []
        for item in manifest:
            path = engine_dir / f"{item['id']}.txt"
            if not path.exists():
                continue
            prediction = path.read_text(encoding="utf-8")
            if item["split"] == "gold":
                reference = (EVAL / item["reference"]).read_text(encoding="utf-8")
                gold.setdefault(item["kind"], []).append(score_gold(prediction, reference))
            elif item.get("dark_pixels_36dpi", 1) == 0:
                blank_chars.append(len(_clean(prediction)))
            else:
                hard.setdefault(item["kind"], []).append(score_hard(prediction))
        timings = [json.loads(line)["seconds"] for line in (engine_dir / "_timings.jsonl").open()] \
            if (engine_dir / "_timings.jsonl").exists() else []

        def mean(values: list[float]) -> float:
            return sum(values) / len(values) if values else float("nan")

        def median(values: list[float]) -> float:
            ordered = sorted(values)
            return ordered[len(ordered) // 2] if ordered else float("nan")

        row = {"engine": engine_dir.name, "sec_per_page": median(timings)}
        for kind, values in sorted(gold.items()):
            row[f"{kind}_n"] = len(values)
            row[f"{kind}_cer_median"] = median([g["cer"] for g in values])
            row[f"{kind}_cer_mean"] = mean([g["cer"] for g in values])
            row[f"{kind}_token_f1"] = mean([g["token_f1"] for g in values])
            row[f"{kind}_token_recall"] = mean([g["token_recall"] for g in values])
            row[f"{kind}_token_precision"] = mean([g["token_precision"] for g in values])
        for kind, values in sorted(hard.items()):
            row[f"{kind}_validity"] = mean([v.get("validity", float("nan")) for v in values])
            row[f"{kind}_chars"] = mean([v["chars"] for v in values])
        rows.append(row)
    (RESULTS / "scores.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
    for row in rows:
        print(json.dumps({k: (round(v, 4) if isinstance(v, float) else v) for k, v in row.items()},
                         ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", choices=sorted(ENGINES))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--score", action="store_true")
    args = parser.parse_args()
    if args.engine:
        run(args.engine, args.limit)
    if args.score:
        score()


if __name__ == "__main__":
    main()
