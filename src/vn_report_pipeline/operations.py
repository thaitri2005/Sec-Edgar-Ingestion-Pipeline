from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from vn_report_pipeline.metadata import MetadataRepository
from vn_report_pipeline.models import ArtifactKind, Stage
from vn_report_pipeline.storage import LocalStorage, validate_pdf


@dataclass(frozen=True, slots=True)
class VerificationIssue:
    document_id: str
    kind: str
    reason: str


def verify_run(
    repository: MetadataRepository,
    storage: LocalStorage,
    run_id: int,
    full_checksum: bool = False,
    mark_failed: bool = False,
    progress_every: int = 100,
) -> tuple[int, int, list[VerificationIssue]]:
    logger = logging.getLogger("vn_report_pipeline")
    started = time.monotonic()
    last_progress = started
    documents = {row["document_id"]: row for row in repository.documents(run_id)}
    artifacts = repository.artifacts_for_run(run_id)
    artifacts_by_document: dict[str, set[str]] = {}
    for artifact in artifacts:
        artifacts_by_document.setdefault(artifact["document_id"], set()).add(
            artifact["kind"]
        )
    issues: list[VerificationIssue] = []
    bad_documents: set[str] = set()
    artifact_failures = 0
    logger.info(
        "Verification started: %s artifacts across %s documents; full checksums %s",
        f"{len(artifacts):,}",
        f"{len(documents):,}",
        "enabled" if full_checksum else "disabled",
    )
    for index, artifact in enumerate(artifacts, 1):
        document_id = artifact["document_id"]
        kind = artifact["kind"]
        try:
            path = storage.resolve(artifact["local_path"])
            if not path.is_file():
                raise ValueError("file is missing")
            if path.stat().st_size != int(artifact["file_size"]):
                raise ValueError("file size differs from SQLite")
            checksum = (
                storage.checksum(artifact["local_path"]) if full_checksum else None
            )
            if full_checksum and checksum != artifact["checksum"]:
                raise ValueError("SHA-256 differs from SQLite")
            if kind == ArtifactKind.PDF:
                validate_pdf(path, int(artifact["expected_size"]))
                if full_checksum and checksum != artifact["expected_sha256"]:
                    raise ValueError("PDF SHA-256 differs from source manifest")
            elif kind in {ArtifactKind.PAGES_NATIVE, ArtifactKind.PAGES_OCR}:
                count = 0
                with path.open("r", encoding="utf-8") as handle:
                    for count, line in enumerate(handle, 1):
                        payload = json.loads(line)
                        if int(payload.get("page_number", 0)) != count:
                            raise ValueError("page JSONL is not sequential")
                if count == 0:
                    raise ValueError("page JSONL is empty")
            elif kind == ArtifactKind.TEXT:
                text = path.read_text(encoding="utf-8")
                if not text.startswith("<<<PAGE 1>>>"):
                    raise ValueError("normalized TXT has no first-page marker")
        except Exception as error:
            issues.append(VerificationIssue(document_id, str(kind), str(error)))
            bad_documents.add(document_id)
            artifact_failures += 1
            logger.error(
                "Verification failed for %s %s: %s", document_id, kind, error
            )

        now = time.monotonic()
        if (
            index == 1
            or index == len(artifacts)
            or index % progress_every == 0
            or now - last_progress >= 30
        ):
            elapsed = now - started
            rate = index / elapsed if elapsed > 0 else 0.0
            eta = (len(artifacts) - index) / rate if rate > 0 else 0.0
            logger.info(
                "Verification progress: %s/%s (%.1f%%), valid artifacts %s, "
                "failed %s, %.2f artifacts/s, elapsed %s, ETA %s; last %s %s",
                f"{index:,}",
                f"{len(artifacts):,}",
                100.0 * index / len(artifacts) if artifacts else 100.0,
                f"{index - artifact_failures:,}",
                f"{artifact_failures:,}",
                rate,
                _duration(elapsed),
                _duration(eta),
                kind,
                document_id,
            )
            last_progress = now

    logger.info("Artifact scan complete; checking successful-stage coverage")
    for document_id, row in documents.items():
        expected: list[str] = []
        if row["download_status"] == "SUCCESS":
            expected.append(ArtifactKind.PDF)
        if row["extraction_status"] in {"SUCCESS", "NEEDS_OCR"}:
            expected.append(ArtifactKind.PAGES_NATIVE)
        if row["ocr_status"] == "SUCCESS":
            expected.append(ArtifactKind.PAGES_OCR)
        if row["normalization_status"] == "SUCCESS":
            expected.append(ArtifactKind.TEXT)
        existing = artifacts_by_document.get(document_id, set())
        for kind in expected:
            if kind not in existing:
                issues.append(
                    VerificationIssue(
                        document_id, str(kind), "successful stage has no artifact"
                    )
                )
                bad_documents.add(document_id)

    if mark_failed:
        for issue in issues:
            repository.mark_document_stage_failed(
                run_id,
                issue.document_id,
                _stage_for_kind(issue.kind),
                f"Verification: {issue.reason}",
            )
    valid = len(documents) - len(bad_documents)
    logger.info(
        "Verification completed: %s/%s documents consistent, %s issues, elapsed %s",
        f"{valid:,}",
        f"{len(documents):,}",
        f"{len(issues):,}",
        _duration(time.monotonic() - started),
    )
    return valid, len(documents), issues


def _stage_for_kind(kind: str) -> Stage:
    return {
        ArtifactKind.PDF: Stage.DOWNLOAD,
        ArtifactKind.PAGES_NATIVE: Stage.EXTRACTION,
        ArtifactKind.PAGES_OCR: Stage.OCR,
        ArtifactKind.TEXT: Stage.NORMALIZATION,
    }.get(kind, Stage.DOWNLOAD)


def _duration(seconds: float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}h {minutes:02d}m {secs:02d}s" if hours else f"{minutes}m {secs:02d}s"
