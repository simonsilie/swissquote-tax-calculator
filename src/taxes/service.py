from dataclasses import dataclass
from pathlib import Path

import polars as pl
from loguru import logger

from taxes import columns
from taxes.currency_conversion import add_gross_income, convert_to_eur, sum_eur_amounts
from taxes.dividends import evaluate_dividends
from taxes.fx_rates import DailyFXRateFetcher, FXRateFetcher
from taxes.money import AMOUNT_DTYPE, sum_amounts
from taxes.result import InterestSummary, Result, StockSalesSummary
from taxes.stock_sales import match_stock_sales, value_stock_sales
from taxes.transactions import PURCHASE_TYPES, SALE_TYPES, detect_tax_year, load_csv
from taxes.tax_rules import SecurityTaxRules, load_security_tax_rules
from taxes.withholding_tax import classify_embedded_withholding_taxes, has_embedded_domestic_tax

DIVIDEND_TYPES: list[str] = ["Dividende"]
INTEREST_TYPES: list[str] = ["Zinsen auf Einlagen"]
WITHHOLDING_TAX_TYPES: list[str] = ["Steuerrückbehalt", "Quellensteuer", "Withholding Tax"]
DEFAULT_WITHHOLDING_TAX_RULES_FILE = Path("withholding-tax-rules.toml")


@dataclass
class TaxConfig:
    csv_file: Path
    tax_year: int | None = None
    withholding_tax_rules_path: Path | None = None
    fx_fetcher: FXRateFetcher | None = None


def calculate_taxes(config: TaxConfig) -> Result:
    """Load the configured CSV and rules file and evaluate them."""
    rules = _load_rules(config.withholding_tax_rules_path)
    transactions = load_csv(config.csv_file, config.tax_year)
    fetcher = config.fx_fetcher if config.fx_fetcher is not None else DailyFXRateFetcher()
    return evaluate_transactions(transactions, rules, fetcher, tax_year=config.tax_year)


def evaluate_transactions(
    transactions: pl.DataFrame,
    rules: SecurityTaxRules,
    fetcher: FXRateFetcher,
    tax_year: int | None = None,
) -> Result:
    """Calculate the tax figures from transactions that already use the internal column names.

    Performs no file access; exchange rates come from the injected ``fetcher``.
    """
    tax_year = detect_tax_year(transactions, tax_year)
    logger.info(f"=== AUSWERTUNG FÜR STEUERJAHR {tax_year} ===")
    booking_year = pl.col(columns.DATE).dt.year()
    in_tax_year = booking_year == tax_year
    if columns.ISIN in transactions.columns:
        transactions = transactions.with_columns(
            pl.col(columns.ISIN).cast(pl.String).str.strip_chars().str.to_uppercase()
        )
    sales_in_tax_year = _of_types(transactions.filter(in_tax_year), SALE_TYPES)
    _reject_fund_sales(sales_in_tax_year, rules)

    relevant = in_tax_year
    if columns.ISIN in transactions.columns and not sales_in_tax_year.is_empty():
        isin = pl.col(columns.ISIN)
        sold_isins = sales_in_tax_year[columns.ISIN].unique()
        trades = pl.col(columns.TRANSACTION_TYPE).is_in(PURCHASE_TYPES + SALE_TYPES)
        relevant |= (booking_year < tax_year) & trades & isin.is_in(sold_isins.implode())
    transactions = transactions.filter(relevant)
    transactions = transactions.with_columns(
        pl.col(column).cast(AMOUNT_DTYPE)
        for column in (columns.NET_AMOUNT, columns.WITHHOLDING_TAX)
        if column in transactions.schema and transactions.schema[column] != AMOUNT_DTYPE
    )
    try:
        matched_sales = match_stock_sales(transactions, PURCHASE_TYPES, SALE_TYPES)
    except ValueError as error:
        raise ValueError(f"Fehler: {error}") from error
    acquisition_rows = {
        allocation.purchase_row
        for sale in matched_sales
        if sale.date.year == tax_year
        for allocation in sale.allocations
    }
    required_rates = in_tax_year | pl.int_range(pl.len()).is_in(list(acquisition_rows))
    transactions = convert_to_eur(transactions, fetcher, required=required_rates)
    stock_sales = _summarize_stock_sales(value_stock_sales(transactions, matched_sales, tax_year))

    tax_year_transactions = transactions.filter(in_tax_year)
    dividends, standalone_transactions, standalone_tax_summary = evaluate_dividends(
        _of_types(tax_year_transactions, DIVIDEND_TYPES),
        _of_types(tax_year_transactions, WITHHOLDING_TAX_TYPES),
        rules,
    )
    interest = _summarize_interest(_of_types(tax_year_transactions, INTEREST_TYPES), rules)

    return Result(
        tax_year=tax_year,
        has_withholding_tax_data=columns.WITHHOLDING_TAX_EUR in transactions.columns
        or not standalone_transactions.is_empty(),
        dividends=dividends,
        interest=interest,
        stock_sales=stock_sales,
        withholding_tax_transactions=standalone_transactions,
        standalone_tax_summary=standalone_tax_summary,
    )


def _load_rules(path: Path | None) -> SecurityTaxRules:
    if path is None and DEFAULT_WITHHOLDING_TAX_RULES_FILE.is_file():
        path = DEFAULT_WITHHOLDING_TAX_RULES_FILE
    try:
        return load_security_tax_rules(path)
    except ValueError as error:
        raise ValueError(f"Fehler beim Laden der Quellensteuer-Regeln: {error}") from error


def _of_types(transactions: pl.DataFrame, transaction_types: list[str]) -> pl.DataFrame:
    return transactions.filter(pl.col(columns.TRANSACTION_TYPE).is_in(transaction_types))


def _reject_fund_sales(sales: pl.DataFrame, rules: SecurityTaxRules) -> None:
    """Abort on sales of securities flagged ``instrument = "fund"``.

    They need fund-specific treatment (Anlage KAP-INV, Teilfreistellung);
    reporting them as ordinary Aktiengewinne would be wrong.
    """
    if columns.ISIN not in sales.columns:
        return
    fund_sale_isins = (
        rules.get_rules_for_isins(sales[columns.ISIN])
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


def _summarize_stock_sales(sales: pl.DataFrame) -> StockSalesSummary:
    gain_loss = sales[columns.GAIN_LOSS_EUR]
    return StockSalesSummary(
        transactions=sales,
        gains=sum_amounts(gain_loss.filter(gain_loss > 0)),
        losses=sum_amounts(gain_loss.filter(gain_loss < 0)),
    )


def _summarize_interest(interest: pl.DataFrame, rules: SecurityTaxRules) -> InterestSummary:
    classified, tax_summary = classify_embedded_withholding_taxes(interest, rules)
    classified = add_gross_income(classified)
    return InterestSummary(
        transactions=classified,
        total=sum_eur_amounts(classified, columns.GROSS_AMOUNT_EUR),
        tax_summary=tax_summary,
        income_with_domestic_tax=sum_eur_amounts(
            classified.filter(has_embedded_domestic_tax(classified)), columns.GROSS_AMOUNT_EUR
        ),
    )
