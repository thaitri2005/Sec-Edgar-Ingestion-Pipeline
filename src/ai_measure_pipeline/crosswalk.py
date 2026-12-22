from __future__ import annotations

import csv
import json
import re
import zipfile
from collections import Counter, defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from ai_measure_pipeline.database import SecReadOnlyRepository
from ai_measure_pipeline.io_utils import write_csv_atomic, write_json_atomic
from ai_measure_pipeline.models import BankInputRow, CrosswalkRow


_NS = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL_NS = {"r": "http://schemas.openxmlformats.org/package/2006/relationships"}
_CELL_REF_RE = re.compile(r"^([A-Z]+)\d+$")

CROSSWALK_FIELDS: tuple[str, ...] = (
    "BANK_ID",
    "permco",
    "permno",
    "ticker",
    "cik",
    "company_name",
    "sic",
    "match_source",
    "status",
    "note",
)


def _col_index(cell_ref: str) -> int | None:
    match = _CELL_REF_RE.match(cell_ref.strip().upper())
    if not match:
        return None
    idx = 0
    for ch in match.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _clean_id(value: str | None) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text.endswith(".0") and text[:-2].isdigit():
        return text[:-2]
    return text


def _normalize_cik(value: str | None) -> str | None:
    cleaned = _clean_id(value)
    if not cleaned:
        return None
    if not cleaned.isdigit() or len(cleaned) > 10:
        return None
    return cleaned.zfill(10)


def _first_sheet_path(archive: zipfile.ZipFile) -> str:
    if "xl/workbook.xml" in archive.namelist() and "xl/_rels/workbook.xml.rels" in archive.namelist():
        wb_root = ET.fromstring(archive.read("xl/workbook.xml"))
        first_sheet = wb_root.find(".//s:sheets/s:sheet", _NS)
        if first_sheet is not None:
            rid = first_sheet.attrib.get(
                "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
            )
            if rid:
                rels_root = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
                for rel in rels_root.findall("r:Relationship", _REL_NS):
                    if rel.attrib.get("Id") == rid:
                        target = rel.attrib.get("Target", "").lstrip("/")
                        if target and not target.startswith("xl/"):
                            target = f"xl/{target}"
                        if target in archive.namelist():
                            return target
    return "xl/worksheets/sheet1.xml"


def read_bank_ticker_xlsx(xlsx_path: Path) -> list[BankInputRow]:
    """Read Bank_Ticker.xlsx using stdlib zipfile + ElementTree (no openpyxl needed)."""
    if not xlsx_path.exists():
        raise FileNotFoundError(f"Bank ticker workbook not found: {xlsx_path}")

    with zipfile.ZipFile(xlsx_path) as archive:
        shared_strings: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            ss_root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            for si in ss_root.findall("s:si", _NS):
                shared_strings.append("".join(t.text or "" for t in si.findall(".//s:t", _NS)))

        sheet_path = _first_sheet_path(archive)
        sheet_root = ET.fromstring(archive.read(sheet_path))

        raw_rows: list[dict[int, str]] = []
        for row_elem in sheet_root.findall(".//s:sheetData/s:row", _NS):
            cells: dict[int, str] = {}
            fallback_col = 0
            for cell_elem in row_elem.findall("s:c", _NS):
                ref = cell_elem.attrib.get("r", "")
                col = _col_index(ref) if ref else None
                if col is None:
                    col = fallback_col
                fallback_col = col + 1

                cell_type = cell_elem.attrib.get("t")
                if cell_type == "inlineStr":
                    value = "".join(t.text or "" for t in cell_elem.findall(".//s:is//s:t", _NS))
                else:
                    v_elem = cell_elem.find("s:v", _NS)
                    if v_elem is None or v_elem.text is None:
                        value = ""
                    elif cell_type == "s":
                        value = shared_strings[int(v_elem.text)]
                    else:
                        value = v_elem.text
                cells[col] = value.strip()
            if any(cells.values()):
                raw_rows.append(cells)

    if not raw_rows:
        raise ValueError(f"Workbook appears empty: {xlsx_path}")

    header_row = raw_rows[0]
    header_map = {val.strip().lower(): col for col, val in header_row.items() if val.strip()}
    required = ("bank_id", "permco", "permno", "ticker")
    missing = [col for col in required if col not in header_map]
    if missing:
        raise ValueError(
            f"Bank workbook missing required columns {missing}; found {sorted(header_map)}"
        )

    rows: list[BankInputRow] = []
    for cells in raw_rows[1:]:
        bank_id = _clean_id(cells.get(header_map["bank_id"], ""))
        permco = _clean_id(cells.get(header_map["permco"], ""))
        permno = _clean_id(cells.get(header_map["permno"], ""))
        ticker = cells.get(header_map["ticker"], "").strip().upper()
        if not any((bank_id, permco, permno, ticker)):
            continue
        rows.append(BankInputRow(bank_id=bank_id, permco=permco, permno=permno, ticker=ticker))
    return rows


