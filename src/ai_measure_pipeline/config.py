from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml


class ConfigurationError(ValueError):
    """Raised when ai_measure YAML configuration is missing or invalid."""


DEFAULT_BANK_SIC_CODES: tuple[str, ...] = (
    "6021", "6022", "6029", "6035", "6036", "6712",
)
DEFAULT_EXTENDED_BANK_SIC_CODES: tuple[str, ...] = (
    "6021", "6022", "6029", "6035", "6036",
    "6711", "6712",
    "6141", "6159", "6162", "6163",
)


@dataclass(frozen=True, slots=True)
class PathsConfig:
    sec_data_root: Path
    output_root: Path
    keywords_csv: Path
    bank_xlsx: Path
    cik_link_csv: Path | None = None
    sec_tickers_json: Path | None = None
    manual_overrides_csv: Path | None = None


@dataclass(frozen=True, slots=True)
class ScanConfig:
    text_profile: str = "clean-v2"
    start_year: int = 2009
    end_year: int = 2026
    max_workers: int = 8
    include_amendments_fallback: bool = True
    bank_sic_codes: tuple[str, ...] = DEFAULT_BANK_SIC_CODES
    extended_bank_sic_codes: tuple[str, ...] = DEFAULT_EXTENDED_BANK_SIC_CODES
    max_sentence_chars: int = 1500
    max_context_chars: int = 600


@dataclass(frozen=True, slots=True)
class LlmConfig:
    server_url: str = "http://127.0.0.1:8766/v1"
    host_port: int = 8766
    model: str = "Qwen/Qwen2.5-14B-Instruct-AWQ"
    served_model_name: str = "qwen25-14b-awq"
    quantization: str | None = "awq_marlin"
    docker_image: str = "vllm/vllm-openai:v0.32.0-cu129"
    container_name: str = "ai-measure-vllm"
    hf_cache_volume: str = "ai-measure-hf"
    gpu_memory_utilization: float = 0.88
    max_model_len: int = 2048
    max_num_seqs: int = 64
    api_key_env: str = "AI_MEASURE_API_KEY"
    prompt_version: str = "v2"
    temperature: float = 0.0
    seed: int | None = 42
    max_tokens: int = 128
    max_workers: int = 24
    request_timeout_seconds: float = 60.0
    retry_limit: int = 3
    backoff_base_seconds: float = 1.5
    max_consecutive_server_errors: int = 10
    commit_batch_size: int = 100
    use_json_schema: bool = True
    conflict_containers: tuple[str, ...] = field(default=("vn-ocr-vllm",))

    @property
    def model_id(self) -> str:
        return self.served_model_name or self.model

    def resolve_api_key(self) -> str | None:
        if not self.api_key_env:
            return None
        value = os.environ.get(self.api_key_env, "").strip()
        return value or None


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    console_level: str = "INFO"
    file_level: str = "DEBUG"
    max_bytes: int = 10_485_760
    backup_count: int = 10
    progress_every: int = 200


@dataclass(frozen=True, slots=True)
class AiMeasureConfig:
    paths: PathsConfig
    scan: ScanConfig
    llm: LlmConfig
    logging: LoggingConfig

    @property
    def sec_metadata_db(self) -> Path:
        return self.paths.sec_data_root / "metadata" / "metadata.db"

    @property
    def measure_db_path(self) -> Path:
        return self.paths.output_root / "ai_measure.db"

    @property
    def lock_path(self) -> Path:
        return self.paths.output_root / "tmp" / "ai_measure.lock"

    def snapshot(self) -> dict[str, Any]:
        payload = asdict(self)
        paths_payload = payload["paths"]
        for key, value in list(paths_payload.items()):
            paths_payload[key] = str(value) if value is not None else None
        payload["scan"]["bank_sic_codes"] = list(self.scan.bank_sic_codes)
        payload["scan"]["extended_bank_sic_codes"] = list(self.scan.extended_bank_sic_codes)
        payload["llm"]["conflict_containers"] = list(self.llm.conflict_containers)
        # Never expose API key values in logs or manifests.
        payload["llm"]["api_key_present"] = self.llm.resolve_api_key() is not None
        payload["llm"]["api_key_value"] = "[REDACTED]" if payload["llm"]["api_key_present"] else None
        return payload


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigurationError(f"{name} must be a YAML mapping")
    return value


