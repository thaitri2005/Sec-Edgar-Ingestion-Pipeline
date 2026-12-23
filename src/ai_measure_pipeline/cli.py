from __future__ import annotations

import argparse
import json
import signal
import sys
from pathlib import Path

from ai_measure_pipeline.aggregator import AggregateService, IncompleteClassificationError
from ai_measure_pipeline.classifier import ClassificationAborted, ClassificationService
from ai_measure_pipeline.config import AiMeasureConfig, ConfigurationError, load_config
from ai_measure_pipeline.crosswalk import build_bank_crosswalk
from ai_measure_pipeline.database import AiMeasureStore, SecReadOnlyRepository
from ai_measure_pipeline.evaluation import export_gold_sample, score_gold_sample
from ai_measure_pipeline.io_utils import LockHeldError, load_cik_file
from ai_measure_pipeline.llm_server import VllmServerError, VllmServerManager
from ai_measure_pipeline.logging_config import configure_logging
from ai_measure_pipeline.reporting import generate_summary_report
from ai_measure_pipeline.scanner import ScanService, generate_audit_report


DEFAULT_CONFIG = Path("configs/ai_measure.yaml")


def _handle_termination(_signum: int, _frame: object) -> None:
    raise KeyboardInterrupt


def _add_sample_args(parser: argparse.ArgumentParser, *, required: bool) -> None:
    parser.add_argument(
        "--sample",
        choices=("banks", "sic-banks", "all"),
        required=required,
        help="Target sample: banks (crosswalk bank_ciks.csv), sic-banks (core bank SICs), or all",
    )
    parser.add_argument("--cik-file", type=Path, help="Explicit CSV containing a cik column")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ai-measure")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    sub = parser.add_subparsers(dest="command", required=True)

    cw = sub.add_parser("crosswalk", help="Build audited Bank_Ticker.xlsx -> SEC CIK crosswalk")
    cw.add_argument("--bank-xlsx", type=Path)
    cw.add_argument("--cik-link-csv", type=Path)
    cw.add_argument("--sec-tickers-json", type=Path)
    cw.add_argument("--manual-overrides-csv", type=Path)

    sc = sub.add_parser("scan", help="Stage 1: deterministic keyword scan over clean-v2 10-Ks")
    _add_sample_args(sc, required=False)
    sc.add_argument("--start-year", type=int)
    sc.add_argument("--end-year", type=int)
    sc.add_argument("--workers", type=int)
    sc.add_argument("--limit", type=int)
    sc.add_argument("--rescan", action="store_true")

    au = sub.add_parser("audit", help="Generate keyword hit audit & pre-2022 subcategory surge table")
    _add_sample_args(au, required=False)
    au.add_argument("--top-keywords", type=int, default=40)
    au.add_argument("--seed", type=int, default=42)

    srv = sub.add_parser("llm-server", help="Manage local vLLM Docker server (RTX 4080 SUPER)")
    srv.add_argument("action", choices=("start", "stop", "status"))
    srv.add_argument("--timeout", type=float, default=900.0)

    cl = sub.add_parser("classify", help="Stage 2: resumable zero-leakage LLM classification")
    _add_sample_args(cl, required=False)
    cl.add_argument("--prompt-version", type=str)
    cl.add_argument("--workers", type=int)
    cl.add_argument("--limit", type=int)
    cl.add_argument("--retry-failed", action="store_true")

    ev = sub.add_parser("eval-gold", help="Optional gold-set export or scoring")
    _add_sample_args(ev, required=False)
    ev_mode = ev.add_mutually_exclusive_group(required=True)
    ev_mode.add_argument("--export-sample", type=int, metavar="N")
    ev_mode.add_argument("--score", type=Path, metavar="LABELED_CSV")
    ev.add_argument("--seed", type=int, default=42)
    ev.add_argument("--prompt-version", type=str)

    ag = sub.add_parser("aggregate", help="Stage 3: build CIK-year and bank-year regression panels")
    _add_sample_args(ag, required=False)
    ag.add_argument("--prompt-version", type=str)
    ag.add_argument("--allow-incomplete", action="store_true")

    st = sub.add_parser("stats", help="Show scan and classification checkpoint counts")
    st.add_argument("--prompt-version", type=str)
    st.add_argument("--json", action="store_true", dest="as_json")

    rp = sub.add_parser("report", help="Generate descriptive charts (SVG), tables (CSV/MD/TeX), and HTML report")
    rp.add_argument("--banks-csv", type=Path, help="Bank panel CSV (defaults to panel_banks_v2 or panel)")
    rp.add_argument("--all-csv", type=Path, help="Optional all-sector panel CSV for benchmark comparison")
    rp.add_argument("--output-dir", type=Path, help="Report output directory (defaults to <output_root>/report)")
    rp.add_argument("--start-year", type=int, default=2009)
    rp.add_argument("--end-year", type=int, default=2025)
    rp.add_argument("--top-n", type=int, default=15)

    return parser


