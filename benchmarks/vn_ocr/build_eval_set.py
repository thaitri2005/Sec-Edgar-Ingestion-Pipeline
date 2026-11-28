"""Build the Vietnamese OCR evaluation set from the production corpus.

gold/   digital-native pages whose embedded text layer is clean Unicode
        Vietnamese. The page is rendered to an image and its text layer is
        the reference, so OCR engines can be scored by character error rate.
hard/   pages without a usable text layer (scans, legacy fonts, garbled old OCR
        layers). There is no reference; engines are compared by Vietnamese
        syllable validity and manual review.

Usage: python benchmarks/vn_ocr/build_eval_set.py [--gold 60] [--hard 45]
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from vn_report_pipeline.textcheck import _VIETNAMESE_MARKED, vietnamese_issues  # noqa: E402

DATA = ROOT / "VN_DATA"
OUT = ROOT / "benchmarks" / "vn_ocr" / "eval_set"
DPI = 200


def _marked_ratio(text: str) -> float:
    letters = [ch for ch in text if ch.isalpha()]
    return sum(ch in _VIETNAMESE_MARKED for ch in letters) / max(1, len(letters))


def _render(pdf: Path, page_number: int, destination: Path) -> None:
    with pymupdf.open(pdf) as document:
        pixmap = document[page_number - 1].get_pixmap(dpi=DPI)
        pixmap.save(destination)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--gold", type=int, default=60)
    parser.add_argument("--hard", type=int, default=45)
    parser.add_argument("--seed", type=int, default=20261128)
    args = parser.parse_args()
    random.seed(args.seed)
    pymupdf.TOOLS.mupdf_display_errors(False)

    db = sqlite3.connect(f"file:{DATA / 'metadata' / 'metadata.db'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    pdfs = {
        row["document_id"]: DATA / row["local_path"]
        for row in db.execute("SELECT document_id, local_path FROM artifacts WHERE kind='PDF'")
    }
    native = {
        row["document_id"]: DATA / row["local_path"]
        for row in db.execute(
            "SELECT document_id, local_path FROM artifacts WHERE kind='PAGES_NATIVE' AND profile='native-v1'"
        )
    }
    documents = list(
        db.execute(
            "SELECT document_id, ticker, report_year FROM documents "
            "WHERE extraction_status IN ('SUCCESS','NEEDS_OCR') ORDER BY document_id"
        )
    )
    random.shuffle(documents)

    for split in ("gold", "hard"):
        (OUT / split).mkdir(parents=True, exist_ok=True)
    manifest: list[dict] = []
    gold_years: dict[int, int] = {}
    hard_kinds = {"scan": 0, "legacy": 0, "garbled": 0}
    hard_quota = {"scan": args.hard * 5 // 9, "legacy": args.hard * 2 // 9}
    hard_quota["garbled"] = args.hard - hard_quota["scan"] - hard_quota["legacy"]
    per_year_cap = max(2, args.gold // 15)

    for document in documents:
        gold_done = len([m for m in manifest if m["split"] == "gold"]) >= args.gold
        if gold_done and all(hard_kinds[k] >= hard_quota[k] for k in hard_kinds):
            break
        doc_id = document["document_id"]
        if doc_id not in native or doc_id not in pdfs or not native[doc_id].exists():
            continue
        pages = [json.loads(line) for line in native[doc_id].open(encoding="utf-8")]
        random.shuffle(pages)
        year = int(document["report_year"])
        for page in pages:
            text = page["text"]
            compact = len("".join(text.split()))
            issues = vietnamese_issues(text)
            split = kind = None
            if (
                not gold_done
                and gold_years.get(year, 0) < per_year_cap
                and compact >= 800
                and not issues
                and _marked_ratio(text) >= 0.18
            ):
                split, kind = "gold", "digital"
                gold_years[year] = gold_years.get(year, 0) + 1
            elif compact < 20 and page["page_number"] > 1 and hard_kinds["scan"] < hard_quota["scan"]:
                split, kind = "hard", "scan"
            elif compact >= 400 and hard_kinds["legacy"] < hard_quota["legacy"] and (
                issues & {"legacy_tcvn3_encoding", "legacy_vni_encoding"}
            ):
                split, kind = "hard", "legacy"
            elif (
                compact >= 400
                and hard_kinds["garbled"] < hard_quota["garbled"]
                and "vietnamese_without_diacritics" in issues
            ):
                split, kind = "hard", "garbled"
            if split is None:
                continue
            name = f"{doc_id}_p{page['page_number']:04d}"
            image = OUT / split / f"{name}.png"
            _render(pdfs[doc_id], int(page["page_number"]), image)
            if split == "hard":
                hard_kinds[kind] += 1
            if split == "gold":
                (OUT / split / f"{name}.txt").write_text(text, encoding="utf-8")
            manifest.append(
                {
                    "id": name,
                    "split": split,
                    "kind": kind,
                    "document_id": doc_id,
                    "ticker": document["ticker"],
                    "report_year": year,
                    "page_number": int(page["page_number"]),
                    "image": f"{split}/{name}.png",
                    "reference": f"{split}/{name}.txt" if split == "gold" else None,
                }
            )
            break  # at most one page per document keeps the set diverse

    scans = [m for m in manifest if m["kind"] == "scan"]
    # A blank page has no text to recognize; keep scans whose image is not empty.
    for item in scans:
        with pymupdf.open(OUT / item["image"]) as image:
            pixmap = image[0].get_pixmap(dpi=36)
            dark = sum(1 for value in pixmap.samples[::pixmap.n] if value < 128)
            item["dark_pixels_36dpi"] = dark
    (OUT / "manifest.jsonl").write_text(
        "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in manifest), encoding="utf-8"
    )
    counts: dict[str, int] = {}
    for item in manifest:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    print(counts)


if __name__ == "__main__":
    main()