_VALID_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.-]{0,6}$")
_NAME_PUNCT_RE = re.compile(r"[^A-Z0-9 ]+")
_NAME_SPACE_RE = re.compile(r"\s+")
_NAME_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("NATIONAL ASSOCIATION", "NA"),
    ("BANCORPORATION", "BANCORP"),
    ("CORPORATION", "CORP"),
    ("INCORPORATED", "INC"),
    ("COMPANY", "CO"),
)
_NAME_TRAILING_SUFFIXES: frozenset[str] = frozenset(
    {"CORP", "INC", "CO", "LTD", "LLC", "LP", "PLC", "NA"}
)


def normalize_bank_name(name: str | None) -> str:
    """Normalize a bank legal name for deterministic bank-SIC matching."""
    if not name:
        return ""
    cleaned = name.upper().replace("&", " AND ")
    cleaned = _NAME_PUNCT_RE.sub(" ", cleaned)
    cleaned = _NAME_SPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        return ""
    for src, dst in _NAME_REPLACEMENTS:
        cleaned = re.sub(rf"\b{src}\b", dst, cleaned)
    tokens = cleaned.split()
    while len(tokens) > 1 and tokens[-1] in _NAME_TRAILING_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def _load_link_csv(path: Path) -> tuple[
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
]:
    by_bank_id: dict[str, set[str]] = defaultdict(set)
    by_permco: dict[str, set[str]] = defaultdict(set)
    by_permno: dict[str, set[str]] = defaultdict(set)
    by_ticker: dict[str, set[str]] = defaultdict(set)
    name_by_bank_id: dict[str, set[str]] = defaultdict(set)
    name_by_permco: dict[str, set[str]] = defaultdict(set)
    name_by_permno: dict[str, set[str]] = defaultdict(set)

    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"Link CSV has no header: {path}")
        cols = {c.strip().lower(): c for c in reader.fieldnames}
        name_col = next(
            (cols[k] for k in ("name", "company_name", "conm", "entity_name") if k in cols),
            None,
        )
        if "cik" not in cols and name_col is None:
            raise ValueError(
                f"Link CSV must contain a 'cik' column or a name column (name/company_name/conm): {path}"
            )
        bank_id_col = next((cols[k] for k in ("bank_id", "entity", "rssd9001") if k in cols), None)
        permco_col = next((cols[k] for k in ("permco", "lpermco") if k in cols), None)
        permno_col = next((cols[k] for k in ("permno", "lpermno") if k in cols), None)
        ticker_col = cols.get("ticker")

        for row in reader:
            bank_id = _clean_id(row.get(bank_id_col)) if bank_id_col else ""
            permco = _clean_id(row.get(permco_col)) if permco_col else ""
            permno = _clean_id(row.get(permno_col)) if permno_col else ""
            ticker = (row.get(ticker_col) or "").strip().upper() if ticker_col else ""

            cik = _normalize_cik(row.get(cols["cik"])) if "cik" in cols else None
            if cik:
                if bank_id:
                    by_bank_id[bank_id].add(cik)
                if permco:
                    by_permco[permco].add(cik)
                if permno:
                    by_permno[permno].add(cik)
                if ticker:
                    by_ticker[ticker].add(cik)

            if name_col:
                norm_name = normalize_bank_name(row.get(name_col))
                if norm_name:
                    if bank_id:
                        name_by_bank_id[bank_id].add(norm_name)
                    if permco:
                        name_by_permco[permco].add(norm_name)
                    if permno:
                        name_by_permno[permno].add(norm_name)

    return (
        by_bank_id,
        by_permco,
        by_permno,
        by_ticker,
        name_by_bank_id,
        name_by_permco,
        name_by_permno,
    )


