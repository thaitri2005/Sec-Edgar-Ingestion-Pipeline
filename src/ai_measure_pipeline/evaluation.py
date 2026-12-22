from __future__ import annotations

import csv
import random
from collections import defaultdict
from pathlib import Path
from typing import Any

from ai_measure_pipeline.database import AiMeasureStore
from ai_measure_pipeline.io_utils import write_csv_atomic, write_json_atomic
from ai_measure_pipeline.models import MatchedSentence, VALID_CONTENT_TYPES


GOLD_FIELDS: tuple[str, ...] = (
    "sentence_uid",
    "fiscal_year",
    "section",
    "matched_keywords",
    "matched_subcategories",
    "matched_tiers",
    "prev_sentence",
    "sentence",
    "next_sentence",
    "gold_is_ai",
    "gold_content_type",
    "gold_specificity",
    "notes",
)


def export_gold_sample(
    store: AiMeasureStore,
    output_path: Path,
    *,
    n: int = 150,
    seed: int = 42,
    ciks: set[str] | None = None,
) -> int:
    """Export a stratified sentence sample for optional human validation."""
    sentences = store.fetch_matched_sentences(ciks=ciks)
    if not sentences or n <= 0:
        write_csv_atomic(output_path, GOLD_FIELDS, [])
        return 0

    rng = random.Random(seed)
    pre_2023 = [s for s in sentences if s.fiscal_year < 2023]
    post_2023 = [s for s in sentences if s.fiscal_year >= 2023]

    target_pre = min(len(pre_2023), round(n / 3))
    target_post = min(len(post_2023), n - target_pre)
    # Rebalance if one period has fewer rows than requested.
    if target_pre + target_post < min(n, len(sentences)):
        rem = min(n, len(sentences)) - (target_pre + target_post)
        if len(pre_2023) > target_pre:
            add = min(rem, len(pre_2023) - target_pre)
            target_pre += add
            rem -= add
        if rem > 0 and len(post_2023) > target_post:
            target_post += min(rem, len(post_2023) - target_post)

    def _stratified_pick(pool: list[MatchedSentence], k: int) -> list[MatchedSentence]:
        if k <= 0 or not pool:
            return []
        if k >= len(pool):
            chosen = list(pool)
            rng.shuffle(chosen)
            return chosen
        buckets: dict[str, list[MatchedSentence]] = defaultdict(list)
        for s in pool:
            primary_sub = s.matched_subcategories[0] if s.matched_subcategories else "Other"
            buckets[primary_sub].append(s)
        for bucket in buckets.values():
            rng.shuffle(bucket)
        keys = sorted(buckets)
        chosen: list[MatchedSentence] = []
        while len(chosen) < k:
            progressed = False
            for key in keys:
                if buckets[key] and len(chosen) < k:
                    chosen.append(buckets[key].pop())
                    progressed = True
            if not progressed:
                break
        return chosen

    sample = _stratified_pick(pre_2023, target_pre) + _stratified_pick(post_2023, target_post)
    sample.sort(key=lambda s: (s.fiscal_year, s.sentence_uid))

    rows = [
        {
            "sentence_uid": s.sentence_uid,
            "fiscal_year": s.fiscal_year,
            "section": s.section,
            "matched_keywords": "; ".join(s.matched_keywords),
            "matched_subcategories": "; ".join(s.matched_subcategories),
            "matched_tiers": "; ".join(s.matched_tiers),
            "prev_sentence": s.prev_sentence,
            "sentence": s.sentence,
            "next_sentence": s.next_sentence,
            "gold_is_ai": "",
            "gold_content_type": "",
            "gold_specificity": "",
            "notes": "",
        }
        for s in sample
    ]
    write_csv_atomic(output_path, GOLD_FIELDS, rows)
    return len(rows)


