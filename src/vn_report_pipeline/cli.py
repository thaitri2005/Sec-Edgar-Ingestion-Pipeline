from __future__ import annotations

import argparse
import json
import shutil
import signal
import sys
from pathlib import Path

from vn_report_pipeline.catalog import CatalogService
from vn_report_pipeline.config import ConfigurationError, load_config
from vn_report_pipeline.downloader import DownloadService
from vn_report_pipeline.http_client import HttpClient
from vn_report_pipeline.logging_config import configure_logging
from vn_report_pipeline.metadata import MetadataRepository
from vn_report_pipeline.models import Stage
from vn_report_pipeline.operations import verify_run
from vn_report_pipeline.processing import ProcessingService
from vn_report_pipeline.quality import audit_run
from vn_report_pipeline.storage import LocalStorage


DEFAULT_CONFIG = Path("configs/vn_reports.yaml")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vn-reports")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest="command", required=True)
    catalog = sub.add_parser("catalog", help="Catalog the fixed Zenodo dataset")
    catalog.add_argument("--start-year", type=int)
    catalog.add_argument("--end-year", type=int)
    catalog.add_argument("--new-run", action="store_true")
    download = sub.add_parser(
        "download", help="Download archives and extract selected PDFs"
    )
    download.add_argument("--run-id", type=int, required=True)
    download.add_argument("--archive-name", help="Process one required archive only")
    for command, help_text in (
        ("extract", "Extract native page text"),
        ("ocr", "OCR low-quality pages"),
        ("normalize", "Create normalized document TXT"),
    ):
        stage = sub.add_parser(command, help=help_text)
        stage.add_argument("--run-id", type=int, required=True)
        stage.add_argument(
            "--limit", type=int, help="Process at most this many documents"
        )
    stats = sub.add_parser("stats", help="Show stage and coverage statistics")
    stats.add_argument("--run-id", type=int)
    stats.add_argument("--json", action="store_true", dest="as_json")
    verify = sub.add_parser("verify", help="Verify local artifacts against SQLite")
    verify.add_argument("--run-id", type=int)
    verify.add_argument("--full-checksum", action="store_true")
    verify.add_argument("--mark-failed", action="store_true")
    audit = sub.add_parser(
        "audit-quality", help="Classify normalized text as PASS, WARN, or EXCLUDE"
    )
    audit.add_argument("--run-id", type=int)
    audit.add_argument("--limit", type=int)
    retry = sub.add_parser("retry-failed", help="Reset and retry one failed stage")
    retry.add_argument("--run-id", type=int)
    retry.add_argument(
        "--stage", choices=[stage.value for stage in Stage], required=True
    )
    retry.add_argument("--limit", type=int)
    build = sub.add_parser(
        "build-text",
        help="Build v3 page text: native/transcoded where valid, layout-aware VLM OCR elsewhere",
    )
    build.add_argument("--run-id", type=int)
    build.add_argument("--limit", type=int, help="Process at most this many documents (pilot)")
    build.add_argument(
        "--retry-failed", action="store_true",
        help="Also retry documents that exhausted their attempts",
    )
    build.add_argument("--no-audit", action="store_true", help="Skip the closing quality audit")
    build.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    build.add_argument(
        "--renormalize", action="store_true",
        help="Rewrite built TXT files from page JSONL with current normalization, then exit",
    )
    build.add_argument(
        "--recheck", action="store_true",
        help="Re-test pages kept from text layers against current rules; rebuild failures",
    )
    build.add_argument(
        "--document-id", action="append", dest="document_ids",
        help="Process only this document (repeatable); for pilots and targeted reruns",
    )
    server = sub.add_parser("ocr-server", help="Manage the vLLM OCR server container")
    server.add_argument("action", choices=["start", "stop", "status"])
    reprocess = sub.add_parser(
        "reprocess",
        help="Reset a stage and its downstream stages to PENDING for new profiles",
    )
    reprocess.add_argument("--run-id", type=int)
    reprocess.add_argument(
        "--from-stage", choices=["extraction", "ocr", "normalization"], required=True
    )
    doctor = sub.add_parser(
        "doctor", help="Check Python, storage, PDF, and OCR prerequisites"
    )
    doctor.add_argument("--require-ocr", action="store_true")
    run = sub.add_parser("run", help="Run the complete historical pipeline")
    run.add_argument("--start-year", type=int)
    run.add_argument("--end-year", type=int)
    return parser


