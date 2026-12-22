from __future__ import annotations

import csv
import hashlib
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any


class LockHeldError(RuntimeError):
    """Raised when another ai-measure process already holds the workspace lock."""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write(path: Path, writer_fn: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.part")
    try:
        with tmp_path.open("w", encoding="utf-8", newline="") as handle:
            writer_fn(handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return path


def write_text_atomic(path: Path, text: str) -> Path:
    return _atomic_write(path, lambda handle: handle.write(text))


def write_json_atomic(path: Path, payload: Any) -> Path:
    def _write(handle: Any) -> None:
        json.dump(payload, handle, indent=2, ensure_ascii=False, default=str)
        handle.write("\n")

    return _atomic_write(path, _write)


def write_jsonl_atomic(path: Path, records: Iterable[Mapping[str, Any]]) -> Path:
    def _write(handle: Any) -> None:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False, default=str))
            handle.write("\n")

    return _atomic_write(path, _write)


def write_csv_atomic(
    path: Path,
    fieldnames: Sequence[str],
    rows: Iterable[Mapping[str, Any]],
) -> Path:
    def _write(handle: Any) -> None:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)

    return _atomic_write(path, _write)


def load_cik_file(path: Path) -> set[str]:
    """Load and zero-pad 10-digit CIKs from a CSV with a `cik` column."""
    if not path.exists():
        raise FileNotFoundError(f"CIK file does not exist: {path}")
    ciks: set[str] = set()
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError(f"CIK CSV has no header: {path}")
        lower_map = {name.strip().lower(): name for name in reader.fieldnames}
        if "cik" not in lower_map:
            raise ValueError(f"CIK CSV must contain a 'cik' column: {path}")
        col = lower_map["cik"]
        for row_num, row in enumerate(reader, start=2):
            raw = (row.get(col) or "").strip()
            if not raw:
                continue
            digits = raw.removesuffix(".0")
            if not digits.isdigit() or len(digits) > 10:
                raise ValueError(f"Invalid CIK '{raw}' on line {row_num} of {path}")
            ciks.add(digits.zfill(10))
    return ciks


class ProcessLock:
    """Cross-platform advisory file lock preventing concurrent SQLite writers."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._handle: Any = None

    def __enter__(self) -> ProcessLock:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.lock_path.open("a+b")
        try:
            handle.seek(0)
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise LockHeldError(
                        f"Another ai-measure process holds {self.lock_path}"
                    ) from exc
            else:
                import fcntl

                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise LockHeldError(
                        f"Another ai-measure process holds {self.lock_path}"
                    ) from exc
            handle.seek(0)
            handle.truncate()
            handle.write(f"{os.getpid()}\n".encode("ascii"))
            handle.flush()
            self._handle = handle
            return self
        except BaseException:
            handle.close()
            raise

    def __exit__(self, *_: object) -> None:
        if self._handle is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None
