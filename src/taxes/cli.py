#!/usr/bin/env python3
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from pathlib import Path

import polars as pl
from loguru import logger

from taxes.elster_export import generate_markdown, render_pdf
from taxes.presenter import build_details_view, build_results_view
from taxes.reporting import export_details
from taxes.result import Result
from taxes.service import TaxConfig, calculate_taxes


def parse_args() -> Namespace:
    parser = ArgumentParser(description="Steuerauswertung für Swissquote-Transaktionen", allow_abbrev=False)
    parser.add_argument("csv_file", type=Path, help="Swissquote-Standardexport (CSV)")
    parser.add_argument("--tax-year", type=int, help="Steuerjahr bei mehrjähriger Transaktionshistorie")
    parser.add_argument("--output", type=Path, metavar="ORDNER", help="ELSTER-Bericht und Detail-CSV hier speichern")
    parser.add_argument("--round", action="store_true", help="Ergebnisse auf ganze Euro runden")
    parser.add_argument("--no-details", action="store_true", help="Details in der Konsole ausblenden")
    args = parser.parse_args()
    if args.output:
        if args.output.exists() and not args.output.is_dir():
            parser.error("--output erwartet ein Verzeichnis")
        details = args.output / "details.csv"
        if details.exists() and args.csv_file.exists() and details.samefile(args.csv_file):
            parser.error("Die Detail-CSV würde die Eingabedatei überschreiben")
    return args


def _print_cli_output(result: Result, *, round_amount: bool) -> None:
    view = build_results_view(result, round_amount=round_amount)
    for form, metrics in (("Anlage KAP", view.kap), ("Anlage KAP-INV", view.kap_inv)):
        for metric in metrics:
            logger.info(f"{form} ({metric.label}): {metric.value}")
    if result.stock_sales.transactions.is_empty():
        logger.info("Keine Eintragung für Aktienverkäufe (keine Verkaufstransaktionen).")
    logger.info("Aufschlüsselung")
    for metric in view.breakdown:
        logger.info(f"   {metric.label}: {metric.value}")
    for country, amount in view.country_breakdown:
        logger.info(f"   Anrechenbare Quellensteuer {country}: {amount}")
    for note in view.notes:
        logger.info(note)
    if view.unclassified_note:
        logger.warning(view.unclassified_note)


def _print_cli_details(result: Result, *, round_amount: bool) -> None:
    with pl.Config(
        tbl_rows=-1,
        tbl_cols=-1,
        fmt_str_lengths=100,
        tbl_hide_column_data_types=True,
        tbl_hide_dtype_separator=True,
        tbl_hide_dataframe_shape=True,
    ):
        for detail in build_details_view(result, round_amount=round_amount):
            logger.info(f"\n--- Details {detail.title} ---")
            if detail.transactions.is_empty():
                logger.info("Keine Einträge")
            else:
                logger.info("\n{}", detail.transactions)
                logger.info(detail.total)


def main(*, pdf_renderer: Callable[[str], bytes] | None = None) -> None:
    """Evaluate Swissquote transaction CSV for German tax declarations (Anlage KAP / KAP-INV)."""
    logger.remove()
    logger.add(sys.stdout, format="<level>{level: <8}</level> | {message}", level="INFO")
    args = parse_args()

    try:
        config = TaxConfig(csv_file=args.csv_file, tax_year=args.tax_year)
        result = calculate_taxes(config)
    except ValueError as error:
        raise SystemExit(str(error)) from error

    _print_cli_output(result, round_amount=args.round)

    if not args.no_details:
        _print_cli_details(result, round_amount=args.round)

    markdown = generate_markdown(result, round_amount=args.round)
    output = args.output or Path()
    output.mkdir(parents=True, exist_ok=True)
    md_path = output / "tax_summary_elster.md"
    md_path.write_text(markdown, encoding="utf-8")
    logger.info(f"ELSTER mapping exported to {md_path}")
    pdf_path = md_path.with_suffix(".pdf")
    pdf_path.write_bytes(render_pdf(markdown, pdf_renderer=pdf_renderer))
    logger.info(f"ELSTER mapping PDF exported to {pdf_path}")
    if args.output:
        details_path = args.output / "details.csv"
        export_details(result, details_path)
        logger.info(f"\nDetails nach '{details_path}' exportiert")


if __name__ == "__main__":
    main()