def _resolve_sample_ciks(
    config: AiMeasureConfig,
    sample: str | None,
    cik_file: Path | None,
    *,
    default_all: bool = False,
) -> tuple[str, set[str] | None]:
    if cik_file is not None:
        return "cik-file", load_cik_file(cik_file)
    if sample is None:
        if default_all:
            return "all", None
        raise ConfigurationError("Specify --sample {banks,sic-banks,all} or --cik-file")
    if sample == "all":
        return "all", None
    if sample == "banks":
        bank_ciks_csv = config.paths.output_root / "crosswalk" / "bank_ciks.csv"
        if not bank_ciks_csv.exists():
            raise ConfigurationError(
                f"Crosswalk file not found: {bank_ciks_csv}. "
                "Run `ai-measure crosswalk` first (or use `--sample sic-banks`)."
            )
        ciks = load_cik_file(bank_ciks_csv)
        if not ciks:
            raise ConfigurationError(
                f"{bank_ciks_csv} contains zero resolved CIKs. "
                "Provide --cik-link-csv / --sec-tickers-json to `crosswalk`, "
                "or run with `--sample sic-banks`."
            )
        return "banks", ciks
    if sample == "sic-banks":
        with SecReadOnlyRepository(config.sec_metadata_db) as sec_repo:
            ciks = sec_repo.ciks_by_sic(config.scan.bank_sic_codes)
        return "sic-banks", ciks
    raise ConfigurationError(f"Unsupported sample mode: {sample}")