def _binary_metrics(y_true: list[int], y_pred: list[int]) -> dict[str, Any]:
    tp = sum(1 for t, p in zip(y_true, y_pred) if t == 1 and p == 1)
    fp = sum(1 for t, p in zip(y_true, y_pred) if t == 0 and p == 1)
    fn = sum(1 for t, p in zip(y_true, y_pred) if t == 1 and p == 0)
    tn = sum(1 for t, p in zip(y_true, y_pred) if t == 0 and p == 0)
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    accuracy = (tp + tn) / max(1, len(y_true))
    return {
        "n": len(y_true),
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "tn": tn,
        "accuracy": round(accuracy, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
    }


def _macro_f1(y_true: list[str], y_pred: list[str], labels: tuple[str, ...]) -> dict[str, Any]:
    per_label: dict[str, dict[str, Any]] = {}
    f1s: list[float] = []
    for label in labels:
        tp = sum(1 for t, p in zip(y_true, y_pred) if t == label and p == label)
        fp = sum(1 for t, p in zip(y_true, y_pred) if t != label and p == label)
        fn = sum(1 for t, p in zip(y_true, y_pred) if t == label and p != label)
        support = sum(1 for t in y_true if t == label)
        prec = tp / (tp + fp) if (tp + fp) else 0.0
        rec = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
        per_label[label] = {
            "support": support,
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
        }
        if support > 0:
            f1s.append(f1)
    accuracy = sum(1 for t, p in zip(y_true, y_pred) if t == p) / max(1, len(y_true))
    macro = sum(f1s) / len(f1s) if f1s else 0.0
    return {
        "n": len(y_true),
        "accuracy": round(accuracy, 4),
        "macro_f1": round(macro, 4),
        "per_label": per_label,
    }


def quadratic_weighted_kappa(y_true: list[int], y_pred: list[int], min_rating: int = 0, max_rating: int = 2) -> float:
    """Compute quadratic-weighted Cohen's kappa without external ML libraries."""
    n = len(y_true)
    if n == 0:
        return 0.0
    k = max_rating - min_rating + 1
    observed = [[0.0] * k for _ in range(k)]
    hist_true = [0.0] * k
    hist_pred = [0.0] * k
    for t, p in zip(y_true, y_pred):
        ti, pi = t - min_rating, p - min_rating
        observed[ti][pi] += 1.0
        hist_true[ti] += 1.0
        hist_pred[pi] += 1.0

    denom_sq = float((k - 1) ** 2)
    num = 0.0
    den = 0.0
    for i in range(k):
        for j in range(k):
            weight = ((i - j) ** 2) / denom_sq
            expected = (hist_true[i] * hist_pred[j]) / n
            num += weight * observed[i][j]
            den += weight * expected
    if den == 0.0:
        return 1.0 if num == 0.0 else 0.0
    return round(1.0 - (num / den), 4)


def score_gold_sample(
    store: AiMeasureStore,
    labeled_csv: Path,
    *,
    model_id: str,
    prompt_version: str,
    output_json: Path,
) -> dict[str, Any]:
    """Score Stage 2 predictions against a manually labeled gold CSV."""
    cls_map = store.fetch_classifications(model_id=model_id, prompt_version=prompt_version)

    ai_true: list[int] = []
    ai_pred: list[int] = []
    ct_true: list[str] = []
    ct_pred: list[str] = []
    sp_true: list[int] = []
    sp_pred: list[int] = []
    missing_preds = 0
    skipped_unlabeled = 0

    with labeled_csv.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            uid = (row.get("sentence_uid") or "").strip()
            raw_ai = (row.get("gold_is_ai") or "").strip()
            if not uid or raw_ai == "":
                skipped_unlabeled += 1
                continue
            pred_row = cls_map.get(uid)
            if pred_row is None or pred_row["status"] != "SUCCESS":
                missing_preds += 1
                continue
            gold_ai = int(raw_ai)
            pred_ai = int(pred_row["is_ai"])
            ai_true.append(gold_ai)
            ai_pred.append(pred_ai)

            if gold_ai == 1:
                gold_ct = (row.get("gold_content_type") or "").strip()
                gold_sp_raw = (row.get("gold_specificity") or "").strip()
                if gold_ct in VALID_CONTENT_TYPES:
                    ct_true.append(gold_ct)
                    ct_pred.append(str(pred_row["content_type"]))
                if gold_sp_raw in {"0", "1", "2"}:
                    sp_true.append(int(gold_sp_raw))
                    sp_pred.append(int(pred_row["specificity"]))

    spec_acc = (
        round(sum(1 for t, p in zip(sp_true, sp_pred) if t == p) / len(sp_true), 4)
        if sp_true
        else 0.0
    )
    report: dict[str, Any] = {
        "model_id": model_id,
        "prompt_version": prompt_version,
        "labeled_csv": str(labeled_csv),
        "scored_rows": len(ai_true),
        "skipped_unlabeled": skipped_unlabeled,
        "missing_predictions": missing_preds,
        "is_ai": _binary_metrics(ai_true, ai_pred),
        "content_type_on_gold_ai": _macro_f1(ct_true, ct_pred, VALID_CONTENT_TYPES),
        "specificity_on_gold_ai": {
            "n": len(sp_true),
            "exact_accuracy": spec_acc,
            "quadratic_weighted_kappa": quadratic_weighted_kappa(sp_true, sp_pred, 0, 2),
        },
    }
    write_json_atomic(output_json, report)
    return report
