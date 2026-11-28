from __future__ import annotations

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from sec_edgar_pipeline.metadata import MetadataRepository
from sec_edgar_pipeline.storage import LocalStorageBackend


HEADER_FIRST_READ = 256 * 1024
HEADER_READ_LIMIT = 4 * 1024 * 1024
_ROLE_RE = re.compile(r"^(FILER|SUBJECT COMPANY|FILED BY):\s*$")
_FIELD_RE = re.compile(r"^([A-Z][A-Z0-9 ()/-]*?):\s*(.*)$")
_SIC_RE = re.compile(r"\[(\d{3,4})\]\s*$")
_FIELDS = {
    "COMPANY CONFORMED NAME": "company_name",
    "CENTRAL INDEX KEY": "cik",
    "STANDARD INDUSTRIAL CLASSIFICATION": "sic",
    "STATE OF INCORPORATION": "state_of_incorporation",
    "FISCAL YEAR END": "fiscal_year_end",
}


@dataclass(frozen=True, slots=True)
class FilingEntity:
    role: str
    position: int
    cik: str
    company_name: str | None
    sic: str | None
    state_of_incorporation: str | None
    fiscal_year_end: str | None


def parse_sec_header(submission_prefix: bytes) -> list[FilingEntity]:
    """Return every registrant named in an EDGAR submission's SEC-HEADER.

    The quarterly master index lists one row per registrant for a jointly filed
    submission, so discovery stores the accession under only one of them. The
    header names all co-registrants, with their SIC codes and fiscal year ends.
    """
    text = submission_prefix.decode("latin-1")
    end = len(text)
    for marker in ("</SEC-HEADER>", "<DOCUMENT>"):
        index = text.find(marker)
        if index >= 0:
            end = min(end, index)
    entities: list[FilingEntity] = []
    current: dict[str, str] | None = None
    role = ""

    def flush() -> None:
        if current and current.get("cik", "").isdigit():
            sic_match = _SIC_RE.search(current.get("sic", ""))
            entities.append(
                FilingEntity(
                    role=role,
                    position=len(entities),
                    cik=current["cik"].zfill(10),
                    company_name=current.get("company_name") or None,
                    sic=sic_match.group(1).zfill(4) if sic_match else None,
                    state_of_incorporation=current.get("state_of_incorporation") or None,
                    fiscal_year_end=current.get("fiscal_year_end") or None,
                )
            )

    for raw_line in text[:end].splitlines():
        line = raw_line.strip()
        role_match = _ROLE_RE.match(line)
        if role_match:
            flush()
            role = role_match.group(1)
            current = {}
            continue
        if current is None:
            continue
        field_match = _FIELD_RE.match(line)
        if field_match and field_match.group(1) in _FIELDS:
            key = _FIELDS[field_match.group(1)]
            # Keep the first value; later "FORMER COMPANY" blocks reuse names.
            current.setdefault(key, field_match.group(2).strip())
    flush()
    return entities


class HeaderExtractionService:
    def __init__(
        self,
        repository: MetadataRepository,
        storage: LocalStorageBackend,
        logger: logging.Logger,
    ) -> None:
        self.repository = repository
        self.storage = storage
        self.logger = logger

    def run(self, run_id: int, workers: int = 4) -> tuple[int, int]:
        target = self.repository.header_pending_count(run_id)
        self.logger.info("SEC header extraction started: %s filings for run %s", f"{target:,}", run_id)
        started = last_progress = time.monotonic()
        successful = failed = 0
        last_ordinal = -1
        with ThreadPoolExecutor(max_workers=workers) as executor:
            while True:
                items = self.repository.header_pending_items(run_id, 2000, last_ordinal)
                if not items:
                    break
                last_ordinal = int(items[-1]["ordinal"])
                results = list(executor.map(self._process_one, items))
                self.repository.save_filing_headers(results)
                for _, entities, error in results:
                    if error is None and entities:
                        successful += 1
                    else:
                        failed += 1
                now = time.monotonic()
                done = successful + failed
                if now - last_progress >= 30 or done >= target:
                    rate = done / (now - started) if now > started else 0.0
                    self.logger.info(
                        "SEC header progress: %s/%s, failed %s, %.1f filings/s",
                        f"{done:,}", f"{target:,}", f"{failed:,}", rate,
                    )
                    last_progress = now
        return successful, failed

    def _process_one(
        self, item: dict[str, Any]
    ) -> tuple[str, list[FilingEntity], str | None]:
        accession = str(item["accession_number"])
        try:
            path = PurePosixPath(str(item["source_path"]))
            prefix = self.storage.read_prefix(path, HEADER_FIRST_READ)
            if b"</SEC-HEADER>" not in prefix and b"<DOCUMENT>" not in prefix:
                # Asset-backed and fund filings can list hundreds of co-registrants.
                prefix = self.storage.read_prefix(path, HEADER_READ_LIMIT)
            entities = parse_sec_header(prefix)
            if not entities:
                return accession, [], "No FILER or SUBJECT COMPANY block in SEC header"
            return accession, entities, None
        except Exception as error:
            return accession, [], f"{type(error).__name__}: {error}"
