from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
import responses

from ai_measure_pipeline.classifier import ClassificationAborted, ClassificationService
from ai_measure_pipeline.config import (
    AiMeasureConfig,
    LlmConfig,
    LoggingConfig,
    PathsConfig,
    ScanConfig,
)
from ai_measure_pipeline.database import AiMeasureStore
from ai_measure_pipeline.evaluation import (
    export_gold_sample,
    quadratic_weighted_kappa,
    score_gold_sample,
)
from ai_measure_pipeline.llm_client import LlmClient, LlmParseError, parse_classification_response
from ai_measure_pipeline.llm_server import VllmServerManager
from ai_measure_pipeline.models import MatchedSentence, ScannedFilingRecord
from ai_measure_pipeline.prompts import CLASSIFICATION_JSON_SCHEMA, build_messages


def test_zero_leakage_prompt_excludes_entity_and_time() -> None:
    sent = MatchedSentence(
        sentence_uid="0000019617-26-000001:5",
        accession_number="0000019617-26-000001",
        cik="0000019617",
        fiscal_year=2025,
        sentence_idx=5,
        section="item7_mda",
        prev_sentence="Technology spending rose this year.",
        sentence="We deployed generative AI tools to assist analysts.",
        next_sentence="Training will expand next quarter.",
        matched_keywords=("AI", "generative ai"),
        matched_subcategories=("GenAI", "GeneralAI"),
        matched_tiers=("tier1", "tier2"),
    )
    for pver in ("v1", "v2"):
        messages = build_messages(sent, prompt_version=pver)
        user_msg = messages[1]["content"]
        assert "0000019617" not in user_msg
        assert "2025" not in user_msg
        assert "0000019617-26-000001" not in user_msg
        assert "item7_mda" in user_msg
        assert "generative ai" in user_msg
        assert "Previous sentence:" in user_msg
    v2_sys = build_messages(sent, prompt_version="v2")[0]["content"]
    assert "CRITICAL ANCHORING RULE" in v2_sys
    assert "Artificial Intelligence Risk Committee" in v2_sys


def test_parse_classification_validation_and_consistency() -> None:
    ok = parse_classification_response(
        '```json\n{"is_ai": 1, "content_type": "actual_use", "specificity": 2}\n```'
    )
    assert ok.is_ai == 1 and ok.content_type == "actual_use" and ok.specificity == 2

    fp = parse_classification_response('{"is_ai": 0, "content_type": "not_ai", "specificity": 0}')
    assert fp.is_ai == 0 and fp.content_type == "not_ai" and fp.specificity == 0

    with pytest.raises(LlmParseError):
        parse_classification_response('{"is_ai": 0, "content_type": "actual_use", "specificity": 0}')
    with pytest.raises(LlmParseError):
        parse_classification_response('{"is_ai": 1, "content_type": "not_ai", "specificity": 0}')
    with pytest.raises(LlmParseError):
        parse_classification_response('{"is_ai": 1, "content_type": "actual_use", "specificity": true}')
    with pytest.raises(LlmParseError):
        parse_classification_response('{"is_ai": 1, "content_type": "bad", "specificity": 1}')


@responses.activate
def test_llm_client_schema_fallback_and_retry() -> None:
    cfg = LlmConfig(
        server_url="http://127.0.0.1:8766/v1",
        max_workers=2,
        retry_limit=2,
        backoff_base_seconds=0.0,
        use_json_schema=True,
    )
    client = LlmClient(cfg, CLASSIFICATION_JSON_SCHEMA)
    # First call: server rejects json_schema with 400 -> fallback to json_object immediately.
    responses.add(
        responses.POST,
        "http://127.0.0.1:8766/v1/chat/completions",
        status=400,
        body="json_schema response_format unsupported",
    )
    responses.add(
        responses.POST,
        "http://127.0.0.1:8766/v1/chat/completions",
        status=200,
        json={"choices": [{"message": {"content": '{"is_ai": 1, "content_type": "actual_use", "specificity": 1}'}}]},
    )
    parsed = client.classify([{"role": "user", "content": "test"}])
    assert parsed.is_ai == 1
    assert parsed.specificity == 1
    req_bodies = [json.loads(c.request.body) for c in responses.calls]
    assert req_bodies[0]["response_format"]["type"] == "json_schema"
    assert req_bodies[1]["response_format"]["type"] == "json_object"
    client.close()


def test_vllm_docker_command_matches_workstation_spec() -> None:
    cfg = LlmConfig()
    cmd = VllmServerManager(cfg).docker_command()
    assert "vllm/vllm-openai:v0.32.0-cu129" in cmd
    assert "127.0.0.1:8766:8000" in cmd
    serve_script = cmd[-1]
    assert "pip uninstall -y -q torchcodec" in serve_script
    assert "--quantization awq_marlin" in serve_script
    assert "Qwen/Qwen2.5-14B-Instruct-AWQ" in serve_script


