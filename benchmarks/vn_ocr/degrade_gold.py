"""Create scan-like copies of the gold pages, keeping their exact references.

Real scans have no ground truth, so engines are compared on gold pages degraded
the way scanned annual reports are: lower effective resolution, slight skew,
blur, sensor noise, grey paper, and JPEG artifacts. Deterministic per page.

Usage: python benchmarks/vn_ocr/degrade_gold.py
"""

from __future__ import annotations

import io
import json
import random
from pathlib import Path

from PIL import Image, ImageEnhance, ImageFilter

EVAL = Path(__file__).resolve().parent / "eval_set"


def degrade(image: Image.Image, rng: random.Random) -> Image.Image:
    gray = image.convert("L")
    scale = rng.uniform(0.6, 0.8)  # ~120-160 DPI effective from a 200-DPI render
    small = gray.resize((int(gray.width * scale), int(gray.height * scale)), Image.BILINEAR)
    small = small.rotate(rng.uniform(-1.2, 1.2), resample=Image.BICUBIC, expand=False, fillcolor=255)
    small = small.filter(ImageFilter.GaussianBlur(rng.uniform(0.4, 0.9)))
    noise = Image.effect_noise(small.size, rng.uniform(8, 18))
    small = Image.blend(small, noise, rng.uniform(0.06, 0.12))
    small = ImageEnhance.Contrast(small).enhance(rng.uniform(0.65, 0.85))
    small = ImageEnhance.Brightness(small).enhance(rng.uniform(0.9, 1.0))
    page = small.resize(gray.size, Image.BILINEAR)
    buffer = io.BytesIO()
    page.save(buffer, format="JPEG", quality=rng.randint(45, 70))
    return Image.open(io.BytesIO(buffer.getvalue())).convert("RGB")


def main() -> None:
    manifest_path = EVAL / "manifest.jsonl"
    items = [json.loads(line) for line in manifest_path.open(encoding="utf-8")]
    (EVAL / "degraded").mkdir(exist_ok=True)
    existing = {item["id"] for item in items}
    added = []
    for item in items:
        if item["split"] != "gold":
            continue
        new_id = item["id"] + "_deg"
        if new_id in existing:
            continue
        rng = random.Random(new_id)
        image = degrade(Image.open(EVAL / item["image"]), rng)
        image.save(EVAL / "degraded" / f"{new_id}.png")
        added.append({**item, "id": new_id, "split": "gold", "kind": "degraded",
                      "image": f"degraded/{new_id}.png"})
    with manifest_path.open("a", encoding="utf-8") as handle:
        for item in added:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    print(f"added {len(added)} degraded gold pages")


if __name__ == "__main__":
    main()
