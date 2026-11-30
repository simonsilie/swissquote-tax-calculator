from dataclasses import dataclass, field
from pathlib import Path

import polars as pl
from loguru import logger

from taxes import columns
from taxes.currency_conversion import apply_fx_rates_daily
from taxes.fx_rates import DailyFXRateFetcher, FXRateFetcher
from taxes.result import DividendSummary, InterestSummary, Result, StockSalesSummary
from taxes.stock_sales import calculate_realized_stock_results
from taxes.transactions import CsvColumns, detect_tax_year, load_csv
from taxes.withholding_tax import (
    FUND_FORM,
    DOMESTIC_SHARE_FORM,
    FOREIGN_SHARE_FORM,
    SecurityTaxRules,
    classify_embedded_withholding_taxes,
    classify_standalone_withholding_taxes,
    load_security_tax_rules,
    tag_dividend_forms,
)

DEFAULT_DIVIDEND_TYPES: list[str] = ["Dividende"]
DEFAULT_INTEREST_TYPES: list[str] = ["Zinsen auf Einlagen"]
DEFAULT_WITHHOLDING_TAX_TYPES: list[str] = ["Steuerrückbehalt", "Quellensteuer", "Withholding Tax"]
DEFAULT_PURCHASE_TYPES: list[str] = ["Kauf"]
DEFAULT_SALE_TYPES: list[str] = ["Verkauf"]
DEFAULT_WITHHOLDING_TAX_RULES_FILE = Path("withholding-tax-rules.toml")


@dataclass
class TaxConfig:
    """Input configuration for a tax calculation run.

    Bundles the CSV source, CSV column headers, transaction-type mappings, and
    output options so that ``calculate_taxes`` takes a single object. Field
    defaults mirror the Swissquote standard export; the CLI passes user
    overrides into a fresh instance.

    ``fx_fetcher`` allows injecting an exchange-rate source (dependency
    injection). When omitted, a real ``DailyFXRateFetcher`` is constructed
    lazily so tests can supply a fake without touching the network.
    """

    csv_file: Path
    tax_year: int | None = None
    encoding: str = "latin1"
    sep: str = ";"
    dividend_types: list[str] = field(default_factory=lambda: DEFAULT_DIVIDEND_TYPES.copy())
    interest_types: list[str] = field(default_factory=lambda: DEFAULT_INTEREST_TYPES.copy())
    withholding_tax_types: list[str] = field(default_factory=lambda: DEFAULT_WITHHOLDING_TAX_TYPES.copy())
    purchase_types: list[str] = field(default_factory=lambda: DEFAULT_PURCHASE_TYPES.copy())
    sale_types: list[str] = field(default_factory=lambda: DEFAULT_SALE_TYPES.copy())
    csv_columns: CsvColumns = field(default_factory=CsvColumns)
    round_amount: bool = False
    withholding_tax_rules_path: Path | None = None
    fx_fetcher: FXRateFetcher | None = None


def calculate_taxes(config: TaxConfig) -> Result:
    """Load the configured CSV and rules file and evaluate them."""
    rules = _load_rules(config.withholding_tax_rules_path)
    transactions = load_csv(config.csv_file, config.encoding, config.sep, config.csv_columns)
    fetcher = config.fx_fetcher if config.fx_fetcher is not None else DailyFXRateFetcher()
    return evaluate_transactions(transactions, rules, fetcher, config)


def evaluate_transactions(
    transactions: pl.DataFrame,
    rules: SecurityTaxRules,
    fetcher: FXRateFetcher,
    config: TaxConfig,
) -> Result:
    """Calculate the tax figures from transactions that already use the internal column names.

    Performs no file access; exchange rates come from the injected ``fetcher``.
    """
    tax_year = detect_tax_year(transactions, config.tax_year)
    logger.info(f"=== AUSWERTUNG FÜR STEUERJAHR {tax_year} ===")
    transactions = _convert_to_eur(transactions, fetcher)
    _reject_fund_sales(transactions, rules, config.sale_types)
    stock_sales = _summarize_stock_sales(transactions, config.purchase_types, config.sale_types, tax_year)

    tax_year_transactions = transactions.filter(pl.col(columns.DATE).dt.year() == tax_year)
    dividends = _summarize_dividends(_of_types(tax_year_transactions, config.dividend_types), rules)
    interest = _summarize_interest(_of_types(tax_year_transactions, config.interest_types), rules)
    standalone_transactions, standalone_tax_summary = classify_standalone_withholding_taxes(
        _of_types(tax_year_transactions, config.withholding_tax_types), rules
    )

    return Result(
        tax_year=tax_year,
        config=config,
        df=transactions,
        tax_year_df=tax_year_transactions,
        dividends=dividends,
        interest=interest,
        stock_sales=stock_sales,
        withholding_tax_transactions=standalone_transactions,
        standalone_tax_summary=standalone_tax_summary,
        withholding_tax_summary=dividends.tax_summary + interest.tax_summary + standalone_tax_summary,
    )


