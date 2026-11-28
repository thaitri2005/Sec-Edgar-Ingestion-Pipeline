# Vietnamese OCR benchmark

How the text build v3 engine was chosen. Results are from 2026-11-28 on an RTX
4080 SUPER (16 GB), Ryzen 9 9900X, vLLM `v0.32.0-cu129` in Docker.

## Evaluation set

`build_eval_set.py` samples one page per document from the production corpus
(seed 20261128). `degrade_gold.py` adds scan-like copies of the gold pages.

| Split | Pages | Reference | What it tests |
| --- | ---: | --- | --- |
| digital | 60 | page's own clean Unicode text layer | recognition on clean renders, all years |
| degraded | 60 | same references | blur, skew, noise, grey paper, JPEG at ~120–160 effective DPI |
| scan | 25 | none | real scans (no text layer); scored by syllable validity |
| legacy | 10 | none | TCVN3/VNI font pages |
| garbled | 10 | none | pages whose old embedded OCR layer stripped diacritics |

Metrics: CER after whitespace normalization (sensitive to reading order, so the
median is more informative than the mean), order-insensitive token F1/recall/
precision, and Vietnamese syllable validity (share of scored words that are
well-formed syllables; `vn_report_pipeline.vietnamese.syllable_validity`).

The gold references are imperfect: a few digital pages have broken font
mappings in their text layer, where OCR is right and the "reference" is wrong.
That caps measurable F1 below 1.0 for every engine.

## Results

| Engine | Digital token F1 | Digital CER (median) | Degraded token F1 | Degraded CER (median) | Scan validity | Pages/s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Tesseract vie+eng (v1/v2 pipeline) | 0.712 | 0.272 | 0.683 | 0.323 | 0.894 | 0.6–0.8 |
| PaddleOCR-VL-1.6, whole page | 0.767 | 0.200 | – | – | 0.999* | 1.6 |
| PaddleOCR-VL-1.6, whole page, full res | 0.745 | 0.124 | – | – | 0.913 | slow |
| **Layout + PaddleOCR-VL-1.6 regions (chosen)** | **0.893** | **0.109** | **0.859** | **0.130** | 0.996 | **1.7** |
| Layout + SenOCR-Vi regions | 0.890 | 0.112 | 0.855 | 0.141 | 0.999 | 0.8–1.0 |

\* Whole-page OCR scores high validity on scans but loops: several pages produced
5–7× more text than the page holds (token precision 0.78, mean CER 0.69).

Findings that shaped the design:

- Whole-page recognition downscales an A4 page to the model's pixel budget and
  loses Vietnamese tone marks ("cổ phần" → "cố phản"). Layout regions keep each
  crop at full 200-DPI resolution and bound generation, which removed the loops.
- Page orientation (PP-LCNet) fixed rotated landscape pages that otherwise
  scored near zero.
- A fixed darkness threshold treated grey scans as blank; ink is measured
  against the page's own background level in both directions.
- SenOCR-Vi (a Vietnamese fine-tune of the same model) was within noise of the
  base model on accuracy and ~40% slower in vLLM, so the official base model is
  used.

## Reproduce

```powershell
.\.venv\Scripts\python.exe benchmarks\vn_ocr\build_eval_set.py
.\.venv\Scripts\python.exe benchmarks\vn_ocr\degrade_gold.py
.\.venv\Scripts\vn-reports.exe --config configs\vn_reports.yaml ocr-server start
.\.venv\Scripts\python.exe -m pip install rapidfuzz
.\.venv\Scripts\python.exe benchmarks\vn_ocr\run_bench.py --engine layout-vlm-c16 --score
```

Images and results (`eval_set/`, `results/`) are not committed.
