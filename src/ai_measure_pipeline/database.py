from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ai_measure_pipeline.models import (
    ClassificationRecord,
    ClassificationStatus,
    MatchedSentence,
    ScannedFilingRecord,
    SelectedFiling,
)


SCHEMA_VERSION = 2
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")
_ABS_TRUST_SIC = "6189"


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def resolve_fiscal_year(report_date: str | None, filing_date: str) -> tuple[int, str]:
    """Derive fiscal year from report_date, falling back to filing_date when missing."""
    if report_date:
        match = _DATE_RE.match(report_date.strip())
        if match:
            year = int(match.group(1))
            if 1990 <= year <= 2100:
                return year, "report_date"
    match = _DATE_RE.match(filing_date.strip())
    if not match:
        raise ValueError(f"Cannot parse filing_date '{filing_date}' for fiscal year")
    year, month = int(match.group(1)), int(match.group(2))
    # 10-Ks filed in Jan-Apr almost always cover the prior calendar fiscal year.
    return (year - 1 if month <= 4 else year), "filing_date_inferred"


class SecReadOnlyRepository:
    """Strictly read-only interface to SEC_DATA/metadata/metadata.db."""

    def __init__(self, database_path: Path) -> None:
        resolved = database_path.resolve()
        if not resolved.exists():
            raise FileNotFoundError(f"SEC metadata database not found: {resolved}")
        self.database_path = resolved
        uri = f"{resolved.as_uri()}?mode=ro"
        self.connection = sqlite3.connect(uri, uri=True, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA query_only = ON")
        self.connection.execute("PRAGMA busy_timeout = 30000")

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> SecReadOnlyRepository:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def bank_sics_by_cik(self) -> dict[str, tuple[str | None, set[str]]]:
        """Return {cik: (latest_company_name, set_of_observed_sics)} across SEC filings."""
        result: dict[str, tuple[str | None, set[str]]] = {}
        for row in self.connection.execute("SELECT cik, company_name FROM companies"):
            result[str(row["cik"]).zfill(10)] = (row["company_name"], set())

        cursor = self.connection.execute(
            """
            SELECT cik, company_name, sic
            FROM filing_entities
            WHERE cik IS NOT NULL
            """
        )
        for row in cursor:
            cik = str(row["cik"]).zfill(10)
            name, sics = result.get(cik, (None, set()))
            if row["company_name"]:
                name = str(row["company_name"])
            if row["sic"]:
                sics.add(str(row["sic"]).strip().zfill(4))
            result[cik] = (name, sics)
        return result

    def ciks_by_sic(self, sics: Sequence[str]) -> set[str]:
        normalized = sorted({str(s).strip().zfill(4) for s in sics if str(s).strip()})
        if not normalized:
            return set()
        placeholders = ",".join("?" for _ in normalized)
        cursor = self.connection.execute(
            f"""
            SELECT DISTINCT cik
            FROM filing_entities
            WHERE sic IN ({placeholders})
            """,
            normalized,
        )
        return {str(row["cik"]).zfill(10) for row in cursor}

    def select_10k_filings(
        self,
        *,
        ciks: set[str] | None,
        start_year: int,
        end_year: int,
        text_profile: str = "clean-v2",
        include_amendments_fallback: bool = True,
    ) -> tuple[list[SelectedFiling], dict[str, int]]:
        """Select exactly one clean-v2 10-K filing per (cik, fiscal_year).

        Joins via `filing_entities` so co-registrant and subsidiary banks are captured,
        while excluding secondary co-registrant appearances on ABS trust (SIC 6189)
        filings and preferring a bank's own primary 10-K over co-registrant stubs.
        Queries filing_date through `end_year + 1` so Dec-31 FY `end_year` 10-Ks filed
        in early `end_year + 1` are never missed.
        """
        date_lo = f"{start_year}-01-01"
        date_hi = f"{end_year + 1}-12-31"
        query = """
            WITH first_pos AS (
                SELECT accession_number, MIN(position) AS min_pos
                FROM filing_entities
                GROUP BY accession_number
            ),
            primary_entity AS (
                SELECT fe.accession_number, fe.sic AS primary_sic
                FROM filing_entities fe
                INNER JOIN first_pos fp
                    ON fp.accession_number = fe.accession_number
                    AND fp.min_pos = fe.position
            )
            SELECT
                f.accession_number,
                f.cik AS filing_cik,
                pe.primary_sic,
                fe.cik AS entity_cik,
                COALESCE(fe.company_name, f.company_name) AS entity_name,
                fe.sic AS entity_sic,
                fe.role AS entity_role,
                fe.position AS entity_pos,
                f.base_form,
                f.filing_type,
                f.filing_date,
                f.report_date,
                pa.local_path
            FROM filings f
            INNER JOIN processed_artifacts pa
                ON pa.accession_number = f.accession_number
                AND pa.profile = ?
                AND pa.status = 'SUCCESS'
            INNER JOIN filing_entities fe
                ON fe.accession_number = f.accession_number
            LEFT JOIN primary_entity pe
                ON pe.accession_number = f.accession_number
            WHERE f.base_form = '10-K'
              AND f.filing_date >= ?
              AND f.filing_date <= ?
              AND pa.local_path IS NOT NULL
        """
        # Fallback rows for rare filings lacking filing_entities rows.
        fallback_query = """
            SELECT
                f.accession_number,
                f.cik AS filing_cik,
                NULL AS primary_sic,
                f.cik AS entity_cik,
                f.company_name AS entity_name,
                NULL AS entity_sic,
                'FILER' AS entity_role,
                0 AS entity_pos,
                f.base_form,
                f.filing_type,
                f.filing_date,
                f.report_date,
                pa.local_path
            FROM filings f
            INNER JOIN processed_artifacts pa
                ON pa.accession_number = f.accession_number
                AND pa.profile = ?
                AND pa.status = 'SUCCESS'
            WHERE f.base_form = '10-K'
              AND f.filing_date >= ?
              AND f.filing_date <= ?
              AND pa.local_path IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM filing_entities fe
                  WHERE fe.accession_number = f.accession_number
              )
        """
        stats: dict[str, int] = {
            "raw_entity_rows": 0,
            "excluded_by_cik_filter": 0,
            "excluded_outside_fiscal_year_range": 0,
            "excluded_abs_trust_coregistrant": 0,
            "excluded_amendment_when_original_exists": 0,
            "deduplicated_same_cik_fy": 0,
            "fiscal_year_inferred_from_filing_date": 0,
            "selected_original_10k": 0,
            "selected_amendment_fallback": 0,
            "fallback_filings_without_entities": 0,
        }

        # Group candidates by (cik, fiscal_year) keeping best role per accession.
        # Tuple: (role_rank, pos, is_abs_primary, is_primary_filer, SelectedFiling)
        per_cik_fy_accession: dict[
            tuple[str, int], dict[str, tuple[int, int, bool, bool, SelectedFiling]]
        ] = {}

        def _ingest_rows(rows: Iterable[sqlite3.Row], is_fallback: bool = False) -> None:
            for row in rows:
                stats["raw_entity_rows"] += 1
                if is_fallback:
                    stats["fallback_filings_without_entities"] += 1
                cik = str(row["entity_cik"]).zfill(10)
                if ciks is not None and cik not in ciks:
                    stats["excluded_by_cik_filter"] += 1
                    continue
                filing_date = str(row["filing_date"])
                report_date = str(row["report_date"]) if row["report_date"] else None
                fiscal_year, fy_source = resolve_fiscal_year(report_date, filing_date)
                if fiscal_year < start_year or fiscal_year > end_year:
                    stats["excluded_outside_fiscal_year_range"] += 1
                    continue
                role = str(row["entity_role"] or "").upper()
                role_rank = 0 if role == "FILER" else 1
                pos = int(row["entity_pos"] or 0)
                primary_filing_cik = str(row["filing_cik"]).zfill(10)
                primary_sic = (
                    str(row["primary_sic"]).strip().zfill(4) if row["primary_sic"] else None
                )
                is_abs_primary = primary_sic == _ABS_TRUST_SIC
                is_primary_filer = (pos == 0) or (primary_filing_cik == cik)
                if is_abs_primary and not is_primary_filer:
                    stats["excluded_abs_trust_coregistrant"] += 1
                    continue

                sic = str(row["entity_sic"]).strip().zfill(4) if row["entity_sic"] else None
                accession = str(row["accession_number"])
                candidate = SelectedFiling(
                    accession_number=accession,
                    cik=cik,
                    company_name=str(row["entity_name"]) if row["entity_name"] else None,
                    sic=sic,
                    base_form=str(row["base_form"]),
                    filing_type=str(row["filing_type"]).strip().upper(),
                    filing_date=filing_date,
                    report_date=report_date,
                    fiscal_year=fiscal_year,
                    fiscal_year_source=fy_source,
                    clean_text_relpath=str(row["local_path"]),
                )
                key = (cik, fiscal_year)
                acc_map = per_cik_fy_accession.setdefault(key, {})
                existing = acc_map.get(accession)
                if existing is None or (role_rank, pos) < (existing[0], existing[1]):
                    acc_map[accession] = (role_rank, pos, is_abs_primary, is_primary_filer, candidate)

        _ingest_rows(self.connection.execute(query, (text_profile, date_lo, date_hi)))
        _ingest_rows(
            self.connection.execute(fallback_query, (text_profile, date_lo, date_hi)),
            is_fallback=True,
        )

        selected: list[SelectedFiling] = []
        for key in sorted(per_cik_fy_accession):
            entries = list(per_cik_fy_accession[key].values())
            originals = [e for e in entries if e[4].filing_type == "10-K"]
            amendments = [e for e in entries if e[4].filing_type != "10-K"]
            if originals:
                chosen_pool = originals
                if amendments:
                    stats["excluded_amendment_when_original_exists"] += len(amendments)
            elif include_amendments_fallback and amendments:
                chosen_pool = amendments
            else:
                stats["excluded_amendment_when_original_exists"] += len(amendments)
                continue

            # Prefer non-ABS primary filer over secondary co-registrant, then latest filing_date.
            chosen_pool.sort(
                key=lambda e: (
                    0 if e[2] else 1,
                    1 if e[3] else 0,
                    1 if e[0] == 0 else 0,
                    e[4].filing_date,
                    e[4].accession_number,
                )
            )
            chosen = chosen_pool[-1][4]
            if len(chosen_pool) > 1:
                stats["deduplicated_same_cik_fy"] += len(chosen_pool) - 1
            if chosen.fiscal_year_source == "filing_date_inferred":
                stats["fiscal_year_inferred_from_filing_date"] += 1
            if chosen.filing_type == "10-K":
                stats["selected_original_10k"] += 1
            else:
                stats["selected_amendment_fallback"] += 1
            selected.append(chosen)

        stats["selected_total"] = len(selected)
        return selected, stats


class AiMeasureStore:
    """Read-write SQLite checkpoint store for ai-measure derived outputs."""

    def __init__(self, database_path: Path) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        self.database_path = database_path
        self.connection = sqlite3.connect(database_path, timeout=30)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA synchronous = NORMAL")
        self.connection.execute("PRAGMA busy_timeout = 30000")

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> AiMeasureStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def initialize(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_version (
                version INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS run_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS scanned_filings (
                accession_number TEXT PRIMARY KEY,
                cik TEXT NOT NULL,
                company_name TEXT,
                sic TEXT,
                fiscal_year INTEGER NOT NULL,
                fiscal_year_source TEXT NOT NULL,
                filing_date TEXT NOT NULL,
                report_date TEXT,
                filing_type TEXT NOT NULL,
                n_sentences INTEGER NOT NULL,
                n_words INTEGER NOT NULL,
                n_raw_ai_sentences INTEGER NOT NULL,
                raw_subcat_counts_json TEXT NOT NULL,
                raw_section_counts_json TEXT NOT NULL,
                sample_tag TEXT NOT NULL,
                text_sha256 TEXT,
                scanned_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS filing_cik_map (
                cik TEXT NOT NULL,
                fiscal_year INTEGER NOT NULL,
                accession_number TEXT NOT NULL
                    REFERENCES scanned_filings(accession_number) ON DELETE CASCADE,
                company_name TEXT,
                sic TEXT,
                fiscal_year_source TEXT NOT NULL,
                filing_date TEXT NOT NULL,
                report_date TEXT,
                filing_type TEXT NOT NULL,
                sample_tag TEXT NOT NULL,
                PRIMARY KEY (cik, fiscal_year)
            );

            CREATE TABLE IF NOT EXISTS matched_sentences (
                sentence_uid TEXT PRIMARY KEY,
                accession_number TEXT NOT NULL
                    REFERENCES scanned_filings(accession_number) ON DELETE CASCADE,
                cik TEXT NOT NULL,
                fiscal_year INTEGER NOT NULL,
                sentence_idx INTEGER NOT NULL,
                section TEXT NOT NULL,
                prev_sentence TEXT NOT NULL,
                sentence TEXT NOT NULL,
                next_sentence TEXT NOT NULL,
                matched_keywords_json TEXT NOT NULL,
                matched_subcategories_json TEXT NOT NULL,
                matched_tiers_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS classifications (
                sentence_uid TEXT NOT NULL
                    REFERENCES matched_sentences(sentence_uid) ON DELETE CASCADE,
                model_id TEXT NOT NULL,
                prompt_version TEXT NOT NULL,
                status TEXT NOT NULL,
                is_ai INTEGER,
                content_type TEXT,
                specificity INTEGER,
                raw_response TEXT,
                error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (sentence_uid, model_id, prompt_version)
            );

            CREATE INDEX IF NOT EXISTS idx_scanned_cik_fy
                ON scanned_filings(cik, fiscal_year);
            CREATE INDEX IF NOT EXISTS idx_scanned_sample
                ON scanned_filings(sample_tag);
            CREATE INDEX IF NOT EXISTS idx_filing_cik_map_accession
                ON filing_cik_map(accession_number);
            CREATE INDEX IF NOT EXISTS idx_matched_accession
                ON matched_sentences(accession_number);
            CREATE INDEX IF NOT EXISTS idx_matched_cik_fy
                ON matched_sentences(cik, fiscal_year);
            CREATE INDEX IF NOT EXISTS idx_cls_model_prompt_status
                ON classifications(model_id, prompt_version, status);
            """
        )
        row = self.connection.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        if row is None:
            self.connection.execute(
                "INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,)
            )
            self.connection.commit()
        elif int(row["version"]) == 1:
            # Backfill filing_cik_map for existing v1 databases and bump version.
            with self.connection:
                self.connection.execute(
                    """
                    INSERT OR IGNORE INTO filing_cik_map (
                        cik, fiscal_year, accession_number, company_name, sic,
                        fiscal_year_source, filing_date, report_date, filing_type, sample_tag
                    )
                    SELECT cik, fiscal_year, accession_number, company_name, sic,
                           fiscal_year_source, filing_date, report_date, filing_type, sample_tag
                    FROM scanned_filings
                    """
                )
                self.connection.execute(
                    "UPDATE schema_version SET version = ?", (SCHEMA_VERSION,)
                )

    def set_metadata(self, key: str, value: Any) -> None:
        encoded = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
        self.connection.execute(
            """
            INSERT INTO run_metadata(key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at
            """,
            (key, encoded, utc_now()),
        )
        self.connection.commit()

    def get_metadata(self, key: str) -> str | None:
        row = self.connection.execute(
            "SELECT value FROM run_metadata WHERE key = ?", (key,)
        ).fetchone()
        return str(row["value"]) if row else None

    def already_scanned_accessions(self) -> set[str]:
        return {
            str(row["accession_number"])
            for row in self.connection.execute("SELECT accession_number FROM scanned_filings")
        }

    def upsert_scan_batch(
        self,
        items: Sequence[tuple[ScannedFilingRecord, list[MatchedSentence]]],
    ) -> None:
        if not items:
            return
        with self.connection:
            for filing, sentences in items:
                self.connection.execute(
                    """
                    INSERT INTO scanned_filings (
                        accession_number, cik, company_name, sic, fiscal_year,
                        fiscal_year_source, filing_date, report_date, filing_type,
                        n_sentences, n_words, n_raw_ai_sentences,
                        raw_subcat_counts_json, raw_section_counts_json,
                        sample_tag, text_sha256, scanned_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(accession_number) DO UPDATE SET
                        cik=excluded.cik,
                        company_name=excluded.company_name,
                        sic=excluded.sic,
                        fiscal_year=excluded.fiscal_year,
                        fiscal_year_source=excluded.fiscal_year_source,
                        filing_date=excluded.filing_date,
                        report_date=excluded.report_date,
                        filing_type=excluded.filing_type,
                        n_sentences=excluded.n_sentences,
                        n_words=excluded.n_words,
                        n_raw_ai_sentences=excluded.n_raw_ai_sentences,
                        raw_subcat_counts_json=excluded.raw_subcat_counts_json,
                        raw_section_counts_json=excluded.raw_section_counts_json,
                        sample_tag=excluded.sample_tag,
                        text_sha256=excluded.text_sha256,
                        scanned_at=excluded.scanned_at
                    """,
                    (
                        filing.accession_number,
                        filing.cik,
                        filing.company_name,
                        filing.sic,
                        filing.fiscal_year,
                        filing.fiscal_year_source,
                        filing.filing_date,
                        filing.report_date,
                        filing.filing_type,
                        filing.n_sentences,
                        filing.n_words,
                        filing.n_raw_ai_sentences,
                        json.dumps(filing.raw_subcat_counts, sort_keys=True),
                        json.dumps(filing.raw_section_counts, sort_keys=True),
                        filing.sample_tag,
                        filing.text_sha256,
                        filing.scanned_at,
                    ),
                )
                self.connection.execute(
                    """
                    INSERT INTO filing_cik_map (
                        cik, fiscal_year, accession_number, company_name, sic,
                        fiscal_year_source, filing_date, report_date, filing_type, sample_tag
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cik, fiscal_year) DO UPDATE SET
                        accession_number=excluded.accession_number,
                        company_name=excluded.company_name,
                        sic=excluded.sic,
                        fiscal_year_source=excluded.fiscal_year_source,
                        filing_date=excluded.filing_date,
                        report_date=excluded.report_date,
                        filing_type=excluded.filing_type,
                        sample_tag=excluded.sample_tag
                    """,
                    (
                        filing.cik,
                        filing.fiscal_year,
                        filing.accession_number,
                        filing.company_name,
                        filing.sic,
                        filing.fiscal_year_source,
                        filing.filing_date,
                        filing.report_date,
                        filing.filing_type,
                        filing.sample_tag,
                    ),
                )
                # Replace matched sentences cleanly on rescan (cascades old labels for removed UIDs).
                self.connection.execute(
                    "DELETE FROM matched_sentences WHERE accession_number = ?",
                    (filing.accession_number,),
                )
                if sentences:
                    self.connection.executemany(
                        """
                        INSERT INTO matched_sentences (
                            sentence_uid, accession_number, cik, fiscal_year, sentence_idx,
                            section, prev_sentence, sentence, next_sentence,
                            matched_keywords_json, matched_subcategories_json, matched_tiers_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        [
                            (
                                s.sentence_uid,
                                s.accession_number,
                                s.cik,
                                s.fiscal_year,
                                s.sentence_idx,
                                s.section,
                                s.prev_sentence,
                                s.sentence,
                                s.next_sentence,
                                json.dumps(list(s.matched_keywords), ensure_ascii=False),
                                json.dumps(list(s.matched_subcategories), ensure_ascii=False),
                                json.dumps(list(s.matched_tiers), ensure_ascii=False),
                            )
                            for s in sentences
                        ],
                    )

    def upsert_filing_cik_links(
        self, filings: Sequence[SelectedFiling], sample_tag: str
    ) -> None:
        """Persist every selected (cik, fiscal_year) -> accession link (supports joint 10-Ks)."""
        if not filings:
            return
        with self.connection:
            self.connection.executemany(
                """
                INSERT INTO filing_cik_map (
                    cik, fiscal_year, accession_number, company_name, sic,
                    fiscal_year_source, filing_date, report_date, filing_type, sample_tag
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cik, fiscal_year) DO UPDATE SET
                    accession_number=excluded.accession_number,
                    company_name=excluded.company_name,
                    sic=excluded.sic,
                    fiscal_year_source=excluded.fiscal_year_source,
                    filing_date=excluded.filing_date,
                    report_date=excluded.report_date,
                    filing_type=excluded.filing_type,
                    sample_tag=excluded.sample_tag
                """,
                [
                    (
                        f.cik,
                        f.fiscal_year,
                        f.accession_number,
                        f.company_name,
                        f.sic,
                        f.fiscal_year_source,
                        f.filing_date,
                        f.report_date,
                        f.filing_type,
                        sample_tag,
                    )
                    for f in filings
                ],
            )

    def _accessions_for_ciks(self, ciks: set[str]) -> set[str]:
        normalized = {c.zfill(10) for c in ciks}
        accessions: set[str] = set()
        for row in self.connection.execute(
            "SELECT cik, accession_number FROM filing_cik_map"
        ):
            if str(row["cik"]).zfill(10) in normalized:
                accessions.add(str(row["accession_number"]))
        return accessions

    @staticmethod
    def _row_to_sentence(row: sqlite3.Row) -> MatchedSentence:
        return MatchedSentence(
            sentence_uid=str(row["sentence_uid"]),
            accession_number=str(row["accession_number"]),
            cik=str(row["cik"]),
            fiscal_year=int(row["fiscal_year"]),
            sentence_idx=int(row["sentence_idx"]),
            section=str(row["section"]),
            prev_sentence=str(row["prev_sentence"]),
            sentence=str(row["sentence"]),
            next_sentence=str(row["next_sentence"]),
            matched_keywords=tuple(json.loads(row["matched_keywords_json"])),
            matched_subcategories=tuple(json.loads(row["matched_subcategories_json"])),
            matched_tiers=tuple(json.loads(row["matched_tiers_json"])),
        )

    def fetch_scanned_filings(
        self, ciks: set[str] | None = None
    ) -> list[sqlite3.Row]:
        rows = self.connection.execute(
            """
            SELECT
                m.accession_number,
                m.cik,
                m.company_name,
                m.sic,
                m.fiscal_year,
                m.fiscal_year_source,
                m.filing_date,
                m.report_date,
                m.filing_type,
                m.sample_tag,
                s.n_sentences,
                s.n_words,
                s.n_raw_ai_sentences,
                s.raw_subcat_counts_json,
                s.raw_section_counts_json,
                s.text_sha256,
                s.scanned_at
            FROM filing_cik_map m
            INNER JOIN scanned_filings s
                ON s.accession_number = m.accession_number
            ORDER BY m.cik, m.fiscal_year, m.accession_number
            """
        ).fetchall()
        if ciks is None:
            return rows
        normalized = {c.zfill(10) for c in ciks}
        return [r for r in rows if str(r["cik"]).zfill(10) in normalized]

    def fetch_matched_sentences(
        self, ciks: set[str] | None = None
    ) -> list[MatchedSentence]:
        rows = self.connection.execute(
            "SELECT * FROM matched_sentences ORDER BY accession_number, sentence_idx"
        ).fetchall()
        if ciks is None:
            return [self._row_to_sentence(r) for r in rows]
        normalized = {c.zfill(10) for c in ciks}
        allowed_accs = self._accessions_for_ciks(normalized)
        return [
            self._row_to_sentence(r)
            for r in rows
            if str(r["accession_number"]) in allowed_accs or str(r["cik"]).zfill(10) in normalized
        ]

    def pending_sentences_for_classification(
        self,
        *,
        model_id: str,
        prompt_version: str,
        ciks: set[str] | None = None,
        retry_failed: bool = False,
        limit: int | None = None,
    ) -> list[tuple[MatchedSentence, int]]:
        """Return (MatchedSentence, prior_attempts) needing classification."""
        normalized = {c.zfill(10) for c in ciks} if ciks is not None else None
        allowed_accs = self._accessions_for_ciks(normalized) if normalized is not None else None
        query = """
            SELECT m.*, c.status AS cls_status, COALESCE(c.attempts, 0) AS cls_attempts
            FROM matched_sentences m
            LEFT JOIN classifications c
                ON c.sentence_uid = m.sentence_uid
                AND c.model_id = ?
                AND c.prompt_version = ?
            ORDER BY m.accession_number, m.sentence_idx
        """
        pending: list[tuple[MatchedSentence, int]] = []
        for row in self.connection.execute(query, (model_id, prompt_version)):
            if normalized is not None and allowed_accs is not None:
                if (
                    str(row["accession_number"]) not in allowed_accs
                    and str(row["cik"]).zfill(10) not in normalized
                ):
                    continue
            status = row["cls_status"]
            if status == ClassificationStatus.SUCCESS:
                continue
            if status == ClassificationStatus.FAILED and not retry_failed:
                continue
            pending.append((self._row_to_sentence(row), int(row["cls_attempts"])))
            if limit is not None and len(pending) >= limit:
                break
        return pending

    def save_classification_batch(self, records: Sequence[ClassificationRecord]) -> None:
        if not records:
            return
        with self.connection:
            self.connection.executemany(
                """
                INSERT INTO classifications (
                    sentence_uid, model_id, prompt_version, status, is_ai,
                    content_type, specificity, raw_response, error, attempts, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sentence_uid, model_id, prompt_version) DO UPDATE SET
                    status=excluded.status,
                    is_ai=excluded.is_ai,
                    content_type=excluded.content_type,
                    specificity=excluded.specificity,
                    raw_response=excluded.raw_response,
                    error=excluded.error,
                    attempts=excluded.attempts,
                    updated_at=excluded.updated_at
                """,
                [
                    (
                        r.sentence_uid,
                        r.model_id,
                        r.prompt_version,
                        r.status,
                        r.is_ai,
                        r.content_type,
                        r.specificity,
                        r.raw_response,
                        r.error,
                        r.attempts,
                        r.updated_at,
                    )
                    for r in records
                ],
            )

    def fetch_classifications(
        self,
        *,
        model_id: str,
        prompt_version: str,
        ciks: set[str] | None = None,
    ) -> dict[str, sqlite3.Row]:
        normalized = {c.zfill(10) for c in ciks} if ciks is not None else None
        allowed_accs = self._accessions_for_ciks(normalized) if normalized is not None else None
        query = """
            SELECT c.*, m.cik, m.accession_number
            FROM classifications c
            INNER JOIN matched_sentences m ON m.sentence_uid = c.sentence_uid
            WHERE c.model_id = ? AND c.prompt_version = ?
        """
        result: dict[str, sqlite3.Row] = {}
        for row in self.connection.execute(query, (model_id, prompt_version)):
            if normalized is not None and allowed_accs is not None:
                if (
                    str(row["accession_number"]) not in allowed_accs
                    and str(row["cik"]).zfill(10) not in normalized
                ):
                    continue
            result[str(row["sentence_uid"])] = row
        return result

    def stats(self, model_id: str | None = None, prompt_version: str | None = None) -> dict[str, Any]:
        scanned_accessions = int(
            self.connection.execute("SELECT COUNT(*) FROM scanned_filings").fetchone()[0]
        )
        cik_fiscal_years = int(
            self.connection.execute("SELECT COUNT(*) FROM filing_cik_map").fetchone()[0]
        )
        matched = int(self.connection.execute("SELECT COUNT(*) FROM matched_sentences").fetchone()[0])
        year_row = self.connection.execute(
            "SELECT MIN(fiscal_year), MAX(fiscal_year) FROM filing_cik_map"
        ).fetchone()
        unique_ciks = int(
            self.connection.execute("SELECT COUNT(DISTINCT cik) FROM filing_cik_map").fetchone()[0]
        )
        cls_summary: dict[str, Any] = {}
        if model_id and prompt_version:
            rows = self.connection.execute(
                """
                SELECT status, COUNT(*) AS cnt,
                       SUM(CASE WHEN status='SUCCESS' AND is_ai=1 THEN 1 ELSE 0 END) AS is_ai_yes,
                       SUM(CASE WHEN status='SUCCESS' AND is_ai=0 THEN 1 ELSE 0 END) AS is_ai_no
                FROM classifications
                WHERE model_id = ? AND prompt_version = ?
                GROUP BY status
                """,
                (model_id, prompt_version),
            ).fetchall()
            counts = {str(r["status"]): int(r["cnt"]) for r in rows}
            is_ai_yes = sum(int(r["is_ai_yes"] or 0) for r in rows)
            is_ai_no = sum(int(r["is_ai_no"] or 0) for r in rows)
            success = counts.get("SUCCESS", 0)
            failed = counts.get("FAILED", 0)
            cls_summary = {
                "model_id": model_id,
                "prompt_version": prompt_version,
                "success": success,
                "failed": failed,
                "pending": max(0, matched - success - failed),
                "is_ai_yes": is_ai_yes,
                "is_ai_no": is_ai_no,
            }
        return {
            "scanned_filings": cik_fiscal_years,
            "scanned_accessions": scanned_accessions,
            "cik_fiscal_years": cik_fiscal_years,
            "unique_ciks": unique_ciks,
            "min_fiscal_year": year_row[0],
            "max_fiscal_year": year_row[1],
            "matched_sentences": matched,
            "classification": cls_summary,
        }
