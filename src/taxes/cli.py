#!/usr/bin/env python3
import sys
from argparse import Namespace
from pathlib import Path

import configargparse
from loguru import logger

from taxes.elster_export import export_elster_mapping
from taxes.fx_rates import CACHE_FILE, DailyFXRateFetcher
from taxes.transactions import CsvColumns
from taxes.reporting import (
    export_details,
    format_amount,
    print_section,
    print_stock_sale_tax_note,
)
from taxes import columns
from taxes.result import Result
from taxes.service import (
    DEFAULT_DIVIDEND_TYPES,
    DEFAULT_INTEREST_TYPES,
    DEFAULT_PURCHASE_TYPES,
    DEFAULT_SALE_TYPES,
    DEFAULT_WITHHOLDING_TAX_TYPES,
    TaxConfig,
    calculate_taxes,
)


def parse_args() -> Namespace:
    """Parse CLI arguments for the Swissquote tax evaluation tool."""
    parser = configargparse.ArgParser(
        auto_env_var_prefix="SWISSQUOTE_TAX_",
        description="Steuerauswertung für Swissquote-Transaktionen",
        formatter_class=configargparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--config",
        is_config_file=True,
        help="Pfad zu einer Config-Datei; CLI-Argumente überschreiben deren Werte",
    )
    parser.add_argument("csv_file", type=Path, nargs="?", help="Pfad zur CSV-Datei (Swissquote Export)")
    parser.add_argument("--encoding", default="latin1", help="CSV-Encoding")
    parser.add_argument("--sep", default=";", help="CSV-Trennzeichen")
    parser.add_argument("--tax-year", type=int, help="Steuerjahr bei CSV-Dateien mit Transaktionshistorie")
    parser.add_argument(
        "--dividend-types",
        nargs="+",
        default=DEFAULT_DIVIDEND_TYPES,
        help="Transaktionstypen für Dividenden",
    )
    parser.add_argument(
        "--interest-types",
        nargs="+",
        default=DEFAULT_INTEREST_TYPES,
        help="Transaktionstypen für Zinsen",
    )
    parser.add_argument(
        "--withholding-tax-types",
        nargs="+",
        default=DEFAULT_WITHHOLDING_TAX_TYPES,
        help="Transaktionstypen für separate Quellensteuer-Buchungen",
    )
    parser.add_argument(
        "--purchase-types",
        nargs="+",
        default=DEFAULT_PURCHASE_TYPES,
        help="Transaktionstypen für Wertpapierkäufe",
    )
    parser.add_argument(
        "--sale-types",
        nargs="+",
        default=DEFAULT_SALE_TYPES,
        help="Transaktionstypen für Wertpapierverkäufe",
    )
    parser.add_argument("--col-date", default=columns.DATE, help="Datum-Spalte")
    parser.add_argument("--col-name", default=columns.NAME, help="Name-Spalte")
    parser.add_argument(
        "--col-type",
        default=columns.TRANSACTION_TYPE,
        help="Transaktionstyp-Spalte",
    )
    parser.add_argument("--col-currency", default=columns.CURRENCY, help="Währung-Spalte")
    parser.add_argument("--col-amount", default=columns.NET_AMOUNT, help="Nettobetrag-Spalte")
    parser.add_argument(
        "--col-withholding-tax",
        default=columns.WITHHOLDING_TAX,
        help="Spalte mit einbehaltener Quellensteuer (optional)",
    )
    parser.add_argument("--col-isin", default=columns.ISIN, help="ISIN-Spalte")
    parser.add_argument("--col-quantity", default=columns.QUANTITY, help="Anzahl-Spalte")
    parser.add_argument("--round", action="store_true", help="Ergebnisse auf ganze Euro runden")
    parser.add_argument("--no-details", action="store_true", help="Details nicht ausgeben")
    parser.add_argument("--output", help="Ergebnisse in CSV-Datei schreiben")
    parser.add_argument(
        "--export-summary",
        default=True,
        action="store_true",
        help="ELSTER-Mapping-Datei (tax_summary_elster.md) generieren (Standard: an)",
    )
    parser.add_argument(
        "--no-export-summary",
        dest="export_summary",
        action="store_false",
        help="Keine ELSTER-Mapping-Datei generieren",
    )
    parser.add_argument(
        "--export-dir",
        type=Path,
        default=Path("."),
        help="Ausgabeverzeichnis fuer die ELSTER-Mapping-Datei (Standard: aktuelles Verzeichnis)",
    )
    parser.add_argument(
        "--withholding-tax-rules",
        type=Path,
        help="TOML-Datei zur ISIN-basierten Klassifizierung von Quellensteuern (Standard: lokale withholding-tax-rules.toml)",
    )
    parser.add_argument("--clear-cache", action="store_true", help="FX-Rates-Cache löschen und beenden")
    return parser.parse_args()


