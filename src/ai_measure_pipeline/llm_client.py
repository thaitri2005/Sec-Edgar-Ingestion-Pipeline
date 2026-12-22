from __future__ import annotations

import json
import random
import re
import threading
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from ai_measure_pipeline.config import LlmConfig
from ai_measure_pipeline.models import CONTENT_TYPES, ParsedClassification


_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL | re.IGNORECASE)
_EXPECTED_KEYS = frozenset({"is_ai", "content_type", "specificity"})


class LlmServerError(RuntimeError):
    """Transport, timeout, rate-limit, or 5xx error from the LLM endpoint."""


class LlmParseError(ValueError):
    """The LLM responded, but output failed JSON or rubric consistency validation."""


def parse_classification_response(raw_text: str) -> ParsedClassification:
    """Strictly parse and validate a JSON classification response."""
    cleaned = raw_text.strip()
    fence = _FENCE_RE.match(cleaned)
    if fence:
        cleaned = fence.group(1).strip()
    try:
        payload = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise LlmParseError(f"Invalid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise LlmParseError(f"Expected JSON object, got {type(payload).__name__}")

    keys = set(payload.keys())
    if keys != _EXPECTED_KEYS:
        raise LlmParseError(f"Expected keys {sorted(_EXPECTED_KEYS)}, got {sorted(keys)}")

    is_ai_raw = payload["is_ai"]
    if isinstance(is_ai_raw, bool):
        is_ai = 1 if is_ai_raw else 0
    elif isinstance(is_ai_raw, int) and is_ai_raw in (0, 1):
        is_ai = is_ai_raw
    else:
        raise LlmParseError(f"Invalid is_ai value: {is_ai_raw!r}")

    content_type = payload["content_type"]
    if not isinstance(content_type, str) or content_type not in CONTENT_TYPES:
        raise LlmParseError(f"Invalid content_type value: {content_type!r}")

    spec_raw = payload["specificity"]
    if isinstance(spec_raw, bool) or not isinstance(spec_raw, int) or spec_raw not in (0, 1, 2):
        raise LlmParseError(f"Invalid specificity value: {spec_raw!r}")
    specificity = spec_raw

    if is_ai == 0:
        if content_type != "not_ai" or specificity != 0:
            raise LlmParseError(
                f"Inconsistent not-AI label: is_ai=0, content_type={content_type!r}, specificity={specificity}"
            )
    else:
        if content_type == "not_ai":
            raise LlmParseError("Inconsistent AI label: is_ai=1 with content_type='not_ai'")

    return ParsedClassification(
        is_ai=is_ai,
        content_type=content_type,
        specificity=specificity,
        raw_response=cleaned,
    )


def _retry_after_seconds(response: requests.Response) -> float | None:
    header = response.headers.get("Retry-After")
    if not header:
        return None
    try:
        value = float(header)
        return max(0.0, min(value, 60.0))
    except ValueError:
        return None


class LlmClient:
    """Thread-safe OpenAI-compatible chat-completions client (vLLM or hosted API)."""

    def __init__(self, config: LlmConfig, json_schema: dict[str, Any]) -> None:
        self.config = config
        self.json_schema = json_schema
        self.api_key = config.resolve_api_key()
        self._endpoint = f"{config.server_url}/chat/completions"
        self._models_endpoint = f"{config.server_url}/models"
        self._use_json_schema = config.use_json_schema
        self._schema_lock = threading.Lock()
        self._session = requests.Session()
        pool_size = max(8, config.max_workers * 2)
        adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)

    def close(self) -> None:
        self._session.close()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def healthy(self, timeout: float = 5.0) -> bool:
        try:
            response = self._session.get(
                self._models_endpoint, headers=self._headers(), timeout=timeout
            )
            return response.status_code == 200
        except requests.RequestException:
            return False

    def _build_payload(self, messages: list[dict[str, str]], use_schema: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.config.model_id,
            "messages": messages,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        if self.config.seed is not None:
            payload["seed"] = self.config.seed
        if use_schema:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": self.json_schema,
            }
        else:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def classify(self, messages: list[dict[str, str]]) -> ParsedClassification:
        """Send one classification request with bounded retries and schema fallback."""
        last_error: Exception | None = None
        max_attempts = 1 + self.config.retry_limit

        for attempt in range(1, max_attempts + 1):
            with self._schema_lock:
                use_schema = self._use_json_schema
            payload = self._build_payload(messages, use_schema=use_schema)

            try:
                response = self._session.post(
                    self._endpoint,
                    headers=self._headers(),
                    json=payload,
                    timeout=self.config.request_timeout_seconds,
                )
            except (requests.ConnectionError, requests.Timeout, requests.ChunkedEncodingError) as exc:
                last_error = LlmServerError(f"Request error: {exc}")
                if attempt < max_attempts:
                    self._backoff(attempt)
                    continue
                raise last_error from exc

            if response.status_code == 400 and use_schema:
                body_lower = response.text.lower()
                if any(tok in body_lower for tok in ("json_schema", "response_format", "guided_json", "structured")):
                    with self._schema_lock:
                        self._use_json_schema = False
                    # Retry immediately with json_object format without burning backoff.
                    payload = self._build_payload(messages, use_schema=False)
                    try:
                        response = self._session.post(
                            self._endpoint,
                            headers=self._headers(),
                            json=payload,
                            timeout=self.config.request_timeout_seconds,
                        )
                    except (requests.ConnectionError, requests.Timeout, requests.ChunkedEncodingError) as exc:
                        last_error = LlmServerError(f"Request error after schema fallback: {exc}")
                        if attempt < max_attempts:
                            self._backoff(attempt)
                            continue
                        raise last_error from exc

            if response.status_code in (429, 500, 502, 503, 504):
                wait = _retry_after_seconds(response)
                last_error = LlmServerError(f"HTTP {response.status_code}: {response.text[:300]}")
                if attempt < max_attempts:
                    self._backoff(attempt, override_seconds=wait)
                    continue
                raise last_error

            if response.status_code >= 400:
                raise LlmServerError(f"HTTP {response.status_code}: {response.text[:300]}")

            try:
                data = response.json()
                raw_content = data["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError, TypeError) as exc:
                last_error = LlmParseError(f"Malformed API response envelope: {exc}")
                if attempt < max_attempts:
                    self._backoff(attempt)
                    continue
                raise last_error from exc

            if not isinstance(raw_content, str):
                last_error = LlmParseError(f"Message content is not string: {type(raw_content).__name__}")
                if attempt < max_attempts:
                    self._backoff(attempt)
                    continue
                raise last_error

            try:
                return parse_classification_response(raw_content)
            except LlmParseError as exc:
                last_error = exc
                if attempt < max_attempts:
                    self._backoff(attempt)
                    continue
                raise

        raise last_error or LlmServerError("Classification failed with unknown error")

    def _backoff(self, attempt: int, override_seconds: float | None = None) -> None:
        if override_seconds is not None:
            time.sleep(override_seconds)
            return
        delay = self.config.backoff_base_seconds * (2 ** (attempt - 1))
        jitter = random.uniform(0.0, max(0.05, delay * 0.2))
        time.sleep(delay + jitter)
