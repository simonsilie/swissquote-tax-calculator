#!/usr/bin/env python3
import sys
from argparse import ArgumentParser, Namespace
from collections.abc import Callable
from pathlib import Path

from loguru import logger

from taxes import columns
from taxes.elster_forms import KAP_LINES, line_label
from taxes.presenter import DETAIL_COLUMNS, SALE_COLUMNS, export_summary
from taxes.reporting import (
    export_details,
    format_amount,
    print_section,
)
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


def _print_cli_output(result: Result) -> None:
    rt = result
    wts = rt.withholding_tax_summary
    kap = KAP_LINES.get(rt.tax_year)
    logger.info("1. Dividenden (Bruttoerträge vor Quellensteuer):")
    logger.info(
        f"   Anlage KAP ({line_label(kap.domestic_income if kap else None, 'Inländische Kapitalerträge ohne inländischen Steuerabzug')}): "
        f"{format_amount(rt.dividends.total_domestic_shares_without_tax, rt.config.round_amount)}"
    )
    if rt.dividends.total_domestic_shares_with_tax:
        taxed_label = line_label(
            kap.income_with_domestic_tax if kap else None, "Kapitalerträge mit inländischem Steuerabzug"
        )
        logger.info(
            f"   Anlage KAP ({taxed_label}): "
            f"{format_amount(rt.dividends.total_domestic_shares_with_tax, rt.config.round_amount)}"
        )
    if rt.dividends.total_domestic_shares_unresolved:
        logger.info(
            "   Dividenden mit ungeklärter Steuerzuordnung: "
            f"{format_amount(rt.dividends.total_domestic_shares_unresolved, rt.config.round_amount)}"
        )
    logger.info(
        "   Anlage KAP (Ausländische Dividenden): "
        f"{format_amount(rt.dividends.total_foreign_shares, rt.config.round_amount)}"
    )
    logger.info(
        "   Anlage KAP-INV (Investmentfonds-/ETF-Ausschüttungen): "
        f"{format_amount(rt.dividends.total_funds, rt.config.round_amount)}"
    )
    zinsen_text = f"2. Anlage KAP (Ausländische Zinsen):   {format_amount(rt.interest.total, rt.config.round_amount)}"
    logger.info(zinsen_text)
    if columns.WITHHOLDING_TAX_EUR in rt.df.columns or not rt.withholding_tax_transactions.is_empty():
        logger.info(
            f"3. Anlage KAP ({line_label(kap.foreign_tax if kap else None, 'Anrechenbare ausländische Steuern')}): "
            f"{format_amount(wts.foreign_creditable, rt.config.round_amount)}"
        )
        for country, amount in wts.foreign_creditable_by_country:
            logger.info(f"   {country}: {format_amount(amount, rt.config.round_amount)}")
        logger.info(
            "   Davon Quellensteuer auf Dividenden: "
            f"{format_amount(rt.dividends.tax_summary.foreign_creditable, rt.config.round_amount)}"
        )
        logger.info(
            f"   Davon Quellensteuer auf Zinsen: {format_amount(rt.interest.tax_summary.foreign_creditable, rt.config.round_amount)}"
        )
        if wts.foreign_excess:
            logger.info(
                f"   Nicht anrechenbarer ausländischer Steuerüberhang: {format_amount(wts.foreign_excess, rt.config.round_amount)}"
            )
        if wts.swiss_refundable:
            logger.info(
                "   Davon Schweizer Verrechnungssteuer, separat rückforderbar: "
                f"{format_amount(wts.swiss_refundable, rt.config.round_amount)} "
                "(Über eF85 direkt bei der Schweizer ESTV zurückzufordern)"
            )
        logger.info("4. Anlage KAP (Steueranrechnung):")
        logger.info(
            f"   {line_label(kap.capital_gains_tax if kap else None, 'Kapitalertragsteuer')}: {format_amount(wts.domestic_capital_gains_tax, rt.config.round_amount)}"
        )
        logger.info(
            f"   {line_label(kap.solidarity_surcharge if kap else None, 'Solidaritätszuschlag')}: {format_amount(wts.domestic_solidarity_surcharge, rt.config.round_amount)}"
        )
        logger.info(
            f"   Summe deutsche Kapitalertragsteuer einschließlich Soli: {format_amount(wts.domestic, rt.config.round_amount)}"
        )
        if wts.unclassified:
            logger.info(
                "   Nicht klassifiziert (fehlende ISIN-Regel oder Bruttobetrag): "
                f"{format_amount(wts.unclassified, rt.config.round_amount)}"
            )
    stock_sales_text = f"5. Realisierte Gewinne/Verluste aus Aktienverkäufen: {format_amount(rt.stock_sales.total, rt.config.round_amount)}"
    logger.info(stock_sales_text)
    if rt.stock_sales.transactions.is_empty():
        logger.info("   Anlage KAP: Keine Eintragung für Aktienverkäufe (keine Verkaufstransaktionen).")

    gain_label = line_label(kap.stock_gains if kap else None, "Aktiengewinne")
    loss_label = line_label(kap.stock_losses if kap else None, "Aktienverluste")
    if rt.stock_sales.gains:
        logger.info(f"   {gain_label}: {format_amount(rt.stock_sales.gains, rt.config.round_amount)}")
    if rt.stock_sales.losses:
        logger.info(f"   {loss_label}: {format_amount(abs(rt.stock_sales.losses), rt.config.round_amount)}")
    foreign_label = line_label(kap.foreign_income if kap else None, "Ausländische Kapitalerträge")
    logger.info(f"Anlage KAP ({foreign_label}): {format_amount(rt.foreign_capital_income, rt.config.round_amount)}")


def _print_cli_details(result: Result) -> None:
    rt = result
    print_section(
        "Details Dividenden",
        rt.dividends.transactions,
        DETAIL_COLUMNS,
        columns.GROSS_AMOUNT_EUR,
        rt.config.round_amount,
    )
    print_section(
        "Details Zinsen", rt.interest.transactions, DETAIL_COLUMNS, columns.GROSS_AMOUNT_EUR, rt.config.round_amount
    )
    print_section(
        "Details separate Quellensteuer-Buchungen",
        rt.withholding_tax_transactions,
        DETAIL_COLUMNS,
        columns.NET_AMOUNT_EUR,
        rt.config.round_amount,
    )
    print_section(
        "Details Aktienverkäufe",
        rt.stock_sales.transactions,
        SALE_COLUMNS,
        columns.GAIN_LOSS_EUR,
        rt.config.round_amount,
    )


def main(*, pdf_renderer: Callable[[str, Path], None] | None = None) -> None:
    """Evaluate Swissquote transaction CSV for German tax declarations (Anlage KAP / KAP-INV)."""
    logger.remove()
    logger.add(sys.stdout, format="<level>{level: <8}</level> | {message}", level="INFO")
    args = parse_args()

    try:
        config = TaxConfig(csv_file=args.csv_file, tax_year=args.tax_year, round_amount=args.round)
        result = calculate_taxes(config)
    except ValueError as error:
        sys.exit(str(error))

    _print_cli_output(result)

    if not args.no_details:
        _print_cli_details(result)

    export_summary(result, args.output or Path(), pdf_renderer=pdf_renderer)
    if args.output:
        details_path = args.output / "details.csv"
        export_details(
            result.dividends.transactions,
            result.interest.transactions,
            result.stock_sales.transactions,
            details_path,
        )
        logger.info(f"\nDetails nach '{details_path}' exportiert")


if __name__ == "__main__":
    main()