def _print_cli_output(result: Result) -> None:
    rt = result
    wts = rt.withholding_tax_summary
    logger.info("1. Dividenden (Bruttoerträge vor Quellensteuer):")
    logger.info(
        "   Anlage KAP (Zeile 18 - Inländische Kapitalerträge, deutsche Aktien): "
        f"{format_amount(rt.dividends.total_domestic_shares, rt.config.round_amount)}"
    )
    logger.info(
        "   Anlage KAP (Zeile 19 - Ausländische Kapitalerträge, ausländische Aktien): "
        f"{format_amount(rt.dividends.total_foreign_shares, rt.config.round_amount)}"
    )
    logger.info(
        "   Anlage KAP-INV (Zeile 4 - Investmentfonds-/ETF-Ausschüttungen): "
        f"{format_amount(rt.dividends.total_funds, rt.config.round_amount)}"
    )
    zinsen_text = (
        f"2. Anlage KAP (Zeile 19 - Ausländische Zinsen):   {format_amount(rt.interest.total, rt.config.round_amount)}"
    )
    logger.info(zinsen_text)
    if columns.WITHHOLDING_TAX_EUR in rt.df.columns or not rt.withholding_tax_transactions.is_empty():
        logger.info(
            "3. Anlage KAP (Zeile 41 - Anrechenbare ausländische Steuern): "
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
            f"   Zeile 37 - Kapitalertragsteuer: {format_amount(wts.domestic_capital_gains_tax, rt.config.round_amount)}"
        )
        logger.info(
            f"   Zeile 38 - Solidaritätszuschlag: {format_amount(wts.domestic_solidarity_surcharge, rt.config.round_amount)}"
        )
        logger.info(
            f"   Summe deutsche Kapitalertragsteuer einschließlich Soli: {format_amount(wts.domestic, rt.config.round_amount)}"
        )
        if wts.unclassified:
            logger.info(
                "   Nicht in Zeile 41 (fehlende ISIN-Regel oder Bruttobetrag): "
                f"{format_amount(wts.unclassified, rt.config.round_amount)}"
            )
    stock_sales_text = f"5. Realisierte Gewinne/Verluste aus Aktienverkäufen: {format_amount(rt.stock_sales.total, rt.config.round_amount)}"
    logger.info(stock_sales_text)
    print_stock_sale_tax_note(rt.stock_sales.transactions, columns.GAIN_LOSS_EUR, rt.config.round_amount)