@responses.activate
def test_classifier_circuit_breaker_and_resume(tmp_path: Path) -> None:
    cfg = AiMeasureConfig(
        paths=PathsConfig(tmp_path / "SEC_DATA", tmp_path / "out", tmp_path / "kw.csv", tmp_path / "b.xlsx"),
        scan=ScanConfig(),
        llm=LlmConfig(
            max_workers=1,
            retry_limit=0,
            max_consecutive_server_errors=2,
            commit_batch_size=1,
        ),
        logging=LoggingConfig(progress_every=1),
    )
    logger = logging.getLogger("test_ai_cls")
    logger.handlers.clear()
    logger.addHandler(logging.NullHandler())

    with AiMeasureStore(cfg.measure_db_path) as store:
        store.initialize()
        sents = [
            MatchedSentence(f"acc:{i}", "acc", "0000000001", 2024, i, "item7_mda", "", f"AI sentence {i}.", "", ("AI",), ("GeneralAI",), ("tier1",))
            for i in range(4)
        ]
        rec = ScannedFilingRecord("acc", "0000000001", "BANK", "6021", 2024, "report_date", "2025-02-01", "2024-12-31", "10-K", 10, 100, 4, {"GeneralAI": 4}, {"item7_mda": 4}, "sic-banks", "sha", "now")
        store.upsert_scan_batch([(rec, sents)])

    responses.add(responses.POST, "http://127.0.0.1:8766/v1/chat/completions", status=500, body="boom")
    responses.add(responses.POST, "http://127.0.0.1:8766/v1/chat/completions", status=500, body="boom")

    with pytest.raises(ClassificationAborted):
        ClassificationService(cfg, logger).run()

    # After server recovers, --retry-failed completes all 4 sentences cleanly.
    for _ in range(4):
        responses.add(
            responses.POST,
            "http://127.0.0.1:8766/v1/chat/completions",
            status=200,
            json={"choices": [{"message": {"content": '{"is_ai": 1, "content_type": "actual_use", "specificity": 1}'}}]},
        )
    res = ClassificationService(cfg, logger).run(retry_failed=True)
    assert res["succeeded"] == 4
    assert res["failed"] == 0


def test_eval_gold_export_and_metrics(tmp_path: Path) -> None:
    db_path = tmp_path / "ai_measure.db"
    with AiMeasureStore(db_path) as store:
        store.initialize()
        sents = [
            MatchedSentence("acc:1", "acc", "0000000001", 2020, 1, "item1_business", "", "Old ML mention.", "", ("ML",), ("ML",), ("tier1",)),
            MatchedSentence("acc:2", "acc", "0000000001", 2024, 2, "item7_mda", "", "GenAI assistant deployed.", "", ("GenAI",), ("GenAI",), ("tier2",)),
            MatchedSentence("acc:3", "acc", "0000000001", 2025, 3, "item1a_risk", "", "AI risk factor.", "", ("AI",), ("GeneralAI",), ("tier1",)),
        ]
        rec = ScannedFilingRecord("acc", "0000000001", "BANK", "6021", 2024, "report_date", "2025-02-01", "2024-12-31", "10-K", 10, 100, 3, {}, {}, "banks", "sha", "now")
        store.upsert_scan_batch([(rec, sents)])
        from ai_measure_pipeline.models import ClassificationRecord
        store.save_classification_batch(
            [
                ClassificationRecord("acc:1", "m", "v1", "SUCCESS", 0, "not_ai", 0, "{}", None, 1, "now"),
                ClassificationRecord("acc:2", "m", "v1", "SUCCESS", 1, "actual_use", 2, "{}", None, 1, "now"),
                ClassificationRecord("acc:3", "m", "v1", "SUCCESS", 1, "risk_governance", 1, "{}", None, 1, "now"),
            ]
        )
        out_csv = tmp_path / "gold.csv"
        n = export_gold_sample(store, out_csv, n=3, seed=42)
        assert n == 3

        labeled = tmp_path / "labeled.csv"
        labeled.write_text(
            "sentence_uid,gold_is_ai,gold_content_type,gold_specificity\n"
            "acc:1,0,not_ai,0\n"
            "acc:2,1,actual_use,2\n"
            "acc:3,1,risk_governance,1\n",
            encoding="utf-8",
        )
        report = score_gold_sample(
            store, labeled, model_id="m", prompt_version="v1", output_json=tmp_path / "report.json"
        )
        assert report["is_ai"]["f1"] == 1.0
        assert report["content_type_on_gold_ai"]["macro_f1"] == 1.0
        assert report["specificity_on_gold_ai"]["quadratic_weighted_kappa"] == 1.0

    assert quadratic_weighted_kappa([0, 1, 2], [0, 1, 2]) == 1.0
    assert quadratic_weighted_kappa([0, 0, 2, 2], [2, 2, 0, 0]) < 0.0
