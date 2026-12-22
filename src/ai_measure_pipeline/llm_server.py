from __future__ import annotations

import logging
import subprocess
import time
from typing import Any

from ai_measure_pipeline.config import LlmConfig
from ai_measure_pipeline.llm_client import LlmClient
from ai_measure_pipeline.prompts import CLASSIFICATION_JSON_SCHEMA


class VllmServerError(RuntimeError):
    """Raised when the local vLLM Docker container cannot be started cleanly."""


def _run_docker(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise VllmServerError(
            f"docker {' '.join(args)} failed ({result.returncode}): {result.stderr.strip() or result.stdout.strip()}"
        )
    return result


class VllmServerManager:
    """Manage the local vLLM Docker container on the RTX 4080 SUPER workstation."""

    def __init__(self, config: LlmConfig, logger: logging.Logger | None = None) -> None:
        self.config = config
        self.logger = logger or logging.getLogger("ai_measure_pipeline")

    def docker_command(self) -> list[str]:
        """Build the exact docker run command compatible with CUDA 12.9 driver 576.57."""
        c = self.config
        quant_flag = f"--quantization {c.quantization} " if c.quantization else ""
        # cu129 v0.32.0 image ships broken torchcodec audio module; uninstall before serve.
        serve_script = (
            "pip uninstall -y -q torchcodec >/dev/null 2>&1; "
            f"exec vllm serve {c.model} "
            f"--served-model-name {c.served_model_name} "
            f"{quant_flag}"
            f"--max-model-len {c.max_model_len} "
            f"--gpu-memory-utilization {c.gpu_memory_utilization} "
            f"--max-num-seqs {c.max_num_seqs}"
        )
        return [
            "docker", "run", "-d",
            "--name", c.container_name,
            "--gpus", "all",
            "--ipc=host",
            "--restart", "unless-stopped",
            "-p", f"127.0.0.1:{c.host_port}:8000",
            "-v", f"{c.hf_cache_volume}:/root/.cache/huggingface",
            "--entrypoint", "bash",
            c.docker_image,
            "-c", serve_script,
        ]

    def healthy(self) -> bool:
        client = LlmClient(self.config, CLASSIFICATION_JSON_SCHEMA)
        try:
            return client.healthy()
        finally:
            client.close()

    def running_conflict_containers(self) -> list[str]:
        conflicts: list[str] = []
        for name in self.config.conflict_containers:
            if name == self.config.container_name:
                continue
            state = _run_docker(["inspect", "-f", "{{.State.Status}}", name], check=False)
            if state.returncode == 0 and state.stdout.strip() == "running":
                conflicts.append(name)
        return conflicts

    def status(self) -> dict[str, Any]:
        docker_ok = _run_docker(["info"], check=False).returncode == 0
        state_str = "docker_unavailable"
        if docker_ok:
            res = _run_docker(
                ["inspect", "-f", "{{.State.Status}}", self.config.container_name], check=False
            )
            state_str = res.stdout.strip() if res.returncode == 0 else "not_created"
        return {
            "container_name": self.config.container_name,
            "docker_available": docker_ok,
            "container_state": state_str,
            "server_url": self.config.server_url,
            "model": self.config.model,
            "served_model_name": self.config.served_model_name,
            "healthy": self.healthy() if state_str == "running" else False,
            "conflicts_running": self.running_conflict_containers() if docker_ok else [],
        }

    def start(self, timeout_seconds: float = 900.0) -> None:
        if self.healthy():
            self.logger.info("LLM server already healthy at %s", self.config.server_url)
            return
        if _run_docker(["info"], check=False).returncode != 0:
            raise VllmServerError("Docker is not running. Start Docker Desktop first.")

        conflicts = self.running_conflict_containers()
        if conflicts:
            names = ", ".join(conflicts)
            raise VllmServerError(
                f"Conflicting GPU container(s) currently running: {names}. "
                "Stop them first so the full 16 GB RTX 4080 SUPER VRAM is free "
                f"(e.g., `docker rm -f {conflicts[0]}` or `vn-reports ocr-server stop`)."
            )

        state = _run_docker(
            ["inspect", "-f", "{{.State.Status}}", self.config.container_name], check=False
        )
        if state.returncode == 0 and state.stdout.strip() == "running":
            self.logger.info("Container %s is running; waiting for /v1/models", self.config.container_name)
        else:
            if state.returncode == 0:
                _run_docker(["rm", "-f", self.config.container_name], check=False)
            self.logger.info(
                "Starting vLLM container %s (%s) on 127.0.0.1:%s",
                self.config.container_name,
                self.config.model,
                self.config.host_port,
            )
            _run_docker(self.docker_command()[1:])

        deadline = time.monotonic() + timeout_seconds
        restarting_checks = 0
        while time.monotonic() < deadline:
            if self.healthy():
                self.logger.info("LLM server is ready at %s", self.config.server_url)
                return
            state = _run_docker(
                ["inspect", "-f", "{{.State.Status}}", self.config.container_name], check=False
            )
            st = state.stdout.strip()
            restarting_checks = restarting_checks + 1 if st == "restarting" else 0
            if st in {"exited", "dead"} or restarting_checks >= 6:
                logs = _run_docker(["logs", "--tail", "40", self.config.container_name], check=False)
                raise VllmServerError(
                    f"Container {self.config.container_name} failed to start:\n{logs.stdout}{logs.stderr}"
                )
            time.sleep(5)
        raise VllmServerError(
            f"LLM server did not become healthy within {timeout_seconds:.0f}s"
        )

    def stop(self) -> None:
        _run_docker(["rm", "-f", self.config.container_name], check=False)
        self.logger.info("Stopped/removed container %s", self.config.container_name)