def main(argv: list[str] | None = None) -> int:
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_termination)

    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        config.paths.output_root.mkdir(parents=True, exist_ok=True)
        logger = configure_logging(config.paths.output_root, config.logging)

        if args.command == "crosswalk":
            with SecReadOnlyRepository(config.sec_metadata_db) as sec_repo:
                summary = build_bank_crosswalk(
                    bank_xlsx=args.bank_xlsx or config.paths.bank_xlsx,
                    sec_repo=sec_repo,
                    output_dir=config.paths.output_root / "crosswalk",
                    extended_bank_sic_codes=config.scan.extended_bank_sic_codes,
                    cik_link_csv=args.cik_link_csv or config.paths.cik_link_csv,
                    sec_tickers_json=args.sec_tickers_json or config.paths.sec_tickers_json,
                    manual_overrides_csv=args.manual_overrides_csv or config.paths.manual_overrides_csv,
                )
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "scan":
            sample_tag, ciks = _resolve_sample_ciks(config, args.sample, args.cik_file)
            result = ScanService(config, logger).run(
                sample_tag=sample_tag,
                ciks=ciks,
                start_year=args.start_year,
                end_year=args.end_year,
                workers=args.workers,
                limit=args.limit,
                rescan=args.rescan,
            )
            print(json.dumps(result, indent=2))
            return 0

        if args.command == "audit":
            _, ciks = _resolve_sample_ciks(config, args.sample, args.cik_file, default_all=True)
            with AiMeasureStore(config.measure_db_path) as store:
                store.initialize()
                summary = generate_audit_report(
                    store,
                    config.paths.keywords_csv,
                    config.paths.output_root / "scan",
                    top_keywords=args.top_keywords,
                    seed=args.seed,
                    ciks=ciks,
                )
            print(
                f"Audit complete: {summary['scanned_filings']:,} filings, "
                f"{summary['matched_sentences']:,} matched sentences, "
                f"{summary['active_keywords']:,} active keywords"
            )
            print("\nTop keywords:")
            for row in summary["top_keywords"][:15]:
                print(
                    f"  {row['keyword']:<28} tier={row['tier']} sub={row['subcategory']:<9} "
                    f"hits={row['total_hits']:>6} pre23={row['hits_pre_2023']:>5} "
                    f"23+={row['hits_2023_plus']:>5}"
                )
            print("\nShare of filings with >=1 raw AI hit by fiscal year:")
            for row in summary["subcategory_by_year"]:
                print(
                    f"  FY {row['fiscal_year']}: n={row['n_filings']:>4} "
                    f"any={row['pct_any_ai']:>5.1f}% | "
                    f"ML={row['pct_ml']:>4.1f}% GenAI={row['pct_genai']:>4.1f}% "
                    f"GeneralAI={row['pct_generalai']:>4.1f}% NLP={row['pct_nlp']:>4.1f}%"
                )
            return 0

        if args.command == "llm-server":
            manager = VllmServerManager(config.llm, logger)
            if args.action == "start":
                manager.start(timeout_seconds=args.timeout)
                print(f"LLM server ready at {config.llm.server_url}")
            elif args.action == "stop":
                manager.stop()
                print(f"Stopped {config.llm.container_name}")
            else:
                print(json.dumps(manager.status(), indent=2))
            return 0

        if args.command == "classify":
            _, ciks = _resolve_sample_ciks(config, args.sample, args.cik_file, default_all=True)
            result = ClassificationService(config, logger).run(
                ciks=ciks,
                prompt_version=args.prompt_version,
                workers=args.workers,
                limit=args.limit,
                retry_failed=args.retry_failed,
            )
            print(json.dumps(result, indent=2))
            return 0 if result["failed"] == 0 else 2

        if args.command == "eval-gold":
            gold_dir = config.paths.output_root / "gold"
            with AiMeasureStore(config.measure_db_path) as store:
                store.initialize()
                if args.export_sample is not None:
                    _, ciks = _resolve_sample_ciks(
                        config, args.sample, args.cik_file, default_all=True
                    )
                    out_path = gold_dir / f"gold_sample_{args.export_sample}.csv"
                    count = export_gold_sample(
                        store, out_path, n=args.export_sample, seed=args.seed, ciks=ciks
                    )
                    print(f"Exported {count} stratified sentences to {out_path}")
                else:
                    p_ver = args.prompt_version or config.llm.prompt_version
                    report = score_gold_sample(
                        store,
                        args.score,
                        model_id=config.llm.model_id,
                        prompt_version=p_ver,
                        output_json=gold_dir / "gold_eval_report.json",
                    )
                    print(json.dumps(report, indent=2))
            return 0

        if args.command == "aggregate":
            sample_label, ciks = _resolve_sample_ciks(
                config, args.sample, args.cik_file, default_all=True
            )
            manifest = AggregateService(config, logger).run(
                ciks=ciks,
                prompt_version=args.prompt_version,
                allow_incomplete=args.allow_incomplete,
                sample_label=sample_label,
            )
            print(json.dumps(manifest["summary"], indent=2))
            return 0

        if args.command == "stats":
            p_ver = args.prompt_version or config.llm.prompt_version
            with AiMeasureStore(config.measure_db_path) as store:
                store.initialize()
                info = store.stats(model_id=config.llm.model_id, prompt_version=p_ver)
            if args.as_json:
                print(json.dumps(info, indent=2))
            else:
                print(
                    f"Scanned filings: {info['scanned_filings']:,} "
                    f"({info['unique_ciks']:,} unique CIKs, "
                    f"FY {info['min_fiscal_year']}-{info['max_fiscal_year']})"
                )
                print(f"Matched sentences: {info['matched_sentences']:,}")
                cls = info["classification"]
                if cls:
                    print(
                        f"Classification [{cls['model_id']} / {cls['prompt_version']}]: "
                        f"success={cls['success']:,} (is_ai=1: {cls['is_ai_yes']:,}, "
                        f"is_ai=0: {cls['is_ai_no']:,}), "
                        f"failed={cls['failed']:,}, pending={cls['pending']:,}"
                    )
            return 0

        if args.command == "report":
            default_banks = config.paths.output_root / "panel_banks_v2" / "cik_ai_panel_2009_2026.csv"
            default_panel = config.paths.output_root / "panel" / "cik_ai_panel_2009_2026.csv"
            banks_csv = args.banks_csv or (default_banks if default_banks.exists() else default_panel)
            all_csv = args.all_csv or (default_panel if default_banks.exists() and default_panel.exists() else None)
            out_dir = args.output_dir or (config.paths.output_root / "report")
            summary = generate_summary_report(
                banks_csv=banks_csv,
                all_csv=all_csv,
                output_dir=out_dir,
                start_year=args.start_year,
                end_year=args.end_year,
                top_n=args.top_n,
            )
            print(json.dumps(summary, indent=2))
            return 0

        parser.error(f"Unknown command: {args.command}")
        return 2

    except KeyboardInterrupt:
        print("Interrupted. Progress is checkpointed; rerun the command to resume.", file=sys.stderr)
        return 130
    except (
        ConfigurationError,
        LockHeldError,
        VllmServerError,
        ClassificationAborted,
        IncompleteClassificationError,
        FileNotFoundError,
        ValueError,
    ) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"UNEXPECTED ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