def _resolve_path(value: str | Path, base_dir: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path.resolve()


def _optional_path(value: Any, base_dir: Path) -> Path | None:
    if value is None or str(value).strip() == "":
        return None
    return _resolve_path(str(value), base_dir)


def _sic_tuple(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    if not isinstance(value, (list, tuple)):
        raise ConfigurationError("SIC code list must be a YAML sequence")
    return tuple(str(item).strip().zfill(4) for item in value if str(item).strip())


def load_config(path: str | Path) -> AiMeasureConfig:
    config_path = Path(path).expanduser().resolve()
    if not config_path.exists():
        raise ConfigurationError(f"Configuration file does not exist: {config_path}")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigurationError("Configuration root must be a YAML mapping")

    base_dir = config_path.parent
    paths_raw = _mapping(raw.get("paths"), "paths")
    scan_raw = _mapping(raw.get("scan"), "scan")
    llm_raw = _mapping(raw.get("llm"), "llm")
    logging_raw = _mapping(raw.get("logging"), "logging")

    for required in ("sec_data_root", "output_root", "keywords_csv", "bank_xlsx"):
        if not paths_raw.get(required):
            raise ConfigurationError(f"paths.{required} is required")

    quant = llm_raw.get("quantization", "awq_marlin")
    quant_str = str(quant).strip() if quant is not None and str(quant).strip() else None
    seed_raw = llm_raw.get("seed", 42)
    conflict_raw = llm_raw.get("conflict_containers")
    conflict_containers = (
        tuple(str(c).strip() for c in conflict_raw if str(c).strip())
        if isinstance(conflict_raw, (list, tuple))
        else ("vn-ocr-vllm",)
    )

    config = AiMeasureConfig(
        paths=PathsConfig(
            sec_data_root=_resolve_path(str(paths_raw["sec_data_root"]), base_dir),
            output_root=_resolve_path(str(paths_raw["output_root"]), base_dir),
            keywords_csv=_resolve_path(str(paths_raw["keywords_csv"]), base_dir),
            bank_xlsx=_resolve_path(str(paths_raw["bank_xlsx"]), base_dir),
            cik_link_csv=_optional_path(paths_raw.get("cik_link_csv"), base_dir),
            sec_tickers_json=_optional_path(paths_raw.get("sec_tickers_json"), base_dir),
            manual_overrides_csv=_optional_path(paths_raw.get("manual_overrides_csv"), base_dir),
        ),
        scan=ScanConfig(
            text_profile=str(scan_raw.get("text_profile", "clean-v2")).strip(),
            start_year=int(scan_raw.get("start_year", 2009)),
            end_year=int(scan_raw.get("end_year", 2026)),
            max_workers=int(scan_raw.get("max_workers", 8)),
            include_amendments_fallback=bool(scan_raw.get("include_amendments_fallback", True)),
            bank_sic_codes=_sic_tuple(scan_raw.get("bank_sic_codes"), DEFAULT_BANK_SIC_CODES),
            extended_bank_sic_codes=_sic_tuple(
                scan_raw.get("extended_bank_sic_codes"), DEFAULT_EXTENDED_BANK_SIC_CODES
            ),
            max_sentence_chars=int(scan_raw.get("max_sentence_chars", 1500)),
            max_context_chars=int(scan_raw.get("max_context_chars", 600)),
        ),
        llm=LlmConfig(
            server_url=str(llm_raw.get("server_url", "http://127.0.0.1:8766/v1")).rstrip("/"),
            host_port=int(llm_raw.get("host_port", 8766)),
            model=str(llm_raw.get("model", "Qwen/Qwen2.5-14B-Instruct-AWQ")).strip(),
            served_model_name=str(llm_raw.get("served_model_name", "qwen25-14b-awq")).strip(),
            quantization=quant_str,
            docker_image=str(llm_raw.get("docker_image", "vllm/vllm-openai:v0.32.0-cu129")).strip(),
            container_name=str(llm_raw.get("container_name", "ai-measure-vllm")).strip(),
            hf_cache_volume=str(llm_raw.get("hf_cache_volume", "ai-measure-hf")).strip(),
            gpu_memory_utilization=float(llm_raw.get("gpu_memory_utilization", 0.88)),
            max_model_len=int(llm_raw.get("max_model_len", 2048)),
            max_num_seqs=int(llm_raw.get("max_num_seqs", 64)),
            api_key_env=str(llm_raw.get("api_key_env", "AI_MEASURE_API_KEY")).strip(),
            prompt_version=str(llm_raw.get("prompt_version", "v2")).strip(),
            temperature=float(llm_raw.get("temperature", 0.0)),
            seed=(int(seed_raw) if seed_raw is not None else None),
            max_tokens=int(llm_raw.get("max_tokens", 128)),
            max_workers=int(llm_raw.get("max_workers", 24)),
            request_timeout_seconds=float(llm_raw.get("request_timeout_seconds", 60.0)),
            retry_limit=int(llm_raw.get("retry_limit", 3)),
            backoff_base_seconds=float(llm_raw.get("backoff_base_seconds", 1.5)),
            max_consecutive_server_errors=int(llm_raw.get("max_consecutive_server_errors", 10)),
            commit_batch_size=int(llm_raw.get("commit_batch_size", 100)),
            use_json_schema=bool(llm_raw.get("use_json_schema", True)),
            conflict_containers=conflict_containers,
        ),
        logging=LoggingConfig(
            console_level=str(logging_raw.get("console_level", "INFO")).upper(),
            file_level=str(logging_raw.get("file_level", "DEBUG")).upper(),
            max_bytes=int(logging_raw.get("max_bytes", 10_485_760)),
            backup_count=int(logging_raw.get("backup_count", 10)),
            progress_every=int(logging_raw.get("progress_every", 200)),
        ),
    )
    validate_config(config)
    return config


def validate_config(config: AiMeasureConfig) -> None:
    if config.scan.start_year < 1993:
        raise ConfigurationError("scan.start_year cannot be before 1993")
    if config.scan.end_year < config.scan.start_year:
        raise ConfigurationError("scan.end_year cannot be before scan.start_year")
    if config.scan.max_workers < 1:
        raise ConfigurationError("scan.max_workers must be at least 1")
    if not config.scan.text_profile:
        raise ConfigurationError("scan.text_profile cannot be empty")
    if config.scan.max_sentence_chars < 100:
        raise ConfigurationError("scan.max_sentence_chars must be at least 100")
    if config.scan.max_context_chars < 0:
        raise ConfigurationError("scan.max_context_chars cannot be negative")

    if not config.llm.server_url.startswith(("http://", "https://")):
        raise ConfigurationError("llm.server_url must start with http:// or https://")
    if not (1 <= config.llm.host_port <= 65535):
        raise ConfigurationError("llm.host_port must be between 1 and 65535")
    if not config.llm.model:
        raise ConfigurationError("llm.model cannot be empty")
    if not (0.1 <= config.llm.gpu_memory_utilization <= 0.99):
        raise ConfigurationError("llm.gpu_memory_utilization must be in [0.1, 0.99]")
    if config.llm.max_model_len < 256:
        raise ConfigurationError("llm.max_model_len must be at least 256")
    if config.llm.max_num_seqs < 1:
        raise ConfigurationError("llm.max_num_seqs must be at least 1")
    if config.llm.temperature < 0.0:
        raise ConfigurationError("llm.temperature cannot be negative")
    if config.llm.max_tokens < 16:
        raise ConfigurationError("llm.max_tokens must be at least 16")
    if config.llm.max_workers < 1:
        raise ConfigurationError("llm.max_workers must be at least 1")
    if config.llm.request_timeout_seconds <= 0:
        raise ConfigurationError("llm.request_timeout_seconds must be positive")
    if config.llm.retry_limit < 0:
        raise ConfigurationError("llm.retry_limit cannot be negative")
    if config.llm.backoff_base_seconds < 0:
        raise ConfigurationError("llm.backoff_base_seconds cannot be negative")
    if config.llm.max_consecutive_server_errors < 1:
        raise ConfigurationError("llm.max_consecutive_server_errors must be at least 1")
    if config.llm.commit_batch_size < 1:
        raise ConfigurationError("llm.commit_batch_size must be at least 1")

    valid_levels = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
    if config.logging.console_level not in valid_levels:
        raise ConfigurationError(f"Invalid logging.console_level: {config.logging.console_level}")
    if config.logging.file_level not in valid_levels:
        raise ConfigurationError(f"Invalid logging.file_level: {config.logging.file_level}")
    if config.logging.progress_every < 1:
        raise ConfigurationError("logging.progress_every must be at least 1")

    # Prevent accidental writes directly into raw/ or metadata/ of SEC_DATA.
    sec_meta = (config.paths.sec_data_root / "metadata").resolve()
    sec_raw = (config.paths.sec_data_root / "raw").resolve()
    out = config.paths.output_root.resolve()
    if out == config.paths.sec_data_root.resolve() or out == sec_meta or sec_meta in out.parents:
        raise ConfigurationError(
            "paths.output_root must be separate from SEC_DATA root and metadata directory"
        )
    if out == sec_raw or sec_raw in out.parents:
        raise ConfigurationError("paths.output_root cannot be inside SEC_DATA/raw")