def _load_manual_overrides(path: Path) -> tuple[dict[str, str], dict[str, str]]:
    by_bank_id: dict[str, str] = {}
    by_ticker: dict[str, str] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"Manual overrides CSV has no header: {path}")
        cols = {c.strip().lower(): c for c in reader.fieldnames}
        if "cik" not in cols:
            raise ValueError(f"Manual overrides CSV must contain a 'cik' column: {path}")
        for row_num, row in enumerate(reader, start=2):
            raw_cik = (row.get(cols["cik"]) or "").strip()
            cik = _normalize_cik(raw_cik)
            if not cik:
                raise ValueError(f"Invalid CIK '{raw_cik}' on line {row_num} of {path}")
            if "bank_id" in cols and (val := _clean_id(row.get(cols["bank_id"]))):
                by_bank_id[val] = cik
            if "ticker" in cols and (val := (row.get(cols["ticker"]) or "").strip().upper()):
                by_ticker[val] = cik
    return by_bank_id, by_ticker


def _load_sec_tickers_json(path: Path) -> dict[str, set[str]]:
    """Support SEC company_tickers.json and company_tickers_exchange.json formats."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    by_ticker: dict[str, set[str]] = defaultdict(set)

    if isinstance(payload, dict) and "fields" in payload and "data" in payload:
        fields = [str(f).lower() for f in payload["fields"]]
        cik_idx = fields.index("cik")
        ticker_idx = fields.index("ticker")
        for record in payload["data"]:
            cik = _normalize_cik(str(record[cik_idx]))
            ticker = str(record[ticker_idx] or "").strip().upper()
            if cik and ticker:
                by_ticker[ticker].add(cik)
    elif isinstance(payload, dict):
        for record in payload.values():
            if not isinstance(record, dict):
                continue
            cik = _normalize_cik(str(record.get("cik_str", record.get("cik", ""))))
            ticker = str(record.get("ticker") or "").strip().upper()
            if cik and ticker:
                by_ticker[ticker].add(cik)
    else:
        raise ValueError(f"Unrecognized SEC tickers JSON format: {path}")

    return by_ticker


def build_bank_crosswalk(
    *,
    bank_xlsx: Path,
    sec_repo: SecReadOnlyRepository,
    output_dir: Path,
    extended_bank_sic_codes: Sequence[str],
    cik_link_csv: Path | None = None,
    sec_tickers_json: Path | None = None,
    manual_overrides_csv: Path | None = None,
) -> dict[str, Any]:
    """Build audited Bank_Ticker.xlsx -> SEC CIK crosswalk with bank-SIC ticker guard."""
    rows_in = read_bank_ticker_xlsx(bank_xlsx)
    sec_info = sec_repo.bank_sics_by_cik()
    allowed_sics = {str(s).strip().zfill(4) for s in extended_bank_sic_codes if str(s).strip()}

    # Precompute cross-permco ticker reuse so recycled bank tickers never mismatch silently.
    ticker_permcos: dict[str, set[str]] = defaultdict(set)
    for r in rows_in:
        if r.ticker and _VALID_TICKER_RE.match(r.ticker) and r.permco:
            ticker_permcos[r.ticker].add(r.permco)
    shared_bank_tickers = {t for t, ps in ticker_permcos.items() if len(ps) > 1}

    # Index normalized legal names of bank-SIC SEC registrants for optional name matching.
    bank_ciks_by_name: dict[str, set[str]] = defaultdict(set)
    for cik, (comp_name, sics) in sec_info.items():
        if comp_name and sics and not sics.isdisjoint(allowed_sics):
            norm = normalize_bank_name(comp_name)
            if norm:
                bank_ciks_by_name[norm].add(cik)

    override_bank, override_ticker = (
        _load_manual_overrides(manual_overrides_csv) if manual_overrides_csv else ({}, {})
    )
    if cik_link_csv:
        (
            link_bank,
            link_permco,
            link_permno,
            link_ticker,
            name_bank,
            name_permco,
            name_permno,
        ) = _load_link_csv(cik_link_csv)
    else:
        link_bank, link_permco, link_permno, link_ticker = {}, {}, {}, {}
        name_bank, name_permco, name_permno = {}, {}, {}
    sec_tickers = _load_sec_tickers_json(sec_tickers_json) if sec_tickers_json else {}

    def _describe_cik(cik: str) -> tuple[str | None, str | None, set[str]]:
        name, sics = sec_info.get(cik, (None, set()))
        sic_str = ",".join(sorted(sics)) if sics else None
        return name, sic_str, sics

    crosswalk_rows: list[CrosswalkRow] = []
    source_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    bank_to_ciks: dict[str, set[str]] = defaultdict(set)
    cik_to_banks: dict[str, set[str]] = defaultdict(set)
    invalid_ticker_rows: list[dict[str, str]] = []

    for item in rows_in:
        matched_cik: str | None = None
        match_source = "unmatched"
        status = "UNMATCHED"
        note = ""
        ticker_valid = bool(item.ticker and _VALID_TICKER_RE.match(item.ticker))
        ticker_is_shared = item.ticker in shared_bank_tickers

        # 1. Manual override (highest precedence)
        if item.bank_id in override_bank:
            matched_cik = override_bank[item.bank_id]
            match_source = "manual_override_bank_id"
            status = "MATCHED"
        elif ticker_valid and not ticker_is_shared and item.ticker in override_ticker:
            matched_cik = override_ticker[item.ticker]
            match_source = "manual_override_ticker"
            status = "MATCHED"
        else:
            # 2a. Structured link file by unique bank/security identifiers (safe even if ticker is bad/shared)
            for source_name, mapping, key in (
                ("cik_link_bank_id", link_bank, item.bank_id),
                ("cik_link_permco", link_permco, item.permco),
                ("cik_link_permno", link_permno, item.permno),
            ):
                if not key:
                    continue
                candidates = mapping.get(key)
                if not candidates:
                    continue
                if len(candidates) == 1:
                    matched_cik = next(iter(candidates))
                    match_source = source_name
                    status = "MATCHED"
                    break
                match_source = source_name
                status = "AMBIGUOUS_LINK"
                note = f"candidate_ciks={','.join(sorted(candidates))}"
                break

            # 2b. Optional bank-SIC normalized legal name matching (e.g. NY Fed CRSP-FRB Link CSV)
            if status == "UNMATCHED":
                cand_names: set[str] = set()
                for n_map, key in (
                    (name_bank, item.bank_id),
                    (name_permco, item.permco),
                    (name_permno, item.permno),
                ):
                    if key and key in n_map:
                        cand_names.update(n_map[key])
                if cand_names:
                    name_ciks: set[str] = set()
                    for norm_name in cand_names:
                        name_ciks.update(bank_ciks_by_name.get(norm_name, set()))
                    if len(name_ciks) == 1:
                        matched_cik = next(iter(name_ciks))
                        match_source = "bank_sic_name_match"
                        status = "MATCHED"
                    elif len(name_ciks) > 1:
                        match_source = "bank_sic_name_match"
                        status = "AMBIGUOUS_NAME_MATCH"
                        note = f"name_candidates={','.join(sorted(name_ciks))}"

            # 2c. Ticker anomaly guards before any ticker-only fallback
            if status == "UNMATCHED" and item.ticker:
                if not ticker_valid:
                    status = "INVALID_TICKER"
                    note = "non_alphabetic_or_invalid_ticker"
                    invalid_ticker_rows.append(
                        {"BANK_ID": item.bank_id, "permco": item.permco, "ticker": item.ticker}
                    )
                elif ticker_is_shared:
                    status = "AMBIGUOUS_SHARED_BANK_TICKER"
                    note = f"ticker_shared_across_permcos={','.join(sorted(ticker_permcos[item.ticker]))}"

            # 2d. Structured link file ticker match (only when ticker is valid and unshared)
            if status == "UNMATCHED" and ticker_valid and not ticker_is_shared:
                candidates = link_ticker.get(item.ticker)
                if candidates:
                    if len(candidates) == 1:
                        cand = next(iter(candidates))
                        _, _, sics = _describe_cik(cand)
                        if sics and sics.isdisjoint(allowed_sics):
                            match_source = "cik_link_ticker"
                            status = "REJECTED_NON_BANK_SIC"
                            note = f"rejected_cik={cand}; sics={','.join(sorted(sics))}"
                        else:
                            matched_cik = cand
                            match_source = "cik_link_ticker"
                            status = "MATCHED"
                    else:
                        match_source = "cik_link_ticker"
                        status = "AMBIGUOUS_LINK"
                        note = f"candidate_ciks={','.join(sorted(candidates))}"

        # 3. Fallback: SEC ticker JSON with strict bank-SIC verification (prevents ticker reuse).
        if (
            status == "UNMATCHED"
            and ticker_valid
            and not ticker_is_shared
            and item.ticker in sec_tickers
        ):
            candidates = sorted(sec_tickers[item.ticker])
            bank_candidates: list[str] = []
            rejected_notes: list[str] = []
            no_sic_candidates: list[str] = []
            for cand in candidates:
                _, _, sics = _describe_cik(cand)
                if not sics:
                    no_sic_candidates.append(cand)
                elif not sics.isdisjoint(allowed_sics):
                    bank_candidates.append(cand)
                else:
                    rejected_notes.append(f"{cand}:sics={','.join(sorted(sics))}")
            if len(bank_candidates) == 1:
                matched_cik = bank_candidates[0]
                match_source = "sec_ticker_verified_bank_sic"
                status = "MATCHED"
                if rejected_notes:
                    note = f"ignored_non_bank={';'.join(rejected_notes)}"
            elif len(bank_candidates) > 1:
                match_source = "sec_ticker_verified_bank_sic"
                status = "AMBIGUOUS_MULTIPLE_BANK_CIKS"
                note = f"bank_candidates={','.join(bank_candidates)}"
            elif rejected_notes:
                match_source = "sec_ticker_json"
                status = "REJECTED_NON_BANK_SIC"
                note = f"rejected={';'.join(rejected_notes)}"
            elif no_sic_candidates:
                match_source = "sec_ticker_json"
                status = "UNVERIFIED_NO_SIC"
                note = f"no_sic_candidates={','.join(no_sic_candidates)}"

        company_name: str | None = None
        sic_str: str | None = None
        if matched_cik:
            company_name, sic_str, sics = _describe_cik(matched_cik)
            if matched_cik not in sec_info:
                note = f"{note}; cik_not_in_sec_metadata".strip("; ")
            elif sics and sics.isdisjoint(allowed_sics) and match_source.startswith("manual_override"):
                note = f"{note}; manual_override_non_bank_sic={sic_str}".strip("; ")
            if item.bank_id:
                bank_to_ciks[item.bank_id].add(matched_cik)
                cik_to_banks[matched_cik].add(item.bank_id)

        source_counts[match_source] += 1
        status_counts[status] += 1
        crosswalk_rows.append(
            CrosswalkRow(
                bank_id=item.bank_id,
                permco=item.permco,
                permno=item.permno,
                ticker=item.ticker,
                cik=matched_cik,
                company_name=company_name,
                sic=sic_str,
                match_source=match_source,
                status=status,
                note=note,
            )
        )

    def _to_dict(r: CrosswalkRow) -> dict[str, str]:
        return {
            "BANK_ID": r.bank_id,
            "permco": r.permco,
            "permno": r.permno,
            "ticker": r.ticker,
            "cik": r.cik or "",
            "company_name": r.company_name or "",
            "sic": r.sic or "",
            "match_source": r.match_source,
            "status": r.status,
            "note": r.note,
        }

    output_dir.mkdir(parents=True, exist_ok=True)
    write_csv_atomic(
        output_dir / "bank_cik_crosswalk.csv",
        CROSSWALK_FIELDS,
        [_to_dict(r) for r in crosswalk_rows],
    )
    write_csv_atomic(
        output_dir / "bank_unmatched.csv",
        CROSSWALK_FIELDS,
        [_to_dict(r) for r in crosswalk_rows if r.status != "MATCHED"],
    )
    unique_ciks = sorted({r.cik for r in crosswalk_rows if r.cik})
    write_csv_atomic(
        output_dir / "bank_ciks.csv",
        ("cik",),
        [{"cik": cik} for cik in unique_ciks],
    )

    unique_bank_ids = {r.bank_id for r in rows_in if r.bank_id}
    matched_bank_ids = set(bank_to_ciks.keys())
    multi_cik_banks = {bid: sorted(cs) for bid, cs in bank_to_ciks.items() if len(cs) > 1}
    shared_ciks = {cik: sorted(bs) for cik, bs in cik_to_banks.items() if len(bs) > 1}

    summary: dict[str, Any] = {
        "input_rows": len(rows_in),
        "unique_bank_ids": len(unique_bank_ids),
        "matched_unique_bank_ids": len(matched_bank_ids),
        "unmatched_unique_bank_ids": len(unique_bank_ids - matched_bank_ids),
        "unique_resolved_ciks": len(unique_ciks),
        "status_counts": dict(sorted(status_counts.items())),
        "match_source_counts": dict(sorted(source_counts.items())),
        "multi_cik_bank_ids": multi_cik_banks,
        "shared_ciks_across_bank_ids": shared_ciks,
        "shared_bank_tickers": {
            t: sorted(ticker_permcos[t]) for t in sorted(shared_bank_tickers)
        },
        "invalid_ticker_rows": invalid_ticker_rows,
    }
    write_json_atomic(output_dir / "crosswalk_summary.json", summary)
    return summary