def _termination(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def _run_id(repository: MetadataRepository, value: int | None) -> int:
    return value if value is not None else repository.latest_run_id()


def _print_stats(stats: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(stats, indent=2, default=str))
        return
    summary = stats["summary"]
    print(f"Run: {summary['id']} ({summary['status']})")
    print(
        f"Years: {summary['start_year']}-{summary['end_year']} | Documents: {summary['documents']} | Tickers: {summary['tickers']}"
    )
    print(
        f"Downloaded: {summary['downloaded']} | Extracted: {summary['extracted']} | OCR: {summary['ocr_success']} | Normalized: {summary['normalized']} | Failed: {summary['failed']}"
    )
    print(f"Expected PDF bytes: {summary['expected_pdf_bytes']}")
    print("\nBy Stage:")
    for row in stats["by_stage"]:
        print(f"  {row['stage']}: status={row['status']}, documents={row['documents']}")
    print("\nBy Year:")
    for row in stats["by_year"]:
        print("  " + ", ".join(f"{key}={value}" for key, value in row.items()))


def _doctor(config) -> tuple[bool, list[str]]:
    messages = [f"Storage root: {config.storage.root_directory}"]
    try:
        import pymupdf

        messages.append(f"PyMuPDF: {pymupdf.__version__}")
    except ImportError:
        return False, messages + ["PyMuPDF: MISSING"]
    tessdata_ok = True
    if config.ocr.tessdata:
        messages.append(f"Tesseract language data: {config.ocr.tessdata}")
        for language in config.ocr.languages:
            if not (config.ocr.tessdata / f"{language}.traineddata").is_file():
                messages.append(f"OCR language missing: {language}")
                tessdata_ok = False
    else:
        messages.append("Tesseract language data: not configured")
        tessdata_ok = False
    executable = shutil.which("tesseract")
    messages.append(
        f"Standalone Tesseract: {executable}"
        if executable
        else "Standalone Tesseract: not installed (PyMuPDF integrated OCR will be used)"
    )
    return tessdata_ok, messages


def _supervise_build(args) -> int:
    """Run the build in a child process and restart it after a native crash.

    MuPDF, PDFium, and Tesseract can corrupt the heap on rare malformed pages
    (0xC0000374), which kills Python outright. The worker counts attempts
    before work starts and re-runs crash suspects alone, so restarting is safe
    and the faulty document ends FAILED after its attempts.
    """
    import subprocess
    import time

    command = [sys.executable, "-m", "vn_report_pipeline", "--config", str(args.config),
               "build-text", "--worker"]
    if args.run_id is not None:
        command += ["--run-id", str(args.run_id)]
    if args.limit is not None:
        command += ["--limit", str(args.limit)]
    if args.no_audit:
        command.append("--no-audit")
    # --recheck is repeated after a crash (it is idempotent: requeued documents
    # are no longer SUCCESS); --retry-failed only on the first start.
    if args.recheck:
        command.append("--recheck")
    first_extra: list[str] = []
    for document_id in args.document_ids or []:
        command += ["--document-id", document_id]
    first = command + first_extra + (["--retry-failed"] if args.retry_failed else [])
    crashes = 0
    while True:
        worker = subprocess.Popen(first if crashes == 0 else command)
        try:
            code = worker.wait()
        except KeyboardInterrupt:
            # The worker received the same Ctrl+C; give it time to return its
            # in-flight documents to PENDING instead of killing it at once.
            try:
                worker.wait(timeout=120)
            except subprocess.TimeoutExpired:
                worker.kill()
            return 130
        if code in {0, 1, 2, 130}:
            return code
        crashes += 1
        print(f"build-text worker crashed (exit code {code & 0xFFFFFFFF:#010x}); "
              f"restart {crashes}", file=sys.stderr, flush=True)
        if crashes > 100:
            print("STOPPED: too many crashes; inspect the log", file=sys.stderr)
            return 1
        time.sleep(15)


def _build_text(config, repository, storage, args) -> int:
    from vn_report_pipeline.textbuild import BuildAborted, TextBuildService

    run_id = _run_id(repository, args.run_id)
    vlm = config.vlm_ocr
    service = TextBuildService(config, repository, storage)
    if args.recheck:
        queued = service.recheck(run_id, args.document_ids)
        print(f"Recheck queued {queued} documents for rebuilding", flush=True)
    try:
        good, bad = service.run(run_id, limit=args.limit, retry_failed=args.retry_failed,
                                document_ids=args.document_ids)
    except BuildAborted as error:
        print(f"STOPPED: {error}\nRerun the same command to resume.", file=sys.stderr)
        return 2
    finally:
        service.close()
    counts = repository.text_build_counts(run_id, vlm.profile, vlm.max_attempts)
    print(
        f"This session: {good} documents built, {bad} failed attempts.\n"
        f"Run {run_id} {vlm.profile}: {counts['successful']}/{counts['documents']} documents built, "
        f"{counts['pending']} pending, {counts['failed_retryable']} failed with retries left, "
        f"{counts['failed_final']} failed permanently; "
        f"{counts['ocr_pages']:,} of {counts['pages']:,} pages OCR'd."
    )
    for failure in repository.text_build_failures(run_id, vlm.profile)[:20]:
        print(f"  FAILED {failure['document_id']} (attempts {failure['attempts']}): "
              f"{failure['last_error']}")
    complete = counts["pending"] == 0 and counts["failed_retryable"] == 0
    if complete and not args.no_audit and args.limit is None and not args.document_ids:
        summary = audit_run(config, repository, storage, run_id, text_profile=vlm.profile)
        print(f"Quality audit: PASS {summary.passed}, WARN {summary.warned}, "
              f"EXCLUDE {summary.excluded}; report {summary.report_path}")
    if not complete:
        print("Work remains; rerun the same command to continue.")
    return 0 if complete and counts["failed_final"] == 0 else 2


def main(argv: list[str] | None = None) -> int:
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _termination)
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        storage = LocalStorage(config.storage.root_directory)
        storage.ensure_layout()
        configure_logging(config.storage.root_directory, config.logging)
        if args.command == "doctor":
            ocr_ok, messages = _doctor(config)
            for message in messages:
                print(message)
            return 0 if ocr_ok or not args.require_ocr else 2
        client = HttpClient(config.download)
        with MetadataRepository(config.database_path) as repository:
            repository.initialize()
            catalog = CatalogService(config, repository, storage, client)
            download = DownloadService(config, repository, storage, client)
            processing = ProcessingService(config, repository, storage)
            if args.command == "catalog":
                run_id, count, resumed = catalog.catalog(
                    args.start_year, args.end_year, args.new_run
                )
                print(f"Run ID: {run_id} | Documents: {count} | Resumed: {resumed}")
                return 0
            if args.command == "stats":
                _print_stats(
                    repository.stats(_run_id(repository, args.run_id)), args.as_json
                )
                return 0
            if args.command == "verify":
                run_id = _run_id(repository, args.run_id)
                valid, total, issues = verify_run(
                    repository,
                    storage,
                    run_id,
                    args.full_checksum,
                    args.mark_failed,
                    config.logging.progress_every,
                )
                print(
                    f"Run {run_id}: {valid}/{total} documents are free of artifact inconsistencies"
                )
                for issue in issues:
                    print(f"ERROR {issue.document_id} {issue.kind}: {issue.reason}")
                return 0 if not issues else 2
            if args.command == "audit-quality":
                run_id = _run_id(repository, args.run_id)
                summary = audit_run(
                    config, repository, storage, run_id, args.limit
                )
                print(
                    f"Audited {summary.audited}: PASS {summary.passed}, "
                    f"WARN {summary.warned}, EXCLUDE {summary.excluded}"
                )
                print(f"Report: {summary.report_path}")
                return 0
            if args.command == "download":
                good, bad = download.run(args.run_id, args.archive_name)
            elif args.command == "extract":
                good, bad = processing.extract(args.run_id, args.limit)
            elif args.command == "ocr":
                good, bad = processing.ocr(args.run_id, args.limit)
            elif args.command == "normalize":
                good, bad = processing.normalize(args.run_id, args.limit)
                repository.finish_run(args.run_id)
            elif args.command == "retry-failed":
                run_id = _run_id(repository, args.run_id)
                stage = Stage(args.stage)
                reset = repository.reset_failed(run_id, stage)
                print(f"Reset {reset} documents for {stage.value}")
                if stage == Stage.DOWNLOAD:
                    good, bad = download.run(run_id)
                elif stage == Stage.EXTRACTION:
                    good, bad = processing.extract(run_id, args.limit)
                elif stage == Stage.OCR:
                    good, bad = processing.ocr(run_id, args.limit)
                else:
                    good, bad = processing.normalize(run_id, args.limit)
                    repository.finish_run(run_id)
            elif args.command == "ocr-server":
                from vn_report_pipeline.textbuild import OcrServer

                server = OcrServer(config.vlm_ocr)
                if args.action == "start":
                    server.ensure_running()
                    print(f"OCR server ready at {config.vlm_ocr.server_url}")
                elif args.action == "stop":
                    server.stop()
                    print("OCR server stopped")
                else:
                    healthy = server.healthy()
                    print(f"OCR server {'ready' if healthy else 'not running'} at "
                          f"{config.vlm_ocr.server_url}")
                    return 0 if healthy else 2
                return 0
            elif args.command == "build-text":
                if args.renormalize:
                    from vn_report_pipeline.textbuild import TextBuildService

                    run_id = _run_id(repository, args.run_id)
                    count = TextBuildService(config, repository, storage).renormalize(run_id)
                    summary = audit_run(config, repository, storage, run_id,
                                        text_profile=config.vlm_ocr.profile)
                    print(f"Renormalized {count} documents; audit PASS {summary.passed}, "
                          f"WARN {summary.warned}, EXCLUDE {summary.excluded}")
                    return 0
                if not args.worker:
                    return _supervise_build(args)
                return _build_text(config, repository, storage, args)
            elif args.command == "reprocess":
                run_id = _run_id(repository, args.run_id)
                reset = repository.reset_for_reprocessing(run_id, Stage(args.from_stage))
                print(
                    f"Reset {reset} documents from {args.from_stage}; run the "
                    "remaining stages to produce artifacts for the configured profiles"
                )
                return 0
            elif args.command == "run":
                run_id, _, _ = catalog.catalog(args.start_year, args.end_year)
                good, bad = download.run(run_id)
                if bad == 0:
                    e_good, e_bad = processing.extract(run_id)
                    o_good, o_bad = processing.ocr(run_id)
                    n_good, n_bad = processing.normalize(run_id)
                    good += e_good + o_good + n_good
                    bad += e_bad + o_bad + n_bad
                repository.finish_run(run_id)
            else:
                raise AssertionError(args.command)
            print(f"Completed: {good} successful, {bad} failed")
            return 0 if bad == 0 else 2
    except KeyboardInterrupt:
        return 130
    except (ConfigurationError, ValueError) as error:
        parser.error(str(error))
    except Exception as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 1