def _load_rules(path: Path | None) -> SecurityTaxRules:
    if path is None and DEFAULT_WITHHOLDING_TAX_RULES_FILE.is_file():
        path = DEFAULT_WITHHOLDING_TAX_RULES_FILE
    try:
        return load_security_tax_rules(path)
    except ValueError as error:
        raise ValueError(f"Fehler beim Laden der Quellensteuer-Regeln: {error}") from error


def _convert_to_eur(transactions: pl.DataFrame, fetcher: FXRateFetcher) -> pl.DataFrame:
    """Add the net, withholding-tax and gross EUR amounts."""
    converted = apply_fx_rates_daily(transactions, fetcher, columns.NET_AMOUNT, columns.NET_AMOUNT_EUR)
    if columns.WITHHOLDING_TAX not in converted.columns:
        return converted.with_columns(pl.col(columns.NET_AMOUNT_EUR).alias(columns.GROSS_AMOUNT_EUR))
    converted = apply_fx_rates_daily(converted, fetcher, columns.WITHHOLDING_TAX, columns.WITHHOLDING_TAX_EUR)
    return converted.with_columns(
        (pl.col(columns.NET_AMOUNT_EUR) + pl.col(columns.WITHHOLDING_TAX_EUR).abs().fill_null(0.0)).alias(
            columns.GROSS_AMOUNT_EUR
        )
    )


def _of_types(transactions: pl.DataFrame, transaction_types: list[str]) -> pl.DataFrame:
    return transactions.filter(pl.col(columns.TRANSACTION_TYPE).is_in(transaction_types))


def _reject_fund_sales(transactions: pl.DataFrame, rules: SecurityTaxRules, sale_types: list[str]) -> None:
    """Abort on sales of securities flagged ``instrument = "fund"``.

    They need fund-specific treatment (Anlage KAP-INV, Teilfreistellung);
    reporting them as ordinary Aktiengewinne would be wrong.
    """
    if columns.ISIN not in transactions.columns:
        return
    fund_sale_isins = (
        rules.get_rules_for_isins(_of_types(transactions, sale_types)[columns.ISIN])
        .filter(pl.col("instrument") == "fund")
        .get_column("isin")
        .unique()
        .drop_nulls()
        .sort()
        .to_list()
    )
    if fund_sale_isins:
        raise ValueError(
            'Verkäufe von Investmentfonds/ETFs (instrument = "fund") werden nicht unterstützt: '
            + ", ".join(fund_sale_isins)
            + ". Realisierte Fondsgewinne müssen separat ermittelt werden."
        )


def _summarize_stock_sales(
    transactions: pl.DataFrame,
    purchase_types: list[str],
    sale_types: list[str],
    tax_year: int,
) -> StockSalesSummary:
    """Match sales against purchases of all years, then keep the sales of the tax year."""
    try:
        sales = calculate_realized_stock_results(transactions, purchase_types, sale_types)
    except ValueError as error:
        raise ValueError(f"Fehler: {error}") from error
    sales = sales.filter(pl.col(columns.DATE).dt.year() == tax_year)
    gain_loss = sales[columns.GAIN_LOSS_EUR]
    return StockSalesSummary(
        transactions=sales,
        total=float(gain_loss.sum()),
        gains=float(gain_loss.filter(gain_loss > 0).sum()),
        losses=float(gain_loss.filter(gain_loss < 0).sum()),
    )


def _summarize_dividends(dividends: pl.DataFrame, rules: SecurityTaxRules) -> DividendSummary:
    classified, tax_summary = classify_embedded_withholding_taxes(dividends, rules)
    tagged = tag_dividend_forms(classified, rules)
    domestic_shares = tagged.filter(pl.col(columns.FORM) == DOMESTIC_SHARE_FORM)
    foreign_shares = tagged.filter(pl.col(columns.FORM) == FOREIGN_SHARE_FORM)
    funds = tagged.filter(pl.col(columns.FORM) == FUND_FORM)
    return DividendSummary(
        transactions=tagged,
        domestic_shares=domestic_shares,
        foreign_shares=foreign_shares,
        funds=funds,
        total_domestic_shares=_gross_total(domestic_shares),
        total_foreign_shares=_gross_total(foreign_shares),
        total_funds=_gross_total(funds),
        tax_summary=tax_summary,
    )


def _summarize_interest(interest: pl.DataFrame, rules: SecurityTaxRules) -> InterestSummary:
    classified, tax_summary = classify_embedded_withholding_taxes(interest, rules)
    return InterestSummary(transactions=classified, total=_gross_total(classified), tax_summary=tax_summary)


def _gross_total(transactions: pl.DataFrame) -> float:
    return float(transactions[columns.GROSS_AMOUNT_EUR].sum())