def _print_cli_details(result: Result) -> None:
    rt = result
    detail_cols: list[str] = [
        columns.DATE,
        columns.NAME,
        columns.NET_AMOUNT,
        columns.CURRENCY,
        columns.NET_AMOUNT_EUR,
        columns.GROSS_AMOUNT_EUR,
        columns.WITHHOLDING_TAX,
        columns.WITHHOLDING_TAX_EUR,
        columns.FORM,
        columns.SOURCE_COUNTRY,
        columns.TAX_TREATMENT,
        columns.CREDITABLE_TAX_EUR,
        columns.EXCESS_TAX_EUR,
        columns.DOMESTIC_CAPITAL_GAINS_TAX_EUR,
        columns.SOLIDARITY_SURCHARGE_EUR,
        columns.UNCLASSIFIED_TAX_EUR,
    ]
    print_section(
        "Details Dividenden", rt.dividends.transactions, detail_cols, columns.GROSS_AMOUNT_EUR, rt.config.round_amount
    )
    print_section(
        "Details Zinsen", rt.interest.transactions, detail_cols, columns.GROSS_AMOUNT_EUR, rt.config.round_amount
    )
    print_section(
        "Details separate Quellensteuer-Buchungen",
        rt.withholding_tax_transactions,
        detail_cols,
        columns.NET_AMOUNT_EUR,
        rt.config.round_amount,
    )
    print_section(
        "Details Aktienverkäufe",
        rt.stock_sales.transactions,
        [
            columns.DATE,
            columns.ISIN,
            columns.QUANTITY,
            columns.SALE_PROCEEDS_EUR,
            columns.ACQUISITION_COST_EUR,
            columns.GAIN_LOSS_EUR,
        ],
        columns.GAIN_LOSS_EUR,
        rt.config.round_amount,
    )


def main() -> None:
    """Evaluate Swissquote transaction CSV for German tax declarations (Anlage KAP / KAP-INV)."""
    logger.remove()
    logger.add(sys.stdout, format="<level>{level: <8}</level> | {message}", level="INFO")
    args = parse_args()

    if args.clear_cache:
        if DailyFXRateFetcher.clear_cache():
            logger.info(f"FX-Rates-Cache gelöscht ({CACHE_FILE}).")
        else:
            logger.info(f"FX-Rates-Cache existiert nicht ({CACHE_FILE}) – nichts zu löschen.")
        return

    if args.csv_file is None:
        sys.exit("Fehler: csv_file ist erforderlich (z.B. swissquote-tax-calculator transaktionen.csv)")

    try:
        config = TaxConfig(
            csv_file=args.csv_file,
            tax_year=args.tax_year,
            encoding=args.encoding,
            sep=args.sep,
            dividend_types=args.dividend_types,
            interest_types=args.interest_types,
            withholding_tax_types=args.withholding_tax_types,
            purchase_types=args.purchase_types,
            sale_types=args.sale_types,
            csv_columns=CsvColumns(
                date=args.col_date,
                name=args.col_name,
                transaction_type=args.col_type,
                currency=args.col_currency,
                net_amount=args.col_amount,
                withholding_tax=args.col_withholding_tax,
                isin=args.col_isin,
                quantity=args.col_quantity,
            ),
            round_amount=args.round,
            withholding_tax_rules_path=args.withholding_tax_rules,
        )
        result = calculate_taxes(config)
    except ValueError as error:
        sys.exit(str(error))

    _print_cli_output(result)

    if not args.no_details:
        _print_cli_details(result)

    if args.output:
        export_details(
            result.dividends.transactions,
            result.interest.transactions,
            result.stock_sales.transactions,
            args.output,
            args.sep,
        )
        logger.info(f"\nDetails nach '{args.output}' exportiert")

    if args.export_summary:
        export_elster_mapping(
            output_dir=args.export_dir,
            tax_year=result.tax_year,
            total_domestic_share_dividends=result.dividends.total_domestic_shares,
            total_foreign_share_dividends=result.dividends.total_foreign_shares,
            total_interest=result.interest.total,
            total_fund_dividends=result.dividends.total_funds,
            withholding_tax_summary=result.withholding_tax_summary,
            stock_gains=result.stock_sales.gains,
            stock_losses=result.stock_sales.losses,
            fund_dividends=result.dividends.funds,
            round_amount=result.config.round_amount,
        )


if __name__ == "__main__":
    main()
